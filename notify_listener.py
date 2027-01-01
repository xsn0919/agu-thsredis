#!/usr/bin/env python3
"""Redex 原始开单信号邮件监听器（方案 B）。

只读订阅 Redex 频道，把收到的开单信号通过 SMTP 邮件提醒。
本脚本不连接同花顺客户端、不委托、不撤单，也不读取任何授权文件。
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import smtplib
import ssl
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import trading_calendar

try:
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry
except ModuleNotFoundError:
    # 运维告警（--failure-alert）与触发检查只需标准库；pip install 失败时也要能发信。
    redis = None  # type: ignore[assignment]
    NoBackoff = None  # type: ignore[assignment]
    Retry = None  # type: ignore[assignment]

if redis is not None:
    _REDIS_ERRORS: tuple[type[BaseException], ...] = (redis.RedisError, OSError, UnicodeError)
else:
    _REDIS_ERRORS = (OSError, UnicodeError)

BEIJING_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
WINDOW_DEADLINES = {"morning": (11, 35), "afternoon": (15, 5)}
WINDOW_LABELS = {"morning": "上午", "afternoon": "下午"}
WINDOW_ALERT_LABELS = {
    "morning": "上午窗口",
    "afternoon": "下午窗口",
    "unknown": "自动窗口（时段未识别）",
}
TRIGGER_GUARD_MISSING = "missing"
TRIGGER_GUARD_UNHEALTHY = "run_unhealthy"
MAX_MINUTES = 180

# Redis 订阅参数（参考原程序 redis_link.py）
IO_TIMEOUT = 5.0
IDLE_SECONDS = 15.0
MAX_BACKOFF = 30.0
STABLE_SECONDS = 30.0
RECEIVE_TIMEOUT = 1.0
STATUS_INTERVAL = 60.0

# 邮件发送参数
INITIAL_ATTEMPTS = 3
INITIAL_DELAYS = (1.0, 2.0)
PENDING_BACKOFF = (30.0, 60.0, 120.0, 300.0)
FLUSH_SECONDS = 25.0
SMTP_TIMEOUT = 15.0
HEARTBEAT_TIMEOUT = 10.0
REDIS_ALERT_COOLDOWN = 1800.0
CHANNEL_STAGGER_SECONDS = 2.0

KIND_SINGLE = "single"
KIND_BATCH = "batch"
KIND_UNKNOWN = "unknown"
KIND_HEARTBEAT = "heartbeat"
KIND_EXIT = "exit"

_MISSING = object()
_TRUE_WORDS = {"1", "true", "yes", "on", "y"}
_FALSE_WORDS = {"0", "false", "no", "off", "n"}
_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+$")

LOG = logging.getLogger("signal_notifier")


class ConfigError(ValueError):
    """配置缺失或格式错误。消息中不包含配置值。"""


def beijing_now() -> datetime:
    return datetime.now(BEIJING_TZ)


def format_beijing(dt: datetime) -> str:
    return dt.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def window_deadline(now: datetime, window: str) -> datetime:
    hour, minute = WINDOW_DEADLINES[window]
    local = now.astimezone(BEIJING_TZ)
    return local.replace(hour=hour, minute=minute, second=0, microsecond=0)


class BeijingFormatter(logging.Formatter):
    """日志时间统一显示为北京时间，避免 GitHub Runner 的 UTC 造成误读。"""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, BEIJING_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(BeijingFormatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Settings:
    redis_host: str = "8.148.243.22"
    redis_port: int = 6378
    redis_password: str = field(default="", repr=False)
    redis_channel: str = field(default="", repr=False)
    redis_channel_2: str = field(default="", repr=False)
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "auto"
    smtp_user: str = field(default="", repr=False)
    smtp_pass: str = field(default="", repr=False)
    mail_from: str = field(default="", repr=False)
    mail_to: tuple[str, ...] = field(default_factory=tuple, repr=False)
    mail_cc: tuple[str, ...] = field(default_factory=tuple, repr=False)
    subject_prefix: str = "[开单信号]"
    notify_batch: bool = True
    notify_unknown: bool = True
    notify_startup: bool = False
    dedupe_seconds: float = 3.0
    redis_alert_after: int = 5
    channel_stagger_seconds: float = CHANNEL_STAGGER_SECONDS
    heartbeat_morning_url: str = field(default="", repr=False)
    heartbeat_afternoon_url: str = field(default="", repr=False)

    @property
    def redis_channels(self) -> tuple[str, ...]:
        """已配置的监听频道（保持配置顺序，自动忽略未配置的第二频道）。"""
        return tuple(c for c in (self.redis_channel, self.redis_channel_2) if c)

    def channel_slot(self, channel: str) -> int | None:
        """返回频道在日志中使用的序号（1 起），未知频道返回 None。"""
        try:
            return self.redis_channels.index(channel) + 1
        except ValueError:
            return None

    def heartbeat_url_for_window(self, window: str | None) -> str:
        """返回自动窗口对应的外部心跳 ping URL；未配置或非自动窗口返回空串。"""
        return {
            "morning": self.heartbeat_morning_url,
            "afternoon": self.heartbeat_afternoon_url,
        }.get(window or "", "")

    def redact(self, text: Any) -> str:
        """把日志/错误信息里可能出现的凭据、频道名、心跳 URL 和邮箱地址替换掉。"""
        out = str(text)
        secrets = {
            self.redis_password,
            *self.redis_channels,
            self.smtp_user,
            self.smtp_pass,
            self.mail_from,
            *self.mail_to,
            *self.mail_cc,
            self.heartbeat_morning_url,
            self.heartbeat_afternoon_url,
        }
        for url in (self.heartbeat_morning_url, self.heartbeat_afternoon_url):
            if not url:
                continue
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            token = parsed.path.strip("/")
            if len(token) >= 8:
                secrets.add(token)
            for _, value in parse_qsl(parsed.query, keep_blank_values=False):
                if len(value) >= 8:
                    secrets.add(value)
        for secret in sorted((s for s in secrets if s), key=len, reverse=True):
            out = out.replace(secret, "***")
        return out


def parse_dotenv(text: str) -> dict[str, str]:
    """解析简单 .env：KEY=VALUE、# 注释、可选 export、成对引号。"""
    values: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ConfigError(f".env 第 {lineno} 行缺少 '='")
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigError(f".env 第 {lineno} 行的变量名不合法")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            quote = value[0]
            inner = value[1:-1]
            if quote == '"':
                inner = (
                    inner.replace("\\n", "\n")
                    .replace('\\"', '"')
                    .replace("\\\\", "\\")
                )
            value = inner
        values[key] = value
    return values


def read_dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"无法读取 .env：{exc}") from exc
    return parse_dotenv(text)


def _parse_int(
    name: str, raw: str, default: int, low: int, high: int, errors: list[str]
) -> int:
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        errors.append(f"{name} 必须是整数")
        return default
    if not low <= value <= high:
        errors.append(f"{name} 必须在 {low}–{high} 之间")
        return default
    return value


def _parse_float(
    name: str, raw: str, default: float, low: float, high: float, errors: list[str]
) -> float:
    if raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        errors.append(f"{name} 必须是数字")
        return default
    if not low <= value <= high:  # NaN 也会被此比较拒绝
        errors.append(f"{name} 必须在 {low:g}–{high:g} 之间")
        return default
    return value


def _parse_bool(name: str, raw: str, default: bool, errors: list[str]) -> bool:
    if raw == "":
        return default
    lowered = raw.lower()
    if lowered in _TRUE_WORDS:
        return True
    if lowered in _FALSE_WORDS:
        return False
    errors.append(f"{name} 必须是 1/0、true/false、yes/no 或 on/off")
    return default


def _split_addresses(raw: str, name: str, errors: list[str]) -> tuple[str, ...]:
    addresses: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;\s]+", raw.strip()):
        if not part:
            continue
        if not _EMAIL_RE.fullmatch(part):
            errors.append(f"{name} 含无效邮箱地址（请检查格式）")
            continue
        key = part.lower()
        if key in seen:
            continue
        seen.add(key)
        addresses.append(part)
    return tuple(addresses)


def _validate_heartbeat_url(name: str, value: str, errors: list[str]) -> None:
    if not value:
        return
    message = f"{name} 格式无效（必须是不含空白/控制字符的 http/https URL）"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        errors.append(message)
        return
    try:
        parsed = urlsplit(value)
    except ValueError:
        errors.append(message)
        return
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        errors.append(message)


