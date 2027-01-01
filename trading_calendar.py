#!/usr/bin/env python3
"""A 股交易日判定（仅使用标准库）。

判定顺序：
1. 周末休市；
2. 内置 2026–2027 年官方休市日历（来源：深交所官方交易日历接口 monthList，逐日核对）；
3. 其他年份实时查询深交所官方交易日历接口；
4. 深交所接口不可用时，用腾讯 sh000300 最新行情日期兜底：
   - 行情日期等于当天 → 交易日；
   - 行情日期早于当天且当前已过 09:45 → 非交易日；
   - 09:45 前无法仅凭行情判断 → 按工作日放行（未确认）；
5. 所有来源不可用 → 按工作日放行（fail-open，避免漏掉真实交易日）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

BEIJING_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
SZSE_CALENDAR_MONTH_URL = (
    "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month="
)
TENCENT_INDEX_QUOTE_URL = "https://qt.gtimg.cn/q=sh000300"
FETCH_TIMEOUT_SECONDS = 8.0
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}
_TENCENT_INDEX_RE = re.compile(r'v_sh000300="([^"]*)"')

# 2026 年 A 股工作日休市日（来源：深交所官方交易日历接口 monthList，逐个核对）。
WEEKDAY_HOLIDAYS_2026 = frozenset(
    {
        "2026-01-01",
        "2026-01-02",
        "2026-02-16",
        "2026-02-17",
        "2026-02-18",
        "2026-02-19",
        "2026-02-20",
        "2026-02-23",
        "2026-04-06",
        "2026-05-01",
        "2026-05-04",
        "2026-05-05",
        "2026-06-19",
        "2026-09-25",
        "2026-10-01",
        "2026-10-02",
        "2026-10-05",
        "2026-10-06",
        "2026-10-07",
    }
)

# 2027 年 A 股工作日休市日（来源：深交所官方交易日历接口 monthList，逐个核对）。
WEEKDAY_HOLIDAYS_2027 = frozenset(
    {
        "2027-01-01",  # 元旦
        "2027-02-05",  # 春节
        "2027-02-08",
        "2027-02-09",
        "2027-02-10",
        "2027-02-11",
        "2027-02-12",
        "2027-04-05",  # 清明节
        "2027-05-03",  # 劳动节
        "2027-05-04",
        "2027-05-05",
        "2027-06-09",  # 端午节
        "2027-09-15",  # 中秋节
        "2027-10-01",  # 国庆节
        "2027-10-04",
        "2027-10-05",
        "2027-10-06",
        "2027-10-07",
    }
)

_BUILTIN_HOLIDAYS: dict[int, frozenset[str]] = {
    2026: WEEKDAY_HOLIDAYS_2026,
    2027: WEEKDAY_HOLIDAYS_2027,
}

LOG = logging.getLogger("signal_notifier.trading_calendar")


@dataclass(frozen=True)
class TradingDayStatus:
    date_str: str
    clock_text: str
    is_trading_day: bool
    confirmed: bool
    source: str
    detail: str


def _beijing_now() -> datetime:
    return datetime.now(BEIJING_TZ)


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return _beijing_now()
    if now.tzinfo is None:
        return now.replace(tzinfo=BEIJING_TZ)
    return now.astimezone(BEIJING_TZ)


def builtin_calendar_status(
    date_str: str,
) -> tuple[bool, bool | None, str]:
    """返回 (是否命中内置年份, 是否交易日, 说明)。"""
    year_text = date_str[:4]
    if not year_text.isdigit():
        return False, None, ""
    holidays = _BUILTIN_HOLIDAYS.get(int(year_text))
    if holidays is None:
        return False, None, ""
    if date_str in holidays:
        return True, False, f"内置 {year_text} 年 A 股休市日历（深交所官方日历）"
    return True, True, f"内置 {year_text} 年 A 股交易日历（工作日且非休市日，深交所官方日历）"


def _http_get(
    url: str,
    headers: dict[str, str],
    timeout: float,
    opener: Callable[..., Any],
) -> bytes:
    request = urllib.request.Request(url, headers=headers)
    with opener(request, timeout=timeout) as response:
        return response.read()


def fetch_szse_calendar_day(
    date_str: str,
    *,
    timeout: float = FETCH_TIMEOUT_SECONDS,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[bool, bool | None, str]:
    """查询深交所官方交易日历，返回 (是否成功, 是否交易日, 说明)。"""
    month = date_str[:7]
    if len(month) != 7 or month[4] != "-":
        return False, None, f"无效日期 {date_str}"
    try:
        raw = _http_get(
            f"{SZSE_CALENDAR_MONTH_URL}{month}",
            {
                **DEFAULT_HEADERS,
                "Referer": "https://www.szse.cn/aboutus/calendar/",
                "Accept": "application/json, text/plain, */*",
            },
            timeout,
            opener,
        )
        payload = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return False, None, f"深交所日历 HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return False, None, f"深交所日历请求失败: {exc.reason}"
    except (TimeoutError, OSError, ValueError, UnicodeDecodeError) as exc:
        return False, None, f"深交所日历请求失败: {exc}"
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return False, None, "深交所日历返回格式异常"
    row = next(
        (
            item
            for item in rows
            if isinstance(item, dict) and str(item.get("jyrq") or "").strip() == date_str
        ),
        None,
    )
    if row is None:
        return False, None, f"深交所日历缺少 {date_str} 数据"
    flag = str(row.get("jybz") or "").strip()
    if flag not in {"0", "1"}:
        return False, None, f"深交所日历交易标志异常 ({flag or '空'})"
    return True, flag == "1", f"深交所官方交易日历 jybz={flag}"


def fetch_tencent_latest_trading_date(
    *,
    timeout: float = FETCH_TIMEOUT_SECONDS,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[bool, str, str]:
    """查询腾讯 sh000300 行情最新日期，返回 (是否成功, YYYY-MM-DD, 说明)。"""
    try:
        raw = _http_get(
            TENCENT_INDEX_QUOTE_URL,
            {**DEFAULT_HEADERS, "Referer": "https://gu.qq.com/"},
            timeout,
            opener,
        )
    except urllib.error.HTTPError as exc:
        return False, "", f"腾讯行情 HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return False, "", f"腾讯行情请求失败: {exc.reason}"
    except (TimeoutError, OSError) as exc:
        return False, "", f"腾讯行情请求失败: {exc}"
    text = raw.decode("latin-1", errors="replace")
    match = _TENCENT_INDEX_RE.search(text)
    if match is None:
        return False, "", "腾讯行情响应缺少 sh000300"
    parts = match.group(1).split("~")
    if len(parts) <= 30:
        return False, "", "腾讯行情字段不完整"
    raw_time = parts[30].strip()
    digits = re.sub(r"\D", "", raw_time)
    if len(digits) < 8:
        return False, "", "腾讯行情缺少有效时间戳"
    date_str = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return True, date_str, f"腾讯 sh000300 最新行情时间 {raw_time}"


def resolve_trading_day(
    now: datetime | None = None,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = FETCH_TIMEOUT_SECONDS,
) -> TradingDayStatus:
    """判定 now 所在北京时间日期是否为 A 股交易日。"""
    local = _normalize_now(now)
    date_str = local.strftime("%Y-%m-%d")
    clock_text = local.strftime("%H:%M:%S")

    if local.weekday() >= 5:
        return TradingDayStatus(
            date_str, clock_text, False, True, "weekend", "周末休市"
        )

    known, builtin_trading, builtin_detail = builtin_calendar_status(date_str)
    if known and builtin_trading is not None:
        return TradingDayStatus(
            date_str,
            clock_text,
            builtin_trading,
            True,
            "builtin-calendar",
            builtin_detail,
        )

    szse_ok, szse_trading, szse_detail = fetch_szse_calendar_day(
        date_str, timeout=timeout, opener=opener
    )
    if szse_ok and szse_trading is not None:
        return TradingDayStatus(
            date_str, clock_text, szse_trading, True, "szse-calendar", szse_detail
        )

    tencent_ok, market_date, tencent_detail = fetch_tencent_latest_trading_date(
        timeout=timeout, opener=opener
    )
    if tencent_ok and market_date:
        if market_date == date_str:
            return TradingDayStatus(
                date_str,
                clock_text,
                True,
                True,
                "tencent-quote",
                f"{tencent_detail}，已出现今日行情",
            )
        if market_date < date_str:
            minutes_of_day = local.hour * 60 + local.minute
            if minutes_of_day >= 9 * 60 + 45:
                return TradingDayStatus(
                    date_str,
                    clock_text,
                    False,
                    True,
                    "tencent-quote",
                    f"{tencent_detail}，09:45 后仍无今日行情（{szse_detail}）",
                )
            return TradingDayStatus(
                date_str,
                clock_text,
                True,
                False,
                "weekday-fallback",
                (
                    f"深交所日历不可用（{szse_detail}）；{tencent_detail}，"
                    "09:45 前无法据此判定休市，暂按工作日放行"
                ),
            )

    return TradingDayStatus(
        date_str,
        clock_text,
        True,
        False,
        "weekday-fallback",
        f"深交所日历不可用（{szse_detail}）；腾讯行情亦不可用（{tencent_detail}），暂按工作日放行",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A 股交易日判定（供自动任务前置校验使用）")
    parser.add_argument(
        "--github-output",
        action="store_true",
        help="把 is_trading_day=true/false 追加写入 $GITHUB_OUTPUT（未设置时忽略）",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        status = resolve_trading_day()
    except Exception as exc:  # fail-open: 校验自身异常不应阻断真实交易日
        now = _beijing_now()
        status = TradingDayStatus(
            now.strftime("%Y-%m-%d"),
            now.strftime("%H:%M:%S"),
            True,
            False,
            "error-fallback",
            f"交易日校验异常: {exc}",
        )

    if not status.is_trading_day:
        LOG.info(
            "%s 非 A 股交易日（%s，来源=%s）；跳过自动任务",
            status.date_str,
            status.detail,
            status.source,
        )
    elif status.confirmed:
        LOG.info(
            "%s 为 A 股交易日（来源=%s，%s）",
            status.date_str,
            status.source,
            status.detail,
        )
    else:
        LOG.warning(
            "交易日校验未确认（%s）；按工作日继续",
            status.detail,
        )

    if args.github_output:
        output_path = os.environ.get("GITHUB_OUTPUT", "").strip()
        if output_path:
            with open(output_path, "a", encoding="utf-8") as fh:
                fh.write(
                    f"is_trading_day={'true' if status.is_trading_day else 'false'}\n"
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
