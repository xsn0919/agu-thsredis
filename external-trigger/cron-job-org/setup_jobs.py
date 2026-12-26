#!/usr/bin/env python3
"""在 cron-job.org 创建或更新 4 个 Redex 外部触发任务（仅使用标准库）。

用法（PowerShell 示例）：
    $env:CJO_API_KEY = '<cron-job.org API key>'
    $env:GH_PAT = '<fine-grained GitHub PAT>'
    python setup_jobs.py

脚本是幂等的：按任务标题查找，存在则 PATCH 更新，不存在则 PUT 创建；
每次写入后用 GET /jobs/<id> 回读校验 enabled、通知字段、URL、请求方法、
时间表、请求体与请求头（含 Authorization，但不打印其值）。
不会打印 API key、GitHub PAT 或请求头内容。

注意：cron-job.org REST API 只能设置任务级通知开关与 mode，无法创建、列出或确认
邮箱通知渠道；请在 cron-job.org 控制台 Settings → Notification channels 中启用并
确认邮箱渠道（详见同目录 README.md）。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

API = "https://api.cron-job.org"
GH_DISPATCH_URL = (
    "https://api.github.com/repos/xsn0919/agu-thsredis/actions/workflows/"
    "signal-notifier.yml/dispatches"
)
FOLDER_TITLE = "Redex 开单信号提醒"
TIMEZONE = "Asia/Shanghai"
WEEKDAYS = [1, 2, 3, 4, 5]  # cron-job.org: 0=Sunday

# cron-job.org JobNotificationSettings:
#   onFailure/onFailureCount/onSuccess(恢复)/onDisable 全部开启；
#   mode: 0=None, 1=All notification channels, 2=Selected channels。
# REST API 无法管理通知渠道本身，收件邮箱需在控制台 Settings → Notification channels 启用并确认。
NOTIFICATION_SETTINGS: dict[str, Any] = {
    "onFailure": True,
    "onFailureCount": 1,
    "onSuccess": True,
    "onDisable": True,
    "onSslCertExpiry": False,
    "mode": 1,
}

# (任务标题, 北京时间小时, 分钟, window 输入)
JOBS = [
    ("Redex 上午主触发 08:00", 8, 0, "morning"),
    ("Redex 上午备用 08:15", 8, 15, "morning"),
    ("Redex 下午主触发 11:50", 11, 50, "afternoon"),
    ("Redex 下午备用 12:00", 12, 0, "afternoon"),
]


def api(api_key: str, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        API + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"cron-job.org API {method} {path} -> HTTP {exc.code}: {body[:300]}") from None


def github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }


def notification_payload() -> dict[str, Any]:
    return dict(NOTIFICATION_SETTINGS)


def _value_matches(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool):
        return actual is expected
    if isinstance(expected, int):
        return isinstance(actual, int) and not isinstance(actual, bool) and actual == expected
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(_value_matches(a, e) for a, e in zip(actual, expected))
        )
    if isinstance(expected, str):
        return isinstance(actual, str) and actual == expected
    return actual == expected


_MISSING = object()


def _header_value(headers: dict[Any, Any], name: str) -> Any:
    """按 HTTP 头名大小写不敏感取值；缺失或重复同名头都返回 _MISSING。"""
    found: Any = _MISSING
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == name.lower():
            if found is not _MISSING:
                return _MISSING
            found = value
    return found


def verify_job_details(
    details: Any,
    title: str,
    hour: int,
    minute: int,
    window: str,
    folder_id: int,
    token: str,
) -> list[str]:
    """回读校验任务启用、通知、请求与时间表是否符合预期；返回问题列表（不包含凭据）。"""
    if not isinstance(details, dict) or not details:
        return ["jobDetails missing or invalid"]
    expected = job_payload(title, hour, minute, window, folder_id, token)["job"]
    problems: list[str] = []
    if details.get("enabled") is not True:
        problems.append("enabled is not true")
    if details.get("title") != title:
        problems.append("title mismatch")
    if not _value_matches(details.get("folderId"), folder_id):
        problems.append("folderId mismatch")
    if details.get("url") != expected["url"]:
        problems.append("url mismatch")
    for key in ("requestMethod", "requestTimeout", "saveResponses", "redirectSuccess"):
        if not _value_matches(details.get(key), expected[key]):
            problems.append(f"{key}={details.get(key)!r} (expected {expected[key]!r})")

    auth = details.get("auth")
    if not isinstance(auth, dict) or auth.get("enable") is not False:
        problems.append("auth.enable is not false")

    notification = details.get("notification")
    if not isinstance(notification, dict):
        problems.append("notification missing")
    else:
        for key, expected_value in NOTIFICATION_SETTINGS.items():
            if key not in notification:
                problems.append(f"notification.{key} is missing (expected {expected_value!r})")
                continue
            actual = notification[key]
            if not _value_matches(actual, expected_value):
                problems.append(f"notification.{key}={actual!r} (expected {expected_value!r})")

    schedule = details.get("schedule")
    if not isinstance(schedule, dict):
        problems.append("schedule missing")
    else:
        for key, expected_value in expected["schedule"].items():
            if key not in schedule:
                problems.append(f"schedule.{key} is missing (expected {expected_value!r})")
                continue
            actual = schedule[key]
            if not _value_matches(actual, expected_value):
                problems.append(f"schedule.{key}={actual!r} (expected {expected_value!r})")

    extended = details.get("extendedData")
    if not isinstance(extended, dict):
        problems.append("extendedData missing")
        return problems
    headers = extended.get("headers")
    if not isinstance(headers, dict):
        problems.append("extendedData.headers missing")
    else:
        for header_name, expected_value in expected["extendedData"]["headers"].items():
            actual = _header_value(headers, header_name)
            if actual is _MISSING:
                problems.append(f"extendedData.headers.{header_name} missing or duplicated")
            elif not isinstance(actual, str) or actual != expected_value:
                # 不输出实际请求头值，避免把 Authorization 中的 PAT 写进日志。
                problems.append(f"extendedData.headers.{header_name} mismatch")
    expected_body = json.loads(expected["extendedData"]["body"])
    raw_body = extended.get("body")
    body_matches = False
    if isinstance(raw_body, str):
        try:
            body_matches = json.loads(raw_body) == expected_body
        except (TypeError, ValueError):
            body_matches = False
    if not body_matches:
        problems.append("extendedData.body mismatch (expected ref=main and window input)")
    return problems


def job_payload(title: str, hour: int, minute: int, window: str, folder_id: int, token: str) -> dict[str, Any]:
    return {
        "job": {
            "enabled": True,
            "title": title,
            "saveResponses": True,
            "url": GH_DISPATCH_URL,
            "requestTimeout": 30,
            "redirectSuccess": False,
            "folderId": folder_id,
            "schedule": {
                "timezone": TIMEZONE,
                "expiresAt": 0,
                "hours": [hour],
                "mdays": [-1],
                "minutes": [minute],
                "months": [-1],
                "wdays": WEEKDAYS,
            },
            "requestMethod": 1,  # POST
            "auth": {"enable": False, "user": "", "password": ""},
            "notification": notification_payload(),
            "extendedData": {
                "headers": github_headers(token),
                "body": json.dumps(
                    {"ref": "main", "inputs": {"window": window}},
                    separators=(",", ":"),
                ),
            },
        }
    }


def ensure_folder(api_key: str) -> int:
    folders = api(api_key, "GET", "/folders").get("folders", [])
    for folder in folders:
        if folder.get("title") == FOLDER_TITLE:
            return int(folder["folderId"])
    created = api(api_key, "PUT", "/folders", {"folder": {"title": FOLDER_TITLE}})
    folder_id = int(created["folderId"])
    print(f"created folder {folder_id}: {FOLDER_TITLE}")
    time.sleep(0.5)
    return folder_id


def main() -> int:
    api_key = os.environ.get("CJO_API_KEY", "").strip()
    token = os.environ.get("GH_PAT", "").strip()
    if not api_key:
        print("missing env CJO_API_KEY", file=sys.stderr)
        return 2
    if not token:
        print("missing env GH_PAT", file=sys.stderr)
        return 2

    try:
        folder_id = ensure_folder(api_key)
        jobs_payload = api(api_key, "GET", "/jobs")
    except Exception as exc:
        print(f"cron-job.org setup failed before updating jobs: {exc}", file=sys.stderr)
        return 1
    if jobs_payload.get("someFailed") is True:
        print(
            "GET /jobs reported someFailed=true (list may be incomplete); "
            "refusing to update to avoid creating duplicate jobs",
            file=sys.stderr,
        )
        return 1
    managed_titles = {title for title, *_ in JOBS}
    by_title: dict[str, list[int]] = {}
    for job in jobs_payload.get("jobs", []):
        title = job.get("title")
        if isinstance(title, str) and title in managed_titles:
            by_title.setdefault(title, []).append(int(job["jobId"]))
    duplicates = {title: ids for title, ids in by_title.items() if len(ids) > 1}
    if duplicates:
        summary = ", ".join(f"{title!r}: {ids}" for title, ids in sorted(duplicates.items()))
        print(
            f"duplicate managed jobs found ({summary}); refusing to update; "
            "delete the duplicate jobs in the cron-job.org console first",
            file=sys.stderr,
        )
        return 1
    existing = {title: ids[0] for title, ids in by_title.items()}
    failed: list[str] = []
    for title, hour, minute, window in JOBS:
        payload = job_payload(title, hour, minute, window, folder_id, token)
        if title in existing:
            job_id = existing[title]
            api(api_key, "PATCH", f"/jobs/{job_id}", payload)
            action = "updated"
        else:
            job_id = int(api(api_key, "PUT", "/jobs", payload)["jobId"])
            action = "created"
        print(f"{action} jobId={job_id} {title} window={window}")
        # 创建限速 1 次/秒、5 次/分钟；更新限速 5 次/秒。保守统一间隔。
        time.sleep(1.2 if action == "created" else 0.5)
        try:
            details = api(api_key, "GET", f"/jobs/{job_id}").get("jobDetails")
            problems = verify_job_details(
                details, title, hour, minute, window, folder_id, token
            )
        except Exception as exc:
            problems = [f"GET /jobs/{job_id} failed: {exc}"]
        if problems:
            failed.append(f"jobId={job_id}")
            print(
                f"verification FAILED jobId={job_id}: " + "; ".join(problems),
                file=sys.stderr,
            )
        else:
            print(
                f"verified jobId={job_id}: enabled=true, notification mode=1, "
                "onFailure=true, onSuccess=true, onDisable=true, request+schedule match"
            )
    print(
        "IMPORTANT: REST API cannot create/list/verify notification channels. "
        "In https://console.cron-job.org -> Settings -> Notification channels, "
        "add and confirm an email channel (or enable the built-in account email), "
        "then send a test notification from the console."
    )
    if failed:
        print(
            f"done with verification failures: {', '.join(failed)}; "
            "inspect the cron-job.org job notification settings and console channels",
            file=sys.stderr,
        )
        return 1
    print(
        "done; all 4 jobs verified "
        "(enabled + notification flags + mode=1 + request/schedule/header/body)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