def load_settings(
    env: Mapping[str, Any] | None = None,
    *,
    require_redis: bool = True,
    require_smtp: bool = True,
    dotenv_path: Path | str | None = None,
) -> Settings:
    """读取配置。env 为 None 时先用脚本同目录 .env，再让环境变量覆盖。"""
    if env is None:
        path = Path(dotenv_path) if dotenv_path is not None else Path(__file__).with_name(".env")
        merged: dict[str, Any] = read_dotenv(path)
        merged.update(os.environ)
        env = merged

    def get(name: str) -> str:
        value = env.get(name, "")
        if value is None:
            return ""
        return str(value).strip()

    errors: list[str] = []
    missing: list[str] = []

    redis_host = get("REDIS_HOST") or "8.148.243.22"
    redis_port = _parse_int("REDIS_PORT", get("REDIS_PORT"), 6378, 1, 65535, errors)
    redis_password = get("REDIS_PASSWORD")
    redis_channel = get("REDIS_CHANNEL")
    redis_channel_2 = get("REDIS_CHANNEL_2")
    if "\n" in redis_host or "\r" in redis_host:
        errors.append("REDIS_HOST 不能包含换行符")
    for name, value in (
        ("REDIS_CHANNEL", redis_channel),
        ("REDIS_CHANNEL_2", redis_channel_2),
    ):
        if "\n" in value or "\r" in value:
            errors.append(f"{name} 不能包含换行符")
    if redis_channel and redis_channel_2 and redis_channel == redis_channel_2:
        errors.append("REDIS_CHANNEL_2 不能与 REDIS_CHANNEL 相同")
    if require_redis:
        if not redis_password:
            missing.append("REDIS_PASSWORD")
        if not redis_channel:
            missing.append("REDIS_CHANNEL")

    security = get("SMTP_SECURITY").lower() or "auto"
    if security not in {"auto", "ssl", "starttls", "none"}:
        errors.append("SMTP_SECURITY 只能是 auto、ssl、starttls 或 none")
        security = "auto"
    default_port = {"auto": 465, "ssl": 465, "starttls": 587, "none": 25}[security]
    smtp_port = _parse_int("SMTP_PORT", get("SMTP_PORT"), default_port, 1, 65535, errors)
    smtp_host = get("SMTP_HOST")
    smtp_user = get("SMTP_USER")
    smtp_pass = get("SMTP_PASS")
    mail_from = get("MAIL_FROM") or smtp_user
    mail_to_raw = get("MAIL_TO")
    mail_cc_raw = get("MAIL_CC")

    if require_smtp:
        for name, value in (
            ("SMTP_HOST", smtp_host),
            ("SMTP_USER", smtp_user),
            ("SMTP_PASS", smtp_pass),
            ("MAIL_TO", mail_to_raw),
        ):
            if not value:
                missing.append(name)

    for name, value in (
        ("SMTP_HOST", smtp_host),
        ("SMTP_USER", smtp_user),
        ("SMTP_PASS", smtp_pass),
        ("MAIL_FROM", mail_from),
    ):
        if "\n" in value or "\r" in value:
            errors.append(f"{name} 不能包含换行符")

    mail_to = _split_addresses(mail_to_raw, "MAIL_TO", errors) if mail_to_raw else ()
    mail_cc = _split_addresses(mail_cc_raw, "MAIL_CC", errors) if mail_cc_raw else ()
    to_keys = {addr.lower() for addr in mail_to}
    mail_cc = tuple(addr for addr in mail_cc if addr.lower() not in to_keys)
    if require_smtp and mail_to_raw and not mail_to:
        errors.append("MAIL_TO 至少需要一个有效邮箱地址")

    subject_prefix = get("MAIL_SUBJECT_PREFIX") or "[开单信号]"
    if "\n" in subject_prefix or "\r" in subject_prefix:
        errors.append("MAIL_SUBJECT_PREFIX 不能包含换行符")

    notify_batch = _parse_bool("NOTIFY_BATCH", get("NOTIFY_BATCH"), True, errors)
    notify_unknown = _parse_bool("NOTIFY_UNKNOWN", get("NOTIFY_UNKNOWN"), True, errors)
    notify_startup = _parse_bool("NOTIFY_STARTUP", get("NOTIFY_STARTUP"), False, errors)
    dedupe_seconds = _parse_float("DEDUPE_SECONDS", get("DEDUPE_SECONDS"), 3.0, 0.0, 300.0, errors)
    redis_alert_after = _parse_int(
        "REDIS_ALERT_AFTER", get("REDIS_ALERT_AFTER"), 5, 0, 10000, errors
    )
    channel_stagger_seconds = _parse_float(
        "CHANNEL_STAGGER_SECONDS",
        get("CHANNEL_STAGGER_SECONDS"),
        CHANNEL_STAGGER_SECONDS,
        0.0,
        30.0,
        errors,
    )
    heartbeat_morning_url = get("HEARTBEAT_MORNING_URL")
    heartbeat_afternoon_url = get("HEARTBEAT_AFTERNOON_URL")
    _validate_heartbeat_url("HEARTBEAT_MORNING_URL", heartbeat_morning_url, errors)
    _validate_heartbeat_url("HEARTBEAT_AFTERNOON_URL", heartbeat_afternoon_url, errors)

    if missing:
        errors.insert(0, "缺少必填配置: " + ", ".join(missing))
    if errors:
        raise ConfigError("；".join(errors))

    return Settings(
        redis_host=redis_host,
        redis_port=redis_port,
        redis_password=redis_password,
        redis_channel=redis_channel,
        redis_channel_2=redis_channel_2,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_security=security,
        smtp_user=smtp_user,
        smtp_pass=smtp_pass,
        mail_from=mail_from,
        mail_to=mail_to,
        mail_cc=mail_cc,
        subject_prefix=subject_prefix,
        notify_batch=notify_batch,
        notify_unknown=notify_unknown,
        notify_startup=notify_startup,
        dedupe_seconds=dedupe_seconds,
        redis_alert_after=redis_alert_after,
        channel_stagger_seconds=channel_stagger_seconds,
        heartbeat_morning_url=heartbeat_morning_url,
        heartbeat_afternoon_url=heartbeat_afternoon_url,
    )


# ---------------------------------------------------------------------------
# 信号解析
# ---------------------------------------------------------------------------

@dataclass
class SignalItem:
    code: str
    strategy: str
    side: str  # buy / sell / pending / other / missing
    label: str
    price: str | None
    fields: dict[str, Any]


@dataclass
class Classification:
    kind: str
    raw: str
    items: list[SignalItem] = field(default_factory=list)
    data: Any = None
    reason: str = ""


def _scalar_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _code_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _price_text(data: Mapping[str, Any]) -> str | None:
    if "price" not in data or data["price"] is None:
        return None
    text = _scalar_text(data["price"]).strip()
    return text or None


def _type_info(value: Any, *, is_single: bool) -> tuple[str, str]:
    if value is None or value is _MISSING:
        return "missing", "类型缺失"
    if isinstance(value, bool):
        return "other", f"其他({_scalar_text(value)})"
    if value == 1:
        return "buy", "买入"
    if value == -1:
        return "sell", "卖出"
    if value == 0:
        return ("pending", "未指定(0)") if is_single else ("pending", "待处理(0)")
    return "other", f"其他({_scalar_text(value)})"


def _item_from_fields(data: dict[str, Any], *, is_single: bool) -> SignalItem | None:
    code = _code_text(data.get("code"))
    if not code:
        if not is_single:
            return None
        code = "（缺失）"
    strategy = _scalar_text(data.get("strategy")).strip() or "（空）"
    side, label = _type_info(data.get("type", _MISSING), is_single=is_single)
    return SignalItem(
        code=code,
        strategy=strategy,
        side=side,
        label=label,
        price=_price_text(data),
        fields=data,
    )


def _batch_item(value: Any) -> SignalItem | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return None
    if not isinstance(value, dict):
        return None
    return _item_from_fields(value, is_single=False)


def parse_message(raw: Any) -> Classification:
    """把频道原始消息分类；不做任何网络或发信操作。"""
    if not isinstance(raw, str):
        raw = "" if raw is None else str(raw)
    stripped = raw.strip()
    if stripped == "xintiao":
        return Classification(KIND_HEARTBEAT, raw)
    if stripped == "exit":
        return Classification(KIND_EXIT, raw)
    try:
        data = json.loads(stripped)
    except (ValueError, TypeError):
        return Classification(KIND_UNKNOWN, raw, reason="非 JSON 消息")

    if isinstance(data, dict) and "strategy" in data:
        item = _item_from_fields(data, is_single=True)
        assert item is not None
        return Classification(KIND_SINGLE, raw, items=[item], data=data)

    items: list[SignalItem] = []
    if isinstance(data, list):
        for value in data:
            item = _batch_item(value)
            if item is not None:
                items.append(item)
    elif isinstance(data, dict):
        for value in data.values():
            item = _batch_item(value)
            if item is not None:
                items.append(item)

    if items:
        return Classification(KIND_BATCH, raw, items=items, data=data)
    reason = (
        "对象消息不含 strategy，也没有包含 code 的批量条目"
        if isinstance(data, dict)
        else "批量消息为空或没有包含 code 的有效条目"
        if isinstance(data, list)
        else "JSON 不是对象或数组"
    )
    return Classification(KIND_UNKNOWN, raw, data=data, reason=reason)


# ---------------------------------------------------------------------------
# 邮件内容渲染
# ---------------------------------------------------------------------------

IMPORTANT_NOTICE = "本邮件仅表示监听频道收到了原始开单信号，不是成交回报，也不代表实际委托已提交或成交。"
OPS_NOTICE = (
    "本邮件仅用于通知自动触发或运行异常，不代表收到任何原始开单信号，"
    "不是成交回报，也不代表实际委托已提交或成交。"
)
SINGLE_TYPE_NOTE = (
    "原程序 process_trade_data 对带 strategy 的信号仅在 type==1 时进入买入分支，其他存在的 type 值会进入卖出分支，"
    "缺失 type 时会在读取字段时出错；本邮件的方向标签只是字段解读，请以原始 type 和同花顺客户端为准。"
)
BATCH_TYPE_NOTE = (
    "原程序批量处理只执行 type==1（买入）和 type!=0 的其余条目（按卖出处理），type==0 会留在待处理；"
    "本邮件的方向标签只是字段解读，请以原始 JSON 和同花顺客户端为准。"
)
_FOOTER = "本邮件由 signal-notifier 自动发送。\n再次提醒：这不是成交回报，也不代表实际委托已提交或成交。"
_OPS_FOOTER = "本邮件由 signal-notifier 自动发送，仅用于自动触发/运行异常通知。"


def _clip(text: Any, limit: int) -> str:
    value = "" if text is None else str(text)
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _header_text(value: Any, limit: int = 220) -> str:
    text = re.sub(r"[\r\n\t]+", " ", str(value))
    text = re.sub(r"[ ]{2,}", " ", text).strip()
    return _clip(text, limit)


