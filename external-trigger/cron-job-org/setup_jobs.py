#!/usr/bin/env python3
"""在 cron-job.org 创建或更新 4 个 Redex 外部触发任务（仅使用标准库）。

用法（PowerShell 示例）：
    $env:CJO_API_KEY = '<cron-job.org API key>'
    $env:GH_PAT = '<fine-grained GitHub PAT>'
    python setup_jobs.py

脚本是幂等的：按任务标题查找，存在则 PATCH 更新，不存在则 PUT 创建。
不会打印 API key、GitHub PAT 或请求头内容。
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
            "notification": {
                "onFailure": True,
                "onFailureCount": 1,
                "onSuccess": True,
                "onDisable": True,
                "onSslCertExpiry": False,
            },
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

    folder_id = ensure_folder(api_key)
    existing = {
        job.get("title"): int(job["jobId"])
        for job in api(api_key, "GET", "/jobs").get("jobs", [])
    }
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
    print("done; verify nextExecution and history in cron-job.org console or API")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
