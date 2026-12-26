#!/usr/bin/env python3
"""GitHub Actions schedule 后备运行前的 cron-job.org 主触发审计（仅使用标准库）。

在 GitHub schedule 运行启动监听前，查询 GitHub Actions API，检查北京时间当天是否
存在同一窗口的 workflow_dispatch 运行（由 cron-job.org 任务发起）。若没有成功、
排队或进行中的运行，则通过现有 SMTP 配置发送运维告警邮件。

查询或发信失败只写脱敏日志并跳过告警，绝不阻断后续的备用监听。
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
from datetime import datetime
from typing import Any, Callable

import notify_listener as n

LOG = logging.getLogger("signal_notifier.guard")

DEFAULT_WORKFLOW = "signal-notifier.yml"
GITHUB_API_DEFAULT = "https://api.github.com"
ACTIVE_STATUSES = {"queued", "in_progress", "waiting", "requested", "pending"}
_WINDOW_TAG_RE = re.compile(r"\[(morning|afternoon)\]\s*$")
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class GuardResult:
    healthy: bool
    reason: str = ""
    matching_count: int = 0
    observed_status: str = ""


def parse_github_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=n.UTC)
    return parsed.astimezone(n.BEIJING_TZ)


def run_window(run: dict[str, Any]) -> str:
    """从 run-name（display_title）提取自动窗口；非 workflow_dispatch 返回空串。"""
    if run.get("event") != "workflow_dispatch":
        return ""
    for field in ("display_title", "name"):
        match = _WINDOW_TAG_RE.search(str(run.get(field) or ""))
        if match:
            return match.group(1)
    return ""


def is_healthy_run(run: dict[str, Any]) -> bool:
    status = str(run.get("status") or "").lower()
    if status in ACTIVE_STATUSES:
        return True
    return status == "completed" and str(run.get("conclusion") or "").lower() == "success"


def describe_run(run: dict[str, Any]) -> str:
    status = str(run.get("status") or "unknown").lower()
    conclusion = str(run.get("conclusion") or "").lower()
    return f"{status}/{conclusion}" if conclusion else status


def _run_timestamp(run: dict[str, Any]) -> float | None:
    created = parse_github_datetime(run.get("created_at")) or parse_github_datetime(
        run.get("run_started_at")
    )
    return created.timestamp() if created is not None else None


def evaluate_runs(runs: list[dict[str, Any]], window: str, now: datetime) -> GuardResult:
    """按北京时间当天与窗口筛选 workflow_dispatch 运行，并判断是否存在健康运行。"""
    today = now.astimezone(n.BEIJING_TZ).date()
    matching: list[tuple[int, dict[str, Any]]] = []
    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            continue
        if run_window(run) != window:
            continue
        created = parse_github_datetime(run.get("created_at")) or parse_github_datetime(
            run.get("run_started_at")
        )
        if created is None or created.date() != today:
            continue
        matching.append((index, run))

    if not matching:
        return GuardResult(False, n.TRIGGER_GUARD_MISSING, 0, "")
    if any(is_healthy_run(run) for _, run in matching):
        return GuardResult(True, "", len(matching), "")

    def sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[float, int]:
        index, run = pair
        timestamp = _run_timestamp(run)
        return (timestamp if timestamp is not None else float("-inf"), -index)

    _, latest = max(matching, key=sort_key)
    observed = f"{describe_run(latest)}（当日同窗口相关运行共 {len(matching)} 条）"
    return GuardResult(False, n.TRIGGER_GUARD_UNHEALTHY, len(matching), observed)


def fetch_workflow_dispatch_runs(
    repo: str,
    token: str,
    *,
    api_url: str = GITHUB_API_DEFAULT,
    workflow: str = DEFAULT_WORKFLOW,
    timeout: float = 20.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> list[dict[str, Any]]:
    """查询该 workflow 最近的 workflow_dispatch 运行；错误消息不包含 token。"""
    if not _REPO_RE.fullmatch(repo or ""):
        raise ValueError("GITHUB_REPOSITORY 格式无效")
    base = (api_url or GITHUB_API_DEFAULT).rstrip("/")
    url = (
        f"{base}/repos/{repo}/actions/workflows/{workflow}/runs"
        "?event=workflow_dispatch&per_page=100"
    )
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "signal-notifier-trigger-guard",
        },
    )
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read()
        payload = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GitHub Actions API 查询失败：HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub Actions API 查询失败：{exc.reason}") from None
    except (ValueError, UnicodeDecodeError):
        raise RuntimeError("GitHub Actions API 返回格式异常") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise RuntimeError("GitHub Actions API 返回格式异常")
    return [run for run in payload["workflow_runs"] if isinstance(run, dict)]


def _safe_error(exc: BaseException, token: str, settings: n.Settings) -> str:
    text = settings.redact(exc)
    if token:
        text = text.replace(token, "***")
    return text


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="GitHub schedule 后备运行前的 cron-job.org 主触发审计"
    )
    parser.add_argument(
        "--window",
        choices=("morning", "afternoon"),
        required=True,
        help="要审计的自动窗口",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：仍查询 GitHub API，但需要告警时不发真实邮件而打印完整邮件内容",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    n.configure_logging()
    args = build_arg_parser().parse_args(argv)
    now = n.beijing_now()
    try:
        settings = n.load_settings(require_redis=False, require_smtp=not args.dry_run)
    except n.ConfigError as exc:
        LOG.error("配置错误：%s", exc)
        return 2

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    api_url = os.environ.get("GITHUB_API_URL", "").strip() or GITHUB_API_DEFAULT
    if not repo or not token:
        LOG.error("触发检查缺少 GITHUB_REPOSITORY 或 GITHUB_TOKEN，跳过告警（不阻断备用监听）")
        return 1
    try:
        runs = fetch_workflow_dispatch_runs(repo, token, api_url=api_url)
    except Exception as exc:
        LOG.warning(
            "触发检查无法查询 GitHub Actions API，跳过告警（不阻断备用监听）：%s",
            _safe_error(exc, token, settings),
        )
        return 1

    label = n.WINDOW_LABELS[args.window]
    result = evaluate_runs(runs, args.window, now)
    if result.healthy:
        LOG.info(
            "%s窗口触发检查通过：检测到当日 cron-job.org 发起的健康运行（共 %d 条相关运行，不记录详情）",
            label,
            result.matching_count,
        )
        return 0

    subject, text, html_body = n.render_trigger_guard_alert(
        settings,
        args.window,
        reason=result.reason,
        observed_status=result.observed_status,
        now=now,
        deadline=n.window_deadline(now, args.window),
    )
    LOG.warning(
        "%s窗口触发检查未发现健康的主触发运行（%s；当日同窗口相关运行 %d 条）",
        label,
        result.reason,
        result.matching_count,
    )
    if args.dry_run:
        n.DryRunSender(LOG).send(subject, text, html_body)
        LOG.info("触发检查演练完成（未发送真实邮件，也不需要 SMTP 配置）")
        return 0
    try:
        n.send_direct_with_retries(
            n.SmtpSender(settings),
            settings,
            subject,
            text,
            html_body,
            LOG,
            kind="触发告警",
        )
    except Exception as exc:
        LOG.error(
            "触发告警邮件发送失败（不阻断备用监听）：%s",
            _safe_error(exc, token, settings),
        )
        return 1
    LOG.info("触发告警邮件已发送（收件人地址与凭据不写入日志）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