def _pretty_json(data: Any) -> str:
    try:
        return json.dumps(data, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        return str(data)


def _signal_time_text(fields: Mapping[str, Any]) -> tuple[str, str] | None:
    """把 time（推测为微秒时间戳）换算成北京时间；仅用于展示。"""
    if "time" not in fields or fields["time"] is None or isinstance(fields["time"], bool):
        return None
    try:
        raw_number = float(fields["time"])
    except (TypeError, ValueError):
        return None
    if not 1e14 <= raw_number <= 1e17:
        return None
    try:
        dt = datetime.fromtimestamp(raw_number / 1_000_000, tz=UTC).astimezone(BEIJING_TZ)
    except (OverflowError, OSError, ValueError):
        return None
    return _scalar_text(fields["time"]), dt.strftime("%Y-%m-%d %H:%M:%S")


def _batch_counts(items: list[SignalItem]) -> dict[str, int]:
    counts = {"buy": 0, "sell": 0, "pending": 0, "other": 0, "missing": 0}
    for item in items:
        counts[item.side] = counts.get(item.side, 0) + 1
    return counts


def _batch_summary(counts: dict[str, int], total: int) -> str:
    parts = [f"买入 {counts.get('buy', 0)}", f"卖出 {counts.get('sell', 0)}"]
    if counts.get("pending"):
        parts.append(f"待处理 {counts['pending']}")
    if counts.get("other"):
        parts.append(f"其他 {counts['other']}")
    if counts.get("missing"):
        parts.append(f"类型缺失 {counts['missing']}")
    return f"批量信号 {total} 只（" + " / ".join(parts) + "）"


def _subject_prefix(settings: Settings) -> str:
    return settings.subject_prefix.strip() or "[开单信号]"


def _channel_text(channel: Any, limit: int = 120) -> str:
    """频道名只写入邮件内容；日志路径不得调用本函数。"""
    if not channel:
        return ""
    return _header_text(channel, limit)


def _channels_label(channels: Iterable[str], limit: int = 240) -> str:
    labels: list[str] = []
    for channel in channels:
        label = _channel_text(channel, 80)
        if label:
            labels.append(label)
    return _clip("、".join(labels), limit)


def _subject_with_channel(settings: Settings, rest: str, channel: Any = "") -> str:
    prefix = _subject_prefix(settings)
    tag = _channel_text(channel, 64)
    head = f"{prefix}[{tag}]" if tag else prefix
    return _header_text(f"{head} {rest}")


def _source_heading(base: str, channel: Any) -> str:
    name = _channel_text(channel)
    return f"【{base} · 频道 {name}】" if name else f"【{base}】"


def _source_eyebrow(base: str, channel: Any) -> str:
    name = _channel_text(channel)
    return f"{base} · 频道 {name}" if name else base


def _source_html(channel: Any) -> str:
    name = _channel_text(channel)
    if not name:
        return ""
    return (
        '<p style="margin:0 0 12px;font-size:13px;color:#52606d;">'
        f"来源频道：<strong>{html.escape(name)}</strong></p>"
    )


def _single_subject(settings: Settings, item: SignalItem, channel: str = "") -> str:
    parts = [
        _header_text(item.label, 24),
        _header_text(_clip(item.code, 32), 32),
        "· 策略 " + _header_text(_clip(item.strategy, 40), 40),
    ]
    if item.price is not None:
        parts.append("· 信号价 " + _header_text(_clip(item.price, 24), 24))
    return _subject_with_channel(settings, " ".join(parts), channel)


def _single_rows(item: SignalItem, channel: str = "") -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    channel_name = _channel_text(channel)
    if channel_name:
        rows.append(("来源频道", channel_name))
    rows.extend(
        [
            ("方向", item.label),
            ("证券代码", item.code),
            ("策略", item.strategy),
        ]
    )
    if item.price is not None:
        rows.append(("信号价", item.price))
    signal_time = _signal_time_text(item.fields)
    if signal_time is not None:
        rows.append(("信号时间（由 time 换算）", f"{signal_time[1]}（time={signal_time[0]}）"))
    for key, value in item.fields.items():
        if key in {"code", "strategy", "price"}:
            continue
        rows.append((str(key), _scalar_text(value)))
    return rows


def _batch_item_line(index: int, item: SignalItem) -> str:
    parts = [f"{index}. {item.label} {item.code}"]
    if item.strategy and item.strategy != "（空）":
        parts.append(f"策略 {item.strategy}")
    if item.price is not None:
        parts.append(f"信号价 {item.price}")
    return " · ".join(parts)


def _html_shell(title: str, eyebrow: str, badge: str, badge_bg: str, body_html: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title></head>
<body style="margin:0;padding:16px;background:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',Arial,sans-serif;color:#1f2933;line-height:1.6;">
  <div style="max-width:720px;margin:0 auto;background:#ffffff;border:1px solid #e4e7eb;border-radius:8px;overflow:hidden;">
    <div style="padding:16px 20px;background:#1f2933;color:#ffffff;">
      <div style="font-size:13px;opacity:.85;">{html.escape(eyebrow)}</div>
      <div style="font-size:20px;font-weight:700;margin-top:6px;">
        <span style="display:inline-block;padding:2px 10px;border-radius:999px;background:{badge_bg};color:#ffffff;font-size:14px;vertical-align:middle;">{html.escape(badge)}</span>
        <span style="vertical-align:middle;margin-left:8px;word-break:break-all;">{html.escape(title)}</span>
      </div>
    </div>
    <div style="padding:16px 20px;">
      <div style="margin:0 0 16px;padding:10px 12px;background:#fff8e6;border-left:4px solid #d99a00;color:#5c4400;font-size:13px;">
        本邮件仅表示监听频道收到了<strong>原始开单信号</strong>，<strong>不是成交回报</strong>，也不代表实际委托已提交或成交。
      </div>
      {body_html}
      <div style="margin-top:20px;padding-top:12px;border-top:1px solid #e4e7eb;color:#7b8794;font-size:12px;">
        本邮件由 signal-notifier 自动发送。再次提醒：这不是成交回报，也不代表实际委托已提交或成交。
      </div>
    </div>
  </div>
</body>
</html>"""


def _html_ops_shell(
    title: str, eyebrow: str, badge: str, badge_bg: str, body_html: str
) -> str:
    """运维告警邮件 HTML 外壳；不使用“监听频道收到了原始开单信号”的话术。"""
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title></head>
<body style="margin:0;padding:16px;background:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',Arial,sans-serif;color:#1f2933;line-height:1.6;">
  <div style="max-width:720px;margin:0 auto;background:#ffffff;border:1px solid #e4e7eb;border-radius:8px;overflow:hidden;">
    <div style="padding:16px 20px;background:#1f2933;color:#ffffff;">
      <div style="font-size:13px;opacity:.85;">{html.escape(eyebrow)}</div>
      <div style="font-size:20px;font-weight:700;margin-top:6px;">
        <span style="display:inline-block;padding:2px 10px;border-radius:999px;background:{badge_bg};color:#ffffff;font-size:14px;vertical-align:middle;">{html.escape(badge)}</span>
        <span style="vertical-align:middle;margin-left:8px;word-break:break-all;">{html.escape(title)}</span>
      </div>
    </div>
    <div style="padding:16px 20px;">
      <div style="margin:0 0 16px;padding:10px 12px;background:#fff8e6;border-left:4px solid #d99a00;color:#5c4400;font-size:13px;">
        本邮件仅用于通知<strong>自动触发或运行异常</strong>，不代表收到任何原始开单信号，<strong>不是成交回报</strong>，也不代表实际委托已提交或成交。
      </div>
      {body_html}
      <div style="margin-top:20px;padding-top:12px;border-top:1px solid #e4e7eb;color:#7b8794;font-size:12px;">
        本邮件由 signal-notifier 自动发送，仅用于自动触发/运行异常通知。
      </div>
    </div>
  </div>
</body>
</html>"""


def _html_rows_table(rows: list[tuple[str, str]]) -> str:
    trs = []
    for key, value in rows:
        trs.append(
            '<tr>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;color:#52606d;white-space:nowrap;vertical-align:top;width:170px;">{html.escape(key)}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;word-break:break-all;"><code style="font-family:Consolas,Menlo,monospace;font-size:13px;white-space:pre-wrap;">{html.escape(value)}</code></td>'
            '</tr>'
        )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;border:1px solid #e4e7eb;border-radius:6px;overflow:hidden;font-size:14px;margin:0 0 16px;">'
        + "".join(trs)
        + "</table>"
    )


def _html_raw_blocks(pretty: str | None, raw: str) -> str:
    style_pre = (
        "margin:0 0 14px;padding:12px;background:#f7f8fa;border:1px solid #e4e7eb;"
        "border-radius:6px;font-family:Consolas,Menlo,monospace;font-size:12px;"
        "line-height:1.5;white-space:pre-wrap;word-break:break-all;color:#1f2933;"
    )
    style_h = "margin:0 0 6px;font-size:13px;color:#52606d;font-weight:600;"
    blocks = []
    if pretty is not None:
        blocks.append(
            f'<div style="{style_h}">原始消息（格式化 JSON）</div>'
            f'<pre style="{style_pre}">{html.escape(pretty)}</pre>'
        )
    blocks.append(
        f'<div style="{style_h}">原始消息（未经格式化）</div>'
        f'<pre style="{style_pre}">{html.escape(raw)}</pre>'
    )
    return "".join(blocks)


def _badge_style(side: str) -> str:
    return {"buy": "#c0392b", "sell": "#1e8449"}.get(side, "#8a6d1d")


def render_single(
    settings: Settings,
    item: SignalItem,
    raw: str,
    received_at: datetime | None = None,
    channel: str = "",
) -> tuple[str, str, str]:
    received = format_beijing(received_at or beijing_now())
    subject = _single_subject(settings, item, channel)
    rows = _single_rows(item, channel)
    pretty = _pretty_json(item.fields)
    notes = [SINGLE_TYPE_NOTE] if item.side not in {"buy", "sell"} else []

    text_lines = [
        _source_heading("原始开单信号提醒", channel),
        "",
        f"[重要] {IMPORTANT_NOTICE}",
        "",
        *[f"{key}: {value}" for key, value in rows],
        f"接收时间（北京时间）: {received}",
        "",
    ]
    if notes:
        text_lines.extend(["[说明] " + note for note in notes] + [""])
    text_lines.extend(
        [
            "原始消息（格式化 JSON）:",
            pretty,
            "",
            "原始消息（未经格式化）:",
            raw,
            "",
            "--",
            _FOOTER,
        ]
    )
    text = "\n".join(text_lines)

    body_parts = [_html_rows_table(rows)]
    for note in notes:
        body_parts.append(
            '<div style="margin:0 0 14px;padding:10px 12px;background:#f7f8fa;border-left:4px solid #9aa5b1;color:#3e4c59;font-size:13px;">'
            f"{html.escape(note)}</div>"
        )
    body_parts.append(
        f'<p style="margin:0 0 14px;font-size:13px;color:#52606d;">接收时间（北京时间）：{html.escape(received)}</p>'
    )
    body_parts.append(_html_raw_blocks(pretty, raw))
    title = f"{item.label} {item.code}"
    html_body = _html_shell(
        title,
        _source_eyebrow("原始开单信号提醒", channel),
        item.label,
        _badge_style(item.side),
        "".join(body_parts),
    )
    return subject, text, html_body


def render_batch(
    settings: Settings,
    items: list[SignalItem],
    raw: str,
    data: Any,
    received_at: datetime | None = None,
    channel: str = "",
) -> tuple[str, str, str]:
    received = format_beijing(received_at or beijing_now())
    summary = _batch_summary(_batch_counts(items), len(items))
    subject = _subject_with_channel(settings, summary, channel)
    channel_name = _channel_text(channel)
    pretty = _pretty_json(data)

    item_lines = [_batch_item_line(i, item) for i, item in enumerate(items, 1)]
    text_lines = [
        _source_heading("原始开单信号提醒 · 批量", channel),
        "",
        f"[重要] {IMPORTANT_NOTICE}",
        "",
    ]
    if channel_name:
        text_lines.extend([f"来源频道: {channel_name}", ""])
    text_lines.extend(
        [
            summary,
            "",
            *item_lines,
            "",
            "[说明] " + BATCH_TYPE_NOTE,
            f"接收时间（北京时间）: {received}",
            "",
            "原始消息（格式化 JSON）:",
            pretty,
            "",
            "原始消息（未经格式化）:",
            raw,
            "",
            "--",
            _FOOTER,
        ]
    )
    text = "\n".join(text_lines)

    trs = []
    for i, item in enumerate(items, 1):
        bg = "#c0392b" if item.side == "buy" else "#1e8449" if item.side == "sell" else "#8a6d1d"
        strategy = "" if item.strategy == "（空）" else item.strategy
        trs.append(
            "<tr>"
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;color:#7b8794;vertical-align:top;">{i}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;vertical-align:top;white-space:nowrap;"><span style="display:inline-block;padding:1px 8px;border-radius:999px;background:{bg};color:#ffffff;font-size:12px;">{html.escape(item.label)}</span></td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;vertical-align:top;"><code style="font-family:Consolas,Menlo,monospace;font-size:13px;word-break:break-all;">{html.escape(item.code)}</code></td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;vertical-align:top;word-break:break-all;">{html.escape(strategy)}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;vertical-align:top;"><code style="font-family:Consolas,Menlo,monospace;font-size:13px;word-break:break-all;">{html.escape(item.price or "—")}</code></td>'
            "</tr>"
        )
    table = (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;border:1px solid #e4e7eb;border-radius:6px;overflow:hidden;font-size:14px;margin:0 0 16px;">'
        '<tr style="background:#f7f8fa;color:#52606d;font-size:12px;">'
        '<th style="padding:8px 10px;text-align:left;border-bottom:1px solid #e4e7eb;">#</th>'
        '<th style="padding:8px 10px;text-align:left;border-bottom:1px solid #e4e7eb;">方向</th>'
        '<th style="padding:8px 10px;text-align:left;border-bottom:1px solid #e4e7eb;">代码</th>'
        '<th style="padding:8px 10px;text-align:left;border-bottom:1px solid #e4e7eb;">策略</th>'
        '<th style="padding:8px 10px;text-align:left;border-bottom:1px solid #e4e7eb;">信号价</th>'
        "</tr>" + "".join(trs) + "</table>"
    )
    body_parts = []
    source_html = _source_html(channel)
    if source_html:
        body_parts.append(source_html)
    body_parts.extend(
        [
            f'<p style="margin:0 0 12px;font-size:15px;font-weight:600;">{html.escape(summary)}</p>',
            table,
            (
                '<div style="margin:0 0 14px;padding:10px 12px;background:#f7f8fa;border-left:4px solid #9aa5b1;color:#3e4c59;font-size:13px;">'
                f"{html.escape(BATCH_TYPE_NOTE)}</div>"
            ),
            f'<p style="margin:0 0 14px;font-size:13px;color:#52606d;">接收时间（北京时间）：{html.escape(received)}</p>',
            _html_raw_blocks(pretty, raw),
        ]
    )
    html_body = _html_shell(
        f"批量信号 {len(items)} 只",
        _source_eyebrow("原始开单信号提醒 · 批量", channel),
        "批量",
        "#52606d",
        "".join(body_parts),
    )
    return subject, text, html_body


def render_unknown(
    settings: Settings,
    raw: str,
    reason: str,
    received_at: datetime | None = None,
    channel: str = "",
) -> tuple[str, str, str]:
    received = format_beijing(received_at or beijing_now())
    subject = _subject_with_channel(settings, "未识别消息", channel)
    channel_name = _channel_text(channel)
    text_lines = [
        _source_heading("原始开单信号提醒 · 未识别消息", channel),
        "",
        f"[重要] {IMPORTANT_NOTICE}",
        "",
    ]
    if channel_name:
        text_lines.extend([f"来源频道: {channel_name}", ""])
    text_lines.extend(
        [
            "监听频道收到了一条未识别为开单信号的消息，原样转发如下，请自行判断。",
            f"分类原因: {reason}",
            f"接收时间（北京时间）: {received}",
            "",
            "原始消息（未经格式化）:",
            raw,
            "",
            "--",
            _FOOTER,
        ]
    )
    text = "\n".join(text_lines)
    body = (
        _source_html(channel)
        + '<p style="margin:0 0 12px;font-size:14px;">监听频道收到了一条未识别为开单信号的消息，原样转发如下，请自行判断。</p>'
        f'<p style="margin:0 0 12px;font-size:13px;color:#52606d;">分类原因：{html.escape(reason)}<br>接收时间（北京时间）：{html.escape(received)}</p>'
        + _html_raw_blocks(None, raw)
    )
    html_body = _html_shell(
        "未识别消息", _source_eyebrow("原始开单信号提醒", channel), "未识别", "#8a6d1d", body
    )
    return subject, text, html_body


def render_signal(
    settings: Settings,
    classification: Classification,
    received_at: datetime | None = None,
    channel: str = "",
) -> tuple[str, str, str]:
    if classification.kind == KIND_SINGLE:
        item = classification.items[0]
        return render_single(settings, item, classification.raw, received_at, channel)
    if classification.kind == KIND_BATCH:
        return render_batch(
            settings,
            classification.items,
            classification.raw,
            classification.data,
            received_at,
            channel,
        )
    if classification.kind == KIND_UNKNOWN:
        return render_unknown(
            settings, classification.raw, classification.reason, received_at, channel
        )
    raise ValueError(f"不可渲染的消息类型: {classification.kind}")


def render_test_mail(settings: Settings, now: datetime | None = None) -> tuple[str, str, str]:
    moment = format_beijing(now or beijing_now())
    subject = _header_text(f"{_subject_prefix(settings)} 邮件通道测试")
    channels_label = _channels_label(settings.redis_channels)
    text_lines = [
        "【邮件通道测试】",
        "",
        "这是一封由 signal-notifier 发送的测试邮件。",
        "如果你收到这封邮件，说明 GitHub Actions / 本机到 SMTP 服务器的发信链路可用。",
        "注意：测试邮件发送成功不代表 Redex 频道已连接，也不代表曾收到任何开单信号。",
    ]
    if channels_label:
        text_lines.append(f"已配置监听频道: {channels_label}")
    text_lines.extend(
        [
            "",
            f"发送时间（北京时间）: {moment}",
            "",
            "--",
            _FOOTER,
        ]
    )
    text = "\n".join(text_lines)
    extra = ""
    if channels_label:
        extra = (
            '<p style="margin:0 0 12px;font-size:14px;">已配置监听频道：'
            f"<strong>{html.escape(channels_label)}</strong></p>"
        )
    body = (
        '<p style="margin:0 0 12px;font-size:14px;">这是一封由 <strong>signal-notifier</strong> 发送的测试邮件。</p>'
        '<p style="margin:0 0 12px;font-size:14px;">如果你收到这封邮件，说明 GitHub Actions / 本机到 SMTP 服务器的发信链路可用。</p>'
        + extra
        + '<p style="margin:0 0 12px;padding:10px 12px;background:#f7f8fa;border-left:4px solid #9aa5b1;color:#3e4c59;font-size:13px;">'
        "测试邮件发送成功<strong>不代表</strong> Redex 频道已连接，也不代表曾收到任何开单信号。</p>"
        f'<p style="margin:0;font-size:13px;color:#52606d;">发送时间（北京时间）：{html.escape(moment)}</p>'
    )
    html_body = _html_shell("邮件通道测试", "信号监听脚本", "测试", "#52606d", body)
    return subject, text, html_body


def render_startup(
    settings: Settings,
    mode_desc: str,
    deadline: datetime,
    now: datetime | None = None,
) -> tuple[str, str, str]:
    moment = format_beijing(now or beijing_now())
    deadline_text = format_beijing(deadline)
    channels_label = _channels_label(settings.redis_channels)
    subject = _subject_with_channel(settings, "监听已启动", channels_label)
    text_lines = [
        "【监听已启动】",
        "",
        "signal-notifier 已开始监听 Redex 频道，收到新的原始开单信号后会按配置发送提醒邮件。",
        "本邮件只表示监听启动，不代表已收到任何信号、已委托或已成交。",
        "",
    ]
    if channels_label:
        text_lines.append(f"监听频道: {channels_label}")
    text_lines.extend(
        [
            f"运行模式: {mode_desc}",
            f"启动时间（北京时间）: {moment}",
            f"计划截止时间（北京时间）: {deadline_text}",
            "",
            "--",
            _FOOTER,
        ]
    )
    text = "\n".join(text_lines)
    channel_row = ""
    if channels_label:
        channel_row = (
            '<tr><td style="padding:8px 10px;color:#52606d;border-bottom:1px solid #eef0f2;width:200px;">监听频道</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;word-break:break-all;">{html.escape(channels_label)}</td></tr>'
        )
    body = (
        '<p style="margin:0 0 12px;font-size:14px;">signal-notifier 已开始监听 Redex 频道，收到新的原始开单信号后会按配置发送提醒邮件。</p>'
        '<p style="margin:0 0 12px;padding:10px 12px;background:#f7f8fa;border-left:4px solid #9aa5b1;color:#3e4c59;font-size:13px;">'
        "本邮件只表示监听启动，不代表已收到任何信号、已委托或已成交。</p>"
        '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;border:1px solid #e4e7eb;font-size:14px;">'
        + channel_row
        + f'<tr><td style="padding:8px 10px;color:#52606d;border-bottom:1px solid #eef0f2;width:200px;">运行模式</td><td style="padding:8px 10px;border-bottom:1px solid #eef0f2;">{html.escape(mode_desc)}</td></tr>'
        f'<tr><td style="padding:8px 10px;color:#52606d;border-bottom:1px solid #eef0f2;">启动时间（北京时间）</td><td style="padding:8px 10px;border-bottom:1px solid #eef0f2;">{html.escape(moment)}</td></tr>'
        f'<tr><td style="padding:8px 10px;color:#52606d;">计划截止时间（北京时间）</td><td style="padding:8px 10px;">{html.escape(deadline_text)}</td></tr>'
        "</table>"
    )
    html_body = _html_shell("监听已启动", "信号监听脚本", "启动", "#2b6cb0", body)
    return subject, text, html_body


def render_redis_alert(
    settings: Settings,
    failure_count: int,
    error_text: str,
    now: datetime | None = None,
    channels: Iterable[str] | None = None,
) -> tuple[str, str, str]:
    moment = format_beijing(now or beijing_now())
    safe_error = settings.redact(error_text)
    channels_label = _channels_label(settings.redis_channels if channels is None else channels)
    subject = _subject_with_channel(settings, "监听异常：Redex 订阅连续失败", channels_label)
    text_lines = [
        "【监听异常：Redex 订阅连接连续失败】",
        "",
        "signal-notifier 无法正常订阅 Redex 频道，期间可能漏掉开单信号。脚本会继续自动重连。",
        "",
    ]
    if channels_label:
        text_lines.append(f"监听频道: {channels_label}")
    text_lines.extend(
        [
            f"连续失败次数: {failure_count}",
            f"最近一次错误: {safe_error}",
            f"记录时间（北京时间）: {moment}",
            "告警节流: 同一轮连接异常最多每 30 分钟提醒一次。",
            "",
            "--",
            _FOOTER,
        ]
    )
    text = "\n".join(text_lines)
    channel_row = ""
    if channels_label:
        channel_row = (
            '<tr><td style="padding:8px 10px;color:#52606d;border-bottom:1px solid #eef0f2;width:180px;">监听频道</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eef0f2;word-break:break-all;">{html.escape(channels_label)}</td></tr>'
        )
    body = (
        '<p style="margin:0 0 12px;font-size:14px;">signal-notifier 无法正常订阅 Redex 频道，期间<strong>可能漏掉开单信号</strong>。脚本会继续自动重连。</p>'
        '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;border:1px solid #e4e7eb;font-size:14px;margin-bottom:14px;">'
        + channel_row
        + f'<tr><td style="padding:8px 10px;color:#52606d;border-bottom:1px solid #eef0f2;width:180px;">连续失败次数</td><td style="padding:8px 10px;border-bottom:1px solid #eef0f2;">{failure_count}</td></tr>'
        f'<tr><td style="padding:8px 10px;color:#52606d;border-bottom:1px solid #eef0f2;">最近一次错误</td><td style="padding:8px 10px;border-bottom:1px solid #eef0f2;word-break:break-all;"><code>{html.escape(safe_error)}</code></td></tr>'
        f'<tr><td style="padding:8px 10px;color:#52606d;">记录时间（北京时间）</td><td style="padding:8px 10px;">{html.escape(moment)}</td></tr>'
        "</table>"
        '<p style="margin:0;font-size:13px;color:#52606d;">告警节流：同一轮连接异常最多每 30 分钟提醒一次；恢复后只写日志，不再单独发恢复邮件。</p>'
    )
    html_body = _html_shell("Redex 订阅连接异常", "信号监听脚本", "异常", "#c0392b", body)
    return subject, text, html_body


def _window_alert_key(window: str) -> str:
    return window if window in WINDOW_ALERT_LABELS else "unknown"


def _window_alert_label(window: str) -> str:
    return WINDOW_ALERT_LABELS[_window_alert_key(window)]


def _window_alert_suffix(window: str) -> str:
    return {
        "morning": "（上午窗口）",
        "afternoon": "（下午窗口）",
        "unknown": "（自动窗口，时段未识别）",
    }[_window_alert_key(window)]


def _safe_public_url(value: Any) -> str:
    candidate = str(value or "").strip()
    if not candidate or len(candidate) > 300:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return ""
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return candidate


def _html_bullet_list(items: Iterable[str]) -> str:
    lis = "".join(f"<li>{html.escape(str(item))}</li>" for item in items)
    return f'<ul style="margin:0 0 14px;padding-left:22px;font-size:14px;">{lis}</ul>'


def _html_number_list(items: Iterable[str]) -> str:
    lis = "".join(f"<li>{html.escape(str(item))}</li>" for item in items)
    return f'<ol style="margin:0 0 14px;padding-left:22px;font-size:14px;">{lis}</ol>'


def render_run_failure_alert(
    settings: Settings,
    window: str,
    now: datetime | None = None,
    run_url: str = "",
) -> tuple[str, str, str]:
    """GitHub Actions 自动运行失败时的运维告警；不涉及真实频道名或信号内容。"""
    moment = format_beijing(now or beijing_now())
    label = _window_alert_label(window)
    subject = _header_text(
        f"{_subject_prefix(settings)} 自动运行失败告警{_window_alert_suffix(window)}"
    )
    safe_url = _safe_public_url(run_url)
    rows = [
        ("告警类型", "GitHub Actions 自动运行失败"),
        ("运行窗口", label),
        ("检测时间（北京时间）", moment),
    ]
    if safe_url:
        rows.append(("运行链接", safe_url))
    impacts = [
        "若失败发生在监听启动后，本窗口期间可能漏掉部分原始开单信号。",
        "若失败发生在启动前，本窗口可能尚未开始监听。",
    ]
    suggestions = [
        "打开 GitHub Actions 查看本次运行日志（正常日志不含真实频道名、凭据与信号详情）。",
        "若失败与 SMTP 配置或网络有关，这封告警邮件本身也可能无法送达；请同时查看 GitHub Actions 页面、cron-job.org 任务历史与外部心跳（如已配置 healthchecks.io）。",
        "cron-job.org 请求成功（HTTP 204）只代表 GitHub 已受理 dispatch，不代表本次 Actions 运行成功。",
    ]
    text_lines = [
        "【自动运行失败告警】",
        "",
        "signal-notifier 检测到一次自动运行的 GitHub Actions 作业以失败状态结束，可能有步骤失败，监听未正常完成。",
        "",
        f"[边界] {OPS_NOTICE}",
        "",
        *[f"{key}: {value}" for key, value in rows],
        "",
        "可能影响:",
        *[f"- {item}" for item in impacts],
        "",
        "建议排查:",
        *[f"{index}. {item}" for index, item in enumerate(suggestions, 1)],
        "",
        "--",
        _OPS_FOOTER,
    ]
    text = "\n".join(text_lines)
    body = (
        '<p style="margin:0 0 12px;font-size:14px;">signal-notifier 检测到一次自动运行的 '
        "<strong>GitHub Actions 作业以失败状态结束</strong>，可能有步骤失败，监听未正常完成。</p>"
        + _html_rows_table(rows)
        + '<div style="margin:0 0 6px;font-size:13px;color:#52606d;font-weight:600;">可能影响</div>'
        + _html_bullet_list(impacts)
        + '<div style="margin:0 0 6px;font-size:13px;color:#52606d;font-weight:600;">建议排查</div>'
        + _html_number_list(suggestions)
    )
    html_body = _html_ops_shell(
        "自动运行失败告警", "信号监听 · 运行告警", "失败", "#c0392b", body
    )
    return subject, text, html_body


def render_trigger_guard_alert(
    settings: Settings,
    window: str,
    *,
    reason: str = TRIGGER_GUARD_MISSING,
    observed_status: str = "",
    now: datetime | None = None,
    deadline: datetime | None = None,
) -> tuple[str, str, str]:
    """GitHub schedule 后备运行前的触发检查告警；不涉及真实频道名或信号内容。"""
    moment_dt = now or beijing_now()
    moment = format_beijing(moment_dt)
    label = _window_alert_label(window)
    if reason == TRIGGER_GUARD_UNHEALTHY:
        subject = _header_text(
            f"{_subject_prefix(settings)} cron-job.org 触发的运行异常{_window_alert_suffix(window)}"
        )
        title = "cron-job.org 触发的运行异常"
        badge = "运行异常"
        lead = (
            "GitHub Actions schedule 后备运行启动前，触发检查发现今天该窗口有由 cron-job.org 发起的 "
            "workflow_dispatch 运行，但没有任何成功、排队或进行中的运行。"
        )
        causes = [
            "GitHub Actions 运行失败、被取消或超时；触发本身可能已成功，但随后的运行异常。",
            "若运行日志显示测试、依赖安装、配置或订阅失败，请按日志修复；若没有运行日志，请检查 workflow 是否被禁用。",
        ]
    else:
        subject = _header_text(
            f"{_subject_prefix(settings)} cron-job.org 主触发异常{_window_alert_suffix(window)}"
        )
        title = "cron-job.org 主触发异常"
        badge = "主触发"
        lead = (
            "GitHub Actions schedule 后备运行启动前，触发检查未发现今天该窗口有任何由 cron-job.org 发起的 "
            "workflow_dispatch 运行记录（无论成功、排队还是进行中）。"
        )
        causes = [
            "cron-job.org 任务未执行、被禁用、请求超时或返回非成功状态。",
            "GitHub PAT 失效或权限不足，或 GitHub 未受理 dispatch、未创建 Actions 运行。",
        ]
    rows: list[tuple[str, str]] = [
        ("告警类型", "cron-job.org 触发检查"),
        ("运行窗口", label),
        ("检查时间（北京时间）", moment),
    ]
    if observed_status:
        rows.append(("检测到的相关运行", _header_text(observed_status, 160)))
    coverage_lines: list[str] = []
    if deadline is not None:
        deadline_text = format_beijing(deadline)
        rows.append(("窗口截止时间（北京时间）", deadline_text))
        if moment_dt.astimezone(BEIJING_TZ) >= deadline.astimezone(BEIJING_TZ):
            coverage_lines.append(
                f"本窗口截止时间（北京时间 {deadline_text}）已过，本次 GitHub schedule 后备运行无法再监听本窗口；本时段可能漏掉开单信号。"
            )
        else:
            coverage_lines.append(
                f"本窗口仍在运行期内（截止北京时间 {deadline_text}）。本次 GitHub schedule 后备运行会继续尝试启动监听，"
                "若成功订阅可覆盖剩余时段；但从计划触发到现在的延迟期间仍可能漏掉信号。"
            )
    else:
        coverage_lines.append("请结合 GitHub Actions 页面确认本次备用运行是否能在窗口内接管监听。")
    suggestions = [
        "查看 cron-job.org 控制台对应任务的执行历史与下次执行时间；正常应看到计划时间附近 status=1、HTTP 204。",
        "若历史为 401/403、超时或请求失败：检查/轮换 GitHub PAT，更新后重新运行 setup_jobs.py。",
        "cron-job.org 的失败/恢复/自动停用通知依赖控制台 Settings → Notification channels 中已启用并完成确认的邮箱渠道；REST API 只能设置任务级通知开关，无法创建或确认邮箱渠道。",
        "若已有运行但失败：查看 GitHub Actions 日志；若未配置独立心跳（healthchecks.io），建议配置 HEARTBEAT_MORNING_URL / HEARTBEAT_AFTERNOON_URL，以便在 cron-job.org 完全不触发时也能收到邮件告警。",
        "若在交易时段且无法及时恢复，可在 GitHub Actions 手动 Run workflow 并选择对应 window。",
    ]
    text_lines = [
        f"【{title}】",
        "",
        lead,
        "",
        "可能原因:",
        *[f"- {item}" for item in causes],
        "",
        f"[边界] {OPS_NOTICE}",
        "",
        *[f"{key}: {value}" for key, value in rows],
        "",
        "对本窗口的影响:",
        *[f"- {item}" for item in coverage_lines],
        "",
        "建议排查:",
        *[f"{index}. {item}" for index, item in enumerate(suggestions, 1)],
        "",
        "--",
        _OPS_FOOTER,
    ]
    text = "\n".join(text_lines)
    body = (
        f'<p style="margin:0 0 12px;font-size:14px;">{html.escape(lead)}</p>'
        + _html_rows_table(rows)
        + '<div style="margin:0 0 6px;font-size:13px;color:#52606d;font-weight:600;">可能原因</div>'
        + _html_bullet_list(causes)
        + '<div style="margin:0 0 6px;font-size:13px;color:#52606d;font-weight:600;">对本窗口的影响</div>'
        + _html_bullet_list(coverage_lines)
        + '<div style="margin:0 0 6px;font-size:13px;color:#52606d;font-weight:600;">建议排查</div>'
        + _html_number_list(suggestions)
    )
    html_body = _html_ops_shell(title, "信号监听 · 触发检查", badge, "#b7791f", body)
    return subject, text, html_body


# ---------------------------------------------------------------------------
# 去重、告警节流、SMTP 与邮件队列
# ---------------------------------------------------------------------------

class DedupeCache:
    """按 (频道, 原始消息) 做短窗口内存去重；不同频道互不影响，不跨进程/运行持久化。"""

    def __init__(self, ttl_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._seen: dict[str, float] = {}

    def is_duplicate(self, raw: str, channel: str = "") -> bool:
        if self.ttl_seconds <= 0:
            return False
        now = self._clock()
        expired = [key for key, expiry in self._seen.items() if expiry <= now]
        for key in expired:
            del self._seen[key]
        payload = f"{channel}\x00{raw}" if channel else raw
        digest = hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()
        expiry = self._seen.get(digest)
        if expiry is not None and expiry > now:
            return True
        self._seen[digest] = now + self.ttl_seconds
        return False


class RedisAlertTracker:
    """Redis 连续失败计数与告警冷却。threshold=0 表示关闭。"""

    def __init__(
        self,
        threshold: int,
        cooldown: float = REDIS_ALERT_COOLDOWN,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.threshold = threshold
        self.cooldown = cooldown
        self._clock = clock
        self.failures = 0
        self._last_alert_at: float | None = None

    def record_failure(self) -> bool:
        self.failures += 1
        if self.threshold <= 0 or self.failures < self.threshold:
            return False
        now = self._clock()
        if self._last_alert_at is None or now - self._last_alert_at >= self.cooldown:
            self._last_alert_at = now
            return True
        return False

    def record_success(self) -> int:
        previous = self.failures
        self.failures = 0
        return previous


def build_message(settings: Settings, subject: str, text: str, html_body: str) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.mail_from or settings.smtp_user
    message["To"] = ", ".join(settings.mail_to)
    if settings.mail_cc:
        message["Cc"] = ", ".join(settings.mail_cc)
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid()
    message.set_content(text)
    message.add_alternative(html_body, subtype="html")
    return message


class SmtpSender:
    """构建 MIME 邮件并通过 SMTP 发送；异常交给上层重试。"""

    def __init__(self, settings: Settings, *, timeout: float = SMTP_TIMEOUT):
        self.settings = settings
        self.timeout = timeout

    def send(self, subject: str, text: str, html_body: str) -> None:
        s = self.settings
        if not (s.smtp_host and s.smtp_user and s.mail_from and s.mail_to):
            raise RuntimeError("SMTP 配置不完整")
        message = build_message(s, subject, text, html_body)
        envelope_to = list(s.mail_to) + list(s.mail_cc)
        security = s.smtp_security
        use_ssl = security == "ssl" or (security == "auto" and s.smtp_port == 465)
        context = ssl.create_default_context() if security != "none" else None
        server: smtplib.SMTP | None = None
        try:
            if use_ssl:
                server = smtplib.SMTP_SSL(
                    host=s.smtp_host, port=s.smtp_port, timeout=self.timeout, context=context
                )
            else:
                server = smtplib.SMTP(host=s.smtp_host, port=s.smtp_port, timeout=self.timeout)
            if security == "starttls" or (security == "auto" and not use_ssl and s.smtp_port == 587):
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
            elif security == "auto" and not use_ssl:
                # 非 465/587 端口：服务器声明支持 STARTTLS 时才升级
                code, _ = server.ehlo()
                if 200 <= code < 300 and server.has_extn("starttls"):
                    server.starttls(context=context)
                    server.ehlo()
            server.login(s.smtp_user, s.smtp_pass)
            server.send_message(message, from_addr=s.mail_from, to_addrs=envelope_to)
        finally:
            if server is not None:
                try:
                    server.quit()
                except Exception:
                    try:
                        server.close()
                    except Exception:
                        pass


@dataclass
class OutgoingMail:
    mail_id: int
    kind: str
    subject: str
    text: str
    html: str
    initial: bool = True
    retries: int = 0
    next_attempt_at: float = 0.0
    channel: str = field(default="", repr=False)


class MailDispatcher:
    """后台发信线程：新邮件立即尝试（共 3 次），失败进入内存待重试队列并指数退避。

    日志只写邮件编号和类别，不写主题、正文、收件人或频道名，避免公开仓库的 Actions 日志泄漏。
    不同来源频道的邮件至少错开 channel_stagger_seconds 秒发送；同一频道不额外等待。
    """

    def __init__(
        self,
        send_func: Callable[[str, str, str], None],
        *,
        logger: logging.Logger = LOG,
        redact: Callable[[Any], str] = lambda value: str(value),
        initial_attempts: int = INITIAL_ATTEMPTS,
        initial_delays: tuple[float, ...] = INITIAL_DELAYS,
        pending_backoff: tuple[float, ...] = PENDING_BACKOFF,
        flush_seconds: float = FLUSH_SECONDS,
        channel_stagger_seconds: float = CHANNEL_STAGGER_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._send_func = send_func
        self._logger = logger
        self._redact = redact
        self._initial_attempts = max(1, initial_attempts)
        self._initial_delays = tuple(initial_delays)
        self._pending_backoff = tuple(pending_backoff) or (30.0,)
        self._flush_seconds = max(0.0, flush_seconds)
        self._channel_stagger = max(0.0, channel_stagger_seconds)
        self._clock = clock
        self._sleep = sleep
        self._cv = threading.Condition()
        self._items: list[OutgoingMail] = []
        self._closing = False
        self._flush_deadline: float | None = None
        self._flush_budget = self._flush_seconds
        self._next_id = 0
        self._thread: threading.Thread | None = None
        self._last_dispatch_channel = ""
        self._last_dispatch_at = 0.0

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="mail-dispatcher", daemon=True)
        self._thread.start()

    def submit(
        self,
        subject: str,
        text: str,
        html_body: str,
        kind: str = "提醒",
        channel: str = "",
    ) -> None:
        with self._cv:
            if self._closing:
                raise RuntimeError("邮件发送器已关闭")
            self._next_id += 1
            item = OutgoingMail(
                self._next_id, kind, subject, text, html_body, channel=channel
            )
            self._items.append(item)
            self._cv.notify_all()

    def _due_at(self, item: OutgoingMail, now: float | None = None) -> float:
        due = item.next_attempt_at
        if (
            self._channel_stagger > 0
            and item.channel
            and self._last_dispatch_channel
            and item.channel != self._last_dispatch_channel
        ):
            due = max(due, self._last_dispatch_at + self._channel_stagger)
        return due

    def _run(self) -> None:
        while True:
            with self._cv:
                while True:
                    if self._closing:
                        if not self._items:
                            return
                        now = self._clock()
                        if self._flush_deadline is not None and now >= self._flush_deadline:
                            dropped = len(self._items)
                            self._items.clear()
                            self._logger.error(
                                "退出 flush 时间已到，仍有 %d 封邮件未发送，已放弃", dropped
                            )
                            return
                        item = self._items.pop(0)
                        closing_flush = True
                        break
                    if not self._items:
                        self._cv.wait()
                        continue
                    now = self._clock()
                    due_entries = [
                        (self._due_at(item, now), index)
                        for index, item in enumerate(self._items)
                    ]
                    best_due, best_index = min(due_entries, key=lambda pair: (pair[0], pair[1]))
                    if best_due <= now:
                        item = self._items.pop(best_index)
                        closing_flush = False
                        break
                    self._cv.wait(max(0.0, best_due - now))
            if closing_flush:
                self._flush_item(item)
            else:
                self._deliver(item)
                self._last_dispatch_channel = item.channel
                self._last_dispatch_at = self._clock()

    def _deliver(self, item: OutgoingMail) -> None:
        attempts = self._initial_attempts if item.initial else 1
        for attempt in range(1, attempts + 1):
            try:
                self._send_func(item.subject, item.text, item.html)
            except Exception as exc:
                error = self._redact(exc)
                if item.initial and attempt < attempts:
                    delay = (
                        self._initial_delays[min(attempt - 1, len(self._initial_delays) - 1)]
                        if self._initial_delays
                        else 0.0
                    )
                    self._logger.warning(
                        "邮件 #%d（%s）发送失败（第 %d/%d 次）：%s；%.1f 秒后重试",
                        item.mail_id, item.kind, attempt, attempts, error, delay,
                    )
                    if delay > 0:
                        self._sleep(delay)
                    continue
                with self._cv:
                    item.initial = False
                    item.retries += 1
                    delay = self._pending_backoff[
                        min(item.retries - 1, len(self._pending_backoff) - 1)
                    ]
                    item.next_attempt_at = 0.0 if self._closing else self._clock() + delay
                    self._items.append(item)
                    pending = len(self._items)
                    self._cv.notify_all()
                if self._closing:
                    self._logger.warning(
                        "邮件 #%d（%s）发送失败：%s；退出 flush 时将再尝试一次",
                        item.mail_id, item.kind, error,
                    )
                else:
                    self._logger.warning(
                        "邮件 #%d（%s）发送失败：%s；%.0f 秒后进行第 %d 次后台重试（待发队列 %d 封）",
                        item.mail_id, item.kind, error, delay, item.retries, pending,
                    )
                return
            else:
                self._logger.info("邮件 #%d（%s）已发送", item.mail_id, item.kind)
                return

    def _flush_item(self, item: OutgoingMail) -> None:
        try:
            self._send_func(item.subject, item.text, item.html)
        except Exception as exc:
            self._logger.error(
                "退出 flush：邮件 #%d（%s）最终发送失败：%s",
                item.mail_id, item.kind, self._redact(exc),
            )
        else:
            self._logger.info("退出 flush：邮件 #%d（%s）发送成功", item.mail_id, item.kind)

    def close(self, flush_seconds: float | None = None) -> None:
        with self._cv:
            thread = self._thread
            if thread is None:
                return
            if not self._closing:
                self._closing = True
                self._flush_budget = self._flush_seconds if flush_seconds is None else max(0.0, flush_seconds)
                self._flush_deadline = self._clock() + self._flush_budget
                self._cv.notify_all()
        # 给正在进行的 SMTP 调用（最长约 15 秒）与 flush 预算留出余量
        thread.join(timeout=self._flush_budget + 25.0)
        if thread.is_alive():
            self._logger.warning("邮件发送线程未在等待时间内结束，继续退出")


class DryRunSender:
    """演练模式：不连接 SMTP，把完整邮件打印到日志。"""

    def __init__(self, logger: logging.Logger = LOG):
        self._logger = logger

    def send(self, subject: str, text: str, html_body: str) -> None:
        self._logger.info(
            "DRY-RUN：未发送真实邮件；演练会在日志中输出完整邮件内容（公开仓库的日志会公开这些内容）"
        )
        print("----- DRY-RUN EMAIL BEGIN -----", flush=True)
        print(f"Subject: {subject}", flush=True)
        print(text, flush=True)
        print("----- DRY-RUN EMAIL END -----", flush=True)


class InlineNotifier:
    """同步通知器，用于演练模式；出错只记日志，不中断监听。"""

    def __init__(
        self,
        send_func: Callable[[str, str, str], None],
        *,
        logger: logging.Logger = LOG,
        redact: Callable[[Any], str] = lambda value: str(value),
    ):
        self._send_func = send_func
        self._logger = logger
        self._redact = redact

    def submit(
        self,
        subject: str,
        text: str,
        html_body: str,
        kind: str = "提醒",
        channel: str = "",
    ) -> None:
        try:
            self._send_func(subject, text, html_body)
        except Exception as exc:
            self._logger.error("邮件（%s）处理失败：%s", kind, self._redact(exc))

    def close(self) -> None:
        return None


class SignalProcessor:
    """把频道原文转为提醒邮件；不执行任何交易动作。"""

    def __init__(
        self,
        settings: Settings,
        notifier: Any,
        *,
        logger: logging.Logger = LOG,
        clock: Callable[[], float] = time.monotonic,
        now_provider: Callable[[], datetime] = beijing_now,
    ):
        self.settings = settings
        self.notifier = notifier
        self._logger = logger
        self._now_provider = now_provider
        self.dedupe = DedupeCache(settings.dedupe_seconds, clock=clock)

    def handle_raw(self, raw: str, channel: str = "") -> str:
        classification = parse_message(raw)
        kind = classification.kind
        slot = self.settings.channel_slot(channel) if channel else None
        slot_label = f"频道{slot} " if slot else ""
        if kind == KIND_HEARTBEAT:
            return "heartbeat"
        if kind == KIND_EXIT:
            self._logger.info("%s收到收盘退出消息 exit，已忽略（监听器不执行任何交易）", slot_label)
            return "exit"
        if kind == KIND_BATCH and not self.settings.notify_batch:
            self._logger.info(
                "%s收到批量信号（%d 只），NOTIFY_BATCH 已关闭，跳过",
                slot_label,
                len(classification.items),
            )
            return "skipped"
        if kind == KIND_UNKNOWN and not self.settings.notify_unknown:
            self._logger.info(
                "%s收到未识别消息（%s），NOTIFY_UNKNOWN 已关闭，跳过",
                slot_label,
                classification.reason,
            )
            return "skipped"
        if self.dedupe.is_duplicate(classification.raw, channel):
            self._logger.info(
                "%s跳过 %.1f 秒内重复的原始消息（按频道独立去重）",
                slot_label,
                self.settings.dedupe_seconds,
            )
            return "duplicate"

        kind_label = {
            KIND_SINGLE: "单只信号",
            KIND_BATCH: "批量信号",
            KIND_UNKNOWN: "未识别消息",
        }[kind]
        try:
            subject, text, html_body = render_signal(
                self.settings, classification, self._now_provider(), channel=channel
            )
            self.notifier.submit(subject, text, html_body, kind=kind_label, channel=channel)
        except Exception as exc:
            self._logger.error(
                "%s构造或提交提醒邮件失败（%s）：%s",
                slot_label,
                kind_label,
                self.settings.redact(exc),
            )
            return "error"

        # 日志不写代码、策略、价格、原文、真实频道名，避免公开仓库日志泄漏
        if kind == KIND_SINGLE:
            self._logger.info(
                "%s收到单只开单信号，已提交提醒邮件（日志不记录具体标的）", slot_label
            )
        elif kind == KIND_BATCH:
            self._logger.info(
                "%s收到批量开单信号（共 %d 只），已提交提醒邮件（日志不记录具体标的）",
                slot_label,
                len(classification.items),
            )
        else:
            self._logger.info(
                "%s收到未识别消息（%s），已按通用提醒提交", slot_label, classification.reason
            )
        return kind


# ---------------------------------------------------------------------------
# Redis 订阅与主流程
# ---------------------------------------------------------------------------

_OUTCOME_ATTRS = {
    "heartbeat": "heartbeats",
    "single": "single",
    "batch": "batch",
    "unknown": "unknown",
    "duplicate": "duplicates",
    "skipped": "skipped",
    "error": "errors",
    "exit": "exits",
}


@dataclass
class ChannelStats:
    heartbeats: int = 0
    single: int = 0
    batch: int = 0
    unknown: int = 0
    duplicates: int = 0
    skipped: int = 0
    errors: int = 0
    exits: int = 0

    def record(self, outcome: str) -> None:
        attr = _OUTCOME_ATTRS.get(outcome)
        if attr is not None:
            setattr(self, attr, getattr(self, attr) + 1)


@dataclass
class ListenerStats:
    heartbeats: int = 0
    single: int = 0
    batch: int = 0
    unknown: int = 0
    duplicates: int = 0
    skipped: int = 0
    errors: int = 0
    exits: int = 0
    # 按频道序号（1 起）统计；不保存真实频道名，避免 repr/日志意外泄漏
    channels: dict[int, ChannelStats] = field(default_factory=dict)

    def record(self, slot: int, outcome: str) -> None:
        attr = _OUTCOME_ATTRS.get(outcome)
        if attr is None:
            return
        setattr(self, attr, getattr(self, attr) + 1)
        if slot > 0:
            channel_stats = self.channels.setdefault(slot, ChannelStats())
            channel_stats.record(outcome)

    def channel_stats(self, slot: int) -> ChannelStats:
        return self.channels.get(slot, ChannelStats())


def _format_channel_stats(stats: ListenerStats, settings: Settings) -> str:
    parts: list[str] = []
    for slot in range(1, len(settings.redis_channels) + 1):
        item = stats.channel_stats(slot)
        parts.append(
            f"频道{slot}：心跳 {item.heartbeats}，单信号 {item.single} 封，"
            f"批量 {item.batch} 封，未识别 {item.unknown} 封，重复 {item.duplicates} 条，"
            f"跳过 {item.skipped} 条，错误 {item.errors} 次"
        )
    return "；".join(parts)


def _redis_exc(name: str, message: str) -> Exception:
    if redis is not None:
        return getattr(redis, name)(message)
    return ConnectionError(message)


def create_redis_client(settings: Settings) -> Any:
    if redis is None or Retry is None or NoBackoff is None:
        raise RuntimeError("缺少依赖 redis，请先执行 pip install -r requirements.txt")
    return redis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password,
        decode_responses=True,
        protocol=2,
        socket_connect_timeout=IO_TIMEOUT,
        socket_timeout=IO_TIMEOUT,
        socket_keepalive=True,
        retry=Retry(NoBackoff(), 0, supported_errors=()),
    )


class SignalListener:
    """只读订阅 Redex 频道；连接断开时指数退避重连，到达截止时间正常退出。"""

    def __init__(
        self,
        settings: Settings,
        *,
        redis_factory: Callable[[], Any],
        processor: SignalProcessor,
        notifier: Any,
        logger: logging.Logger = LOG,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now_provider: Callable[[], datetime] = beijing_now,
        alert_tracker: RedisAlertTracker | None = None,
        io_timeout: float = IO_TIMEOUT,
        idle_seconds: float = IDLE_SECONDS,
        max_backoff: float = MAX_BACKOFF,
        stable_seconds: float = STABLE_SECONDS,
        receive_timeout: float = RECEIVE_TIMEOUT,
        status_interval: float = STATUS_INTERVAL,
        on_subscribed: Callable[[], None] | None = None,
    ):
        self.settings = settings
        self._redis_factory = redis_factory
        self._processor = processor
        self._notifier = notifier
        self._logger = logger
        self._clock = clock
        self._sleep = sleep
        self._now_provider = now_provider
        self._alert_tracker = alert_tracker or RedisAlertTracker(
            settings.redis_alert_after, clock=clock
        )
        self._io_timeout = io_timeout
        self._idle_seconds = idle_seconds
        self._max_backoff = max_backoff
        self._stable_seconds = stable_seconds
        self._receive_timeout = receive_timeout
        self._status_interval = status_interval
        self._on_subscribed = on_subscribed

    @staticmethod
    def _text(value: Any) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        if value is None:
            return ""
        return value if isinstance(value, str) else str(value)

    def _handle_message(self, message: Mapping[str, Any], stats: ListenerStats) -> None:
        channel = self._text(message.get("channel"))
        slot = self.settings.channel_slot(channel)
        if slot is None:
            self._logger.warning("收到未订阅频道的消息，已忽略（频道名不写入日志）")
            stats.record(0, "skipped")
            return
        content = self._text(message.get("data"))
        try:
            outcome = self._processor.handle_raw(content, channel)
        except Exception as exc:
            outcome = "error"
            self._logger.error(
                "处理频道%d消息异常，已跳过：%s", slot, self.settings.redact(exc)
            )
        stats.record(slot, outcome)

    def _receive(
        self,
        pubsub: Any,
        end_at: float,
        stats: ListenerStats,
        buffered: Iterable[Mapping[str, Any]] = (),
    ) -> None:
        now = self._clock()
        last_seen = now
        ping_deadline: float | None = None
        next_status = now + self._status_interval
        for message in buffered:
            kind = message.get("type")
            if kind == "unsubscribe":
                raise _redis_exc("ConnectionError", "订阅已被取消")
            if kind == "message":
                self._handle_message(message, stats)
        while True:
            now = self._clock()
            if now >= end_at:
                return
            message = pubsub.get_message(timeout=self._receive_timeout)
            now = self._clock()
            if message is None and now >= end_at:
                return
            if message is None:
                # redis-py 的 PubSub.ping() 只发送 PING，不读取回复；
                # PONG（type=pong）会由下一次 get_message() 返回。
                if ping_deadline is not None:
                    if now >= ping_deadline:
                        raise _redis_exc("TimeoutError", "订阅连接 PING 无响应")
                elif now - last_seen >= self._idle_seconds:
                    pubsub.ping()
                    ping_deadline = now + self._io_timeout
            else:
                kind = message.get("type") if isinstance(message, dict) else None
                if kind == "unsubscribe":
                    raise _redis_exc("ConnectionError", "订阅已被取消")
                if kind == "message":
                    self._handle_message(message, stats)
                last_seen = now
                ping_deadline = None
            if now >= next_status:
                remaining = max(0.0, end_at - now)
                self._logger.info(
                    "监听中：已收心跳 %d 次，单信号 %d 封，批量 %d 封，未识别 %d 封，"
                    "重复跳过 %d 条，关闭/跳过 %d 条，剩余约 %.0f 分钟",
                    stats.heartbeats, stats.single, stats.batch, stats.unknown,
                    stats.duplicates, stats.skipped, remaining / 60.0,
                )
                per_channel = _format_channel_stats(stats, self.settings)
                if per_channel:
                    self._logger.info(
                        "监听中分频道统计（不显示频道名）：%s", per_channel
                    )
                next_status = now + self._status_interval

    def run(self, duration_seconds: float) -> ListenerStats:
        stats = ListenerStats()
        if duration_seconds <= 0:
            return stats
        channels = self.settings.redis_channels
        if not channels:
            raise ConfigError("未配置监听频道")
        end_at = self._clock() + duration_seconds
        failures = 0
        subscribed_notified = False
        while self._clock() < end_at:
            started_at: float | None = None
            try:
                with self._redis_factory() as client:
                    with client.pubsub() as pubsub:
                        pubsub.subscribe(*channels)
                        acked: set[str] = set()
                        buffered: list[Mapping[str, Any]] = []
                        handshake_deadline = self._clock() + self._io_timeout
                        while len(acked) < len(channels):
                            if self._clock() >= end_at:
                                return stats
                            remaining = handshake_deadline - self._clock()
                            if remaining <= 0:
                                break
                            ack = pubsub.get_message(timeout=remaining)
                            if self._clock() >= end_at:
                                return stats
                            if not isinstance(ack, dict):
                                continue
                            ack_kind = ack.get("type")
                            ack_channel = self._text(ack.get("channel"))
                            if ack_kind == "subscribe" and ack_channel in channels:
                                acked.add(ack_channel)
                            elif ack_kind == "unsubscribe":
                                raise _redis_exc("ConnectionError", "订阅已被取消")
                            elif ack_kind == "message":
                                buffered.append(ack)
                        if len(acked) < len(channels):
                            raise _redis_exc("TimeoutError", "未收到频道订阅确认")
                        if self._on_subscribed is not None and not subscribed_notified:
                            subscribed_notified = True
                            try:
                                self._on_subscribed()
                            except Exception as callback_exc:
                                self._logger.warning(
                                    "订阅成功回调执行失败（不影响监听）：%s",
                                    self.settings.redact(callback_exc),
                                )
                        started_at = self._clock()
                        if failures:
                            self._logger.info(
                                "Redex 频道订阅已恢复（共 %d 个频道；此前连续失败 %d 次；"
                                "稳定运行 %.0f 秒后失败计数清零）",
                                len(channels), failures, self._stable_seconds,
                            )
                        else:
                            self._logger.info(
                                "已连接 Redex 并订阅频道（%s:%d，共 %d 个，频道名不写入日志）",
                                self.settings.redis_host, self.settings.redis_port, len(channels),
                            )
                        self._receive(pubsub, end_at, stats, buffered)
                        if started_at is not None and self._clock() - started_at >= self._stable_seconds:
                            # 本次连接稳定到截止时间，视为恢复
                            failures = 0
                            self._alert_tracker.record_success()
                        return stats
            except _REDIS_ERRORS as exc:
                if self._clock() >= end_at:
                    return stats
                if started_at is not None and self._clock() - started_at >= self._stable_seconds:
                    # 上一次连接稳定运行超过阈值：此前的失败不再算作“连续失败”
                    failures = 0
                    self._alert_tracker.record_success()
                failures += 1
                error_text = self.settings.redact(exc)
                delay = min(2.0 ** min(failures - 1, 5), self._max_backoff)
                delay = min(delay, max(0.0, end_at - self._clock()))
                should_alert = self._alert_tracker.record_failure()
                self._logger.warning(
                    "Redex 连接异常（连续第 %d 次）：%s；%.1f 秒后重连",
                    failures, error_text, delay,
                )
                if should_alert:
                    try:
                        subject, text, html_body = render_redis_alert(
                            self.settings,
                            self._alert_tracker.failures,
                            error_text,
                            self._now_provider(),
                        )
                        self._notifier.submit(
                            subject, text, html_body, kind="Redis 告警"
                        )
                    except Exception as alert_exc:
                        self._logger.error(
                            "提交 Redis 告警邮件失败：%s", self.settings.redact(alert_exc)
                        )
                if delay > 0:
                    self._sleep(delay)
        return stats


def send_direct_with_retries(
    sender: SmtpSender,
    settings: Settings,
    subject: str,
    text: str,
    html_body: str,
    logger: logging.Logger = LOG,
    *,
    kind: str = "邮件",
) -> None:
    attempts = INITIAL_ATTEMPTS
    for attempt in range(1, attempts + 1):
        try:
            sender.send(subject, text, html_body)
            return
        except Exception as exc:
            if attempt >= attempts:
                raise
            delay = INITIAL_DELAYS[min(attempt - 1, len(INITIAL_DELAYS) - 1)]
            logger.warning(
                "%s发送失败（第 %d/%d 次）：%s；%.1f 秒后重试",
                kind, attempt, attempts, settings.redact(exc), delay,
            )
            time.sleep(delay)


def ping_heartbeat(
    url: str,
    window: str,
    *,
    logger: logging.Logger = LOG,
    redact: Callable[[Any], str] = lambda value: str(value),
    timeout: float = HEARTBEAT_TIMEOUT,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> bool:
    """自动窗口首次成功订阅后 GET 外部心跳 URL；日志与返回值不暴露 URL。"""
    if not url:
        return False
    label = WINDOW_LABELS.get(window, window)
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "signal-notifier-heartbeat"},
    )
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if not 200 <= int(status) < 300:
                logger.warning(
                    "%s窗口运行心跳返回非成功状态（HTTP %s；URL 不写入日志）",
                    label,
                    status,
                )
                return False
    except Exception as exc:
        logger.warning(
            "%s窗口运行心跳发送失败（不影响监听；URL 不写入日志）：%s",
            label,
            redact(exc),
        )
        return False
    logger.info(
        "%s窗口运行心跳已上报（已在自动窗口成功订阅 Redex；URL 不写入日志）",
        label,
    )
    return True


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Redex 原始开单信号邮件监听器（只做提醒，不连接同花顺、不委托下单）"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--window",
        choices=tuple(WINDOW_DEADLINES),
        help="按 A 股窗口运行：morning 截止北京时间 11:35；afternoon 截止 15:05；已过截止时间则直接退出",
    )
    mode.add_argument(
        "--minutes",
        type=int,
        metavar="N",
        help=f"手动运行 N 分钟后退出（1–{MAX_MINUTES}）",
    )
    mode.add_argument(
        "--test-mail",
        action="store_true",
        help="只发送一封测试邮件后退出，不连接 Redex",
    )
    mode.add_argument(
        "--failure-alert",
        choices=("morning", "afternoon", "unknown"),
        metavar="{morning,afternoon,unknown}",
        help="只发送一封自动运行失败告警邮件后退出（供自动运行 failure 步骤使用，不连接 Redex）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：不发送真实邮件，把完整邮件内容打印到日志（监听模式仍需 Redis 配置）",
    )
    parser.add_argument(
        "--announce",
        action="store_true",
        help="开始监听时额外发送一封“监听已启动”邮件（也可用 NOTIFY_STARTUP=1）",
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not (args.window or args.minutes is not None or args.test_mail or args.failure_alert):
        parser.error("必须指定 --window、--minutes、--test-mail 或 --failure-alert 之一")
    if args.minutes is not None and not 1 <= args.minutes <= MAX_MINUTES:
        parser.error(f"--minutes 必须在 1–{MAX_MINUTES} 之间")
    if args.announce and not (args.window or args.minutes is not None):
        parser.error("--announce 只能与 --window 或 --minutes 一起使用")
    return args


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    args = parse_args(argv)

    # 自动窗口（--window morning/afternoon）只在 A 股交易日启动监听；
    # 手动 --minutes / --test-mail / --failure-alert 不受交易日限制。
    if args.window is not None:
        label = WINDOW_LABELS[args.window]
        try:
            trading_day = trading_calendar.resolve_trading_day(beijing_now())
        except Exception as exc:
            LOG.warning("交易日校验异常，按原逻辑继续：%s", exc)
        else:
            if not trading_day.is_trading_day:
                LOG.info(
                    "%s窗口：%s 非 A 股交易日（%s，来源=%s），本次不启动监听",
                    label,
                    trading_day.date_str,
                    trading_day.detail,
                    trading_day.source,
                )
                return 0
            if not trading_day.confirmed:
                LOG.warning("交易日校验未确认（%s）；按工作日继续", trading_day.detail)

    if args.failure_alert:
        try:
            settings = load_settings(require_redis=False, require_smtp=not args.dry_run)
        except ConfigError as exc:
            LOG.error("配置错误：%s", exc)
            return 2
        try:
            subject, text, html_body = render_run_failure_alert(
                settings,
                args.failure_alert,
                run_url=os.environ.get("RUN_URL", "").strip(),
            )
            if args.dry_run:
                DryRunSender(LOG).send(subject, text, html_body)
                LOG.info("自动运行失败告警演练完成（未真实发送，也不需要 SMTP 配置）")
            else:
                send_direct_with_retries(
                    SmtpSender(settings), settings, subject, text, html_body, LOG,
                    kind="失败告警",
                )
                LOG.info("自动运行失败告警邮件已发送")
            return 0
        except Exception as exc:
            LOG.error("自动运行失败告警邮件发送失败：%s", settings.redact(exc))
            return 1

    if args.test_mail:
        try:
            settings = load_settings(require_redis=False, require_smtp=not args.dry_run)
        except ConfigError as exc:
            LOG.error("配置错误：%s", exc)
            return 2
        try:
            subject, text, html_body = render_test_mail(settings)
            if args.dry_run:
                DryRunSender(LOG).send(subject, text, html_body)
                LOG.info("测试邮件演练完成（未真实发送，也不需要 SMTP 配置）")
            else:
                send_direct_with_retries(
                    SmtpSender(settings), settings, subject, text, html_body, LOG, kind="测试邮件"
                )
                LOG.info("测试邮件已发送，请检查收件箱和垃圾邮件目录")
            return 0
        except Exception as exc:
            LOG.error("测试邮件发送失败：%s", settings.redact(exc))
            return 1

    try:
        settings = load_settings(require_redis=True, require_smtp=not args.dry_run)
    except ConfigError as exc:
        LOG.error("配置错误：%s", exc)
        return 2
    if redis is None:
        LOG.error("缺少依赖 redis，无法监听 Redex；请先执行 pip install -r requirements.txt")
        return 2

    now = beijing_now()
    if args.window is not None:
        deadline = window_deadline(now, args.window)
        duration = (deadline - now).total_seconds()
        label = WINDOW_LABELS[args.window]
        mode_desc = f"{label}窗口（北京时间 {deadline:%m-%d %H:%M} 截止）"
        if duration <= 0:
            LOG.info(
                "%s窗口截止时间（北京时间 %s）已过，本次不启动监听",
                label, deadline.strftime("%Y-%m-%d %H:%M:%S"),
            )
            return 0
    else:
        duration = float(args.minutes) * 60.0
        deadline = now + timedelta(seconds=duration)
        mode_desc = f"手动监听 {args.minutes} 分钟"

    end_text = format_beijing(deadline)
    LOG.info(
        "启动监听：%s；预计截止北京时间 %s（约 %.1f 分钟）%s",
        mode_desc, end_text, duration / 60.0, "；演练模式，不发送真实邮件" if args.dry_run else "",
    )
    LOG.info(
        "已配置监听频道数：%d（频道名不写入日志）", len(settings.redis_channels)
    )
    if len(settings.redis_channels) < 2:
        LOG.info("当前仅配置 1 个 Redis 频道；如需第二个频道，请配置 REDIS_CHANNEL_2")
    heartbeat_url = settings.heartbeat_url_for_window(args.window)
    on_subscribed: Callable[[], None] | None = None
    if args.window is not None:
        if not heartbeat_url:
            LOG.info("%s窗口运行心跳：未配置（不发送外部心跳）", WINDOW_LABELS[args.window])
        elif args.dry_run:
            LOG.info("%s窗口运行心跳：已配置（演练模式不上报，URL 不写入日志）", WINDOW_LABELS[args.window])
        else:
            LOG.info("%s窗口运行心跳：已配置（订阅成功后上报，URL 不写入日志）", WINDOW_LABELS[args.window])

            def on_subscribed() -> None:
                ping_heartbeat(
                    heartbeat_url,
                    args.window,
                    logger=LOG,
                    redact=settings.redact,
                )

    if args.dry_run:
        LOG.info("演练模式：不连接 SMTP；完整邮件内容会打印到日志（公开仓库的 Actions 日志将公开这些内容）")
        notifier: Any = InlineNotifier(DryRunSender(LOG).send, logger=LOG, redact=settings.redact)
    else:
        LOG.info(
            "发信配置：SMTP %s:%d（security=%s），收件人 %d 个，抄送 %d 个（地址与凭据不写入日志）",
            settings.smtp_host, settings.smtp_port, settings.smtp_security,
            len(settings.mail_to), len(settings.mail_cc),
        )
        dispatcher = MailDispatcher(
            SmtpSender(settings).send,
            logger=LOG,
            redact=settings.redact,
            channel_stagger_seconds=settings.channel_stagger_seconds,
        )
        dispatcher.start()
        notifier = dispatcher

    processor = SignalProcessor(settings, notifier, logger=LOG)
    listener = SignalListener(
        settings,
        redis_factory=lambda: create_redis_client(settings),
        processor=processor,
        notifier=notifier,
        logger=LOG,
        alert_tracker=RedisAlertTracker(settings.redis_alert_after),
        on_subscribed=on_subscribed,
    )

    if args.announce or settings.notify_startup:
        try:
            subject, text, html_body = render_startup(settings, mode_desc, deadline, now)
            notifier.submit(subject, text, html_body, kind="启动通知")
        except Exception as exc:
            LOG.error("提交启动通知失败：%s", settings.redact(exc))

    stats = ListenerStats()
    exit_code = 0
    try:
        stats = listener.run(duration)
    except KeyboardInterrupt:
        LOG.info("收到中断信号，停止监听")
        exit_code = 130
    except Exception as exc:
        LOG.error("监听异常退出：%s", settings.redact(exc))
        exit_code = 1
    finally:
        try:
            notifier.close()
        except Exception as exc:
            LOG.error("关闭邮件发送器异常：%s", settings.redact(exc))
    LOG.info(
        "监听结束：心跳 %d 次，单信号邮件 %d 封，批量 %d 封，未识别 %d 封，"
        "重复跳过 %d 条，关闭/跳过 %d 条，处理错误 %d 次",
        stats.heartbeats, stats.single, stats.batch, stats.unknown,
        stats.duplicates, stats.skipped, stats.errors,
    )
    per_channel_end = _format_channel_stats(stats, settings)
    if per_channel_end:
        LOG.info("监听结束分频道统计（不显示频道名）：%s", per_channel_end)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
