import importlib.util
import io
import json
import os
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SETUP_PATH = REPO_ROOT / "external-trigger" / "cron-job-org" / "setup_jobs.py"

_spec = importlib.util.spec_from_file_location("cron_setup_jobs", SETUP_PATH)
assert _spec is not None and _spec.loader is not None
setup_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup_jobs)

CJO_KEY = "cjo_test_api_key_secret"
GH_PAT = "ghp_test_pat_secret"
SECRETS = (CJO_KEY, GH_PAT)


def valid_details(title, folder_id=7):
    return {
        "jobId": 101,
        "enabled": True,
        "title": title,
        "folderId": folder_id,
        "notification": dict(setup_jobs.NOTIFICATION_SETTINGS),
    }


class FakeCronApi:
    """模拟 cron-job.org REST API 的内存实现；记录调用但不记录 api_key。"""

    def __init__(
        self,
        *,
        existing_titles=(),
        folder_exists=True,
        folder_id=7,
        override_details=None,
        readback_error_for=None,
    ):
        self.folder_id = folder_id
        self.folders = (
            {folder_id: {"folderId": folder_id, "title": setup_jobs.FOLDER_TITLE}}
            if folder_exists
            else {}
        )
        self.jobs = {}
        self.next_job_id = 200
        for index, title in enumerate(existing_titles):
            job_id = 101 + index
            self.jobs[job_id] = {
                "jobId": job_id,
                "enabled": True,
                "title": title,
                "folderId": folder_id,
                "notification": dict(setup_jobs.NOTIFICATION_SETTINGS),
            }
        self.calls = []
        self.override_details = dict(override_details or {})
        self.readback_error_for = dict(readback_error_for or {})

    def __call__(self, api_key, method, path, payload=None):
        assert api_key == CJO_KEY
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/folders":
            return {"folders": list(self.folders.values())}
        if method == "PUT" and path == "/folders":
            folder = {"folderId": self.folder_id, "title": payload["folder"]["title"]}
            self.folders[self.folder_id] = folder
            return {"folderId": self.folder_id}
        if method == "GET" and path == "/jobs":
            return {
                "jobs": [
                    {"jobId": job_id, "title": job["title"]}
                    for job_id, job in self.jobs.items()
                ]
            }
        if method == "PUT" and path == "/jobs":
            job_id = self.next_job_id
            self.next_job_id += 1
            self.jobs[job_id] = {"jobId": job_id, **payload["job"]}
            return {"jobId": job_id}
        if method == "PATCH" and path.startswith("/jobs/"):
            job_id = int(path.split("/")[-1])
            if job_id not in self.jobs:
                raise RuntimeError(f"PATCH {path} -> HTTP 404: not found")
            self.jobs[job_id].update(payload["job"])
            return {}
        if method == "GET" and path.startswith("/jobs/"):
            job_id = int(path.split("/")[-1])
            if job_id in self.readback_error_for:
                raise RuntimeError(self.readback_error_for[job_id])
            if job_id not in self.jobs:
                raise RuntimeError(f"GET {path} -> HTTP 404: not found")
            details = {"jobId": job_id, **self.jobs[job_id]}
            details.update(self.override_details.get(job_id, {}))
            return {"jobDetails": details}
        raise AssertionError(f"unexpected API call: {method} {path}")


class NotificationPayloadTests(unittest.TestCase):
    def test_notification_settings_enable_all_channels_mode(self):
        settings = setup_jobs.NOTIFICATION_SETTINGS
        self.assertIs(settings["onFailure"], True)
        self.assertEqual(settings["onFailureCount"], 1)
        self.assertIs(settings["onSuccess"], True)
        self.assertIs(settings["onDisable"], True)
        self.assertIs(settings["onSslCertExpiry"], False)
        self.assertEqual(settings["mode"], 1)
        self.assertNotIn("selectedChannels", settings)

        payload = setup_jobs.notification_payload()
        self.assertEqual(payload, settings)
        self.assertIsNot(payload, settings)
        payload["mode"] = 0
        payload["onFailure"] = False
        self.assertEqual(setup_jobs.NOTIFICATION_SETTINGS["mode"], 1)
        self.assertIs(setup_jobs.NOTIFICATION_SETTINGS["onFailure"], True)

    def test_job_payload_fields_and_notifications(self):
        expected_windows = ["morning", "morning", "afternoon", "afternoon"]
        self.assertEqual(len(setup_jobs.JOBS), 4)
        for (title, hour, minute, window), expected_window in zip(
            setup_jobs.JOBS, expected_windows
        ):
            with self.subTest(title=title):
                payload = setup_jobs.job_payload(title, hour, minute, window, 42, GH_PAT)
                self.assertEqual(list(payload.keys()), ["job"])
                job = payload["job"]
                self.assertIs(job["enabled"], True)
                self.assertEqual(job["title"], title)
                self.assertIs(job["saveResponses"], True)
                self.assertEqual(job["url"], setup_jobs.GH_DISPATCH_URL)
                self.assertEqual(job["requestTimeout"], 30)
                self.assertIs(job["redirectSuccess"], False)
                self.assertEqual(job["folderId"], 42)
                self.assertEqual(
                    job["schedule"],
                    {
                        "timezone": "Asia/Shanghai",
                        "expiresAt": 0,
                        "hours": [hour],
                        "mdays": [-1],
                        "minutes": [minute],
                        "months": [-1],
                        "wdays": [1, 2, 3, 4, 5],
                    },
                )
                self.assertEqual(job["requestMethod"], 1)
                self.assertEqual(job["auth"], {"enable": False, "user": "", "password": ""})
                self.assertEqual(job["notification"], setup_jobs.NOTIFICATION_SETTINGS)
                self.assertIsNot(job["notification"], setup_jobs.NOTIFICATION_SETTINGS)
                self.assertEqual(job["notification"]["mode"], 1)
                headers = job["extendedData"]["headers"]
                self.assertEqual(headers["Authorization"], f"Bearer {GH_PAT}")
                self.assertEqual(headers["Accept"], "application/vnd.github+json")
                self.assertEqual(headers["X-GitHub-Api-Version"], "2022-11-28")
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(
                    json.loads(job["extendedData"]["body"]),
                    {"ref": "main", "inputs": {"window": window}},
                )
                self.assertEqual(window, expected_window)

    def test_four_jobs_schedule_times(self):
        self.assertEqual(
            [(title, hour, minute, window) for title, hour, minute, window in setup_jobs.JOBS],
            [
                ("Redex 上午主触发 08:00", 8, 0, "morning"),
                ("Redex 上午备用 08:15", 8, 15, "morning"),
                ("Redex 下午主触发 11:50", 11, 50, "afternoon"),
                ("Redex 下午备用 12:00", 12, 0, "afternoon"),
            ],
        )


class VerifyJobDetailsTests(unittest.TestCase):
    def test_valid_details_accepted(self):
        title = setup_jobs.JOBS[0][0]
        details = valid_details(title, folder_id=7)
        self.assertEqual(setup_jobs.verify_job_details(details, title, 7), [])

        # API 返回额外字段（如 selectedChannels 为空）不影响校验
        details["notification"]["selectedChannels"] = []
        details["url"] = setup_jobs.GH_DISPATCH_URL
        self.assertEqual(setup_jobs.verify_job_details(details, title, 7), [])

    def test_missing_or_invalid_details(self):
        for details in (None, {}, [], "bad", 1):
            with self.subTest(details=details):
                self.assertEqual(
                    setup_jobs.verify_job_details(details, "title", 7),
                    ["jobDetails missing or invalid"],
                )

    def test_mismatched_fields_reported(self):
        title = setup_jobs.JOBS[0][0]
        details = valid_details(title, folder_id=7)
        details["enabled"] = False
        details["title"] = "other title"
        details["folderId"] = 99
        problems = setup_jobs.verify_job_details(details, title, 7)
        self.assertEqual(
            problems,
            ["enabled is not true", "title mismatch", "folderId mismatch"],
        )

        for enabled in (None, 1, "true", 0):
            with self.subTest(enabled=enabled):
                details = valid_details(title, folder_id=7)
                details["enabled"] = enabled
                self.assertEqual(
                    setup_jobs.verify_job_details(details, title, 7),
                    ["enabled is not true"],
                )

    def test_missing_notification(self):
        title = setup_jobs.JOBS[0][0]
        for notification in (None, "bad", []):
            with self.subTest(notification=notification):
                details = valid_details(title, folder_id=7)
                details["notification"] = notification
                self.assertEqual(
                    setup_jobs.verify_job_details(details, title, 7),
                    ["notification missing"],
                )

    def test_notification_mismatches_and_strict_types(self):
        title = setup_jobs.JOBS[0][0]
        cases = [
            ("onFailure", False, "notification.onFailure=False (expected True)"),
            ("onFailure", 1, "notification.onFailure=1 (expected True)"),
            ("onFailureCount", 0, "notification.onFailureCount=0 (expected 1)"),
            ("onFailureCount", True, "notification.onFailureCount=True (expected 1)"),
            ("onSuccess", False, "notification.onSuccess=False (expected True)"),
            ("onDisable", False, "notification.onDisable=False (expected True)"),
            ("onSslCertExpiry", True, "notification.onSslCertExpiry=True (expected False)"),
            ("mode", 0, "notification.mode=0 (expected 1)"),
            ("mode", 2, "notification.mode=2 (expected 1)"),
            ("mode", True, "notification.mode=True (expected 1)"),
            ("mode", "1", "notification.mode='1' (expected 1)"),
            ("mode", None, "notification.mode=None (expected 1)"),
        ]
        for key, value, expected_problem in cases:
            with self.subTest(key=key, value=value):
                details = valid_details(title, folder_id=7)
                details["notification"][key] = value
                self.assertEqual(
                    setup_jobs.verify_job_details(details, title, 7),
                    [expected_problem],
                )

        details = valid_details(title, folder_id=7)
        del details["notification"]["mode"]
        self.assertEqual(
            setup_jobs.verify_job_details(details, title, 7),
            ["notification.mode is missing (expected 1)"],
        )


class MainTests(unittest.TestCase):
    def run_main(self, fake, env):
        fake_time = mock.Mock()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            setup_jobs, "api", side_effect=fake
        ), mock.patch.object(setup_jobs, "time", fake_time):
            with redirect_stdout(out), redirect_stderr(err):
                code = setup_jobs.main()
        return code, out.getvalue(), err.getvalue(), fake_time

    def test_missing_env_returns_two_without_leaking_values(self):
        cases = [
            ({}, "missing env CJO_API_KEY"),
            ({"CJO_API_KEY": "   "}, "missing env CJO_API_KEY"),
            ({"GH_PAT": GH_PAT}, "missing env CJO_API_KEY"),
            ({"CJO_API_KEY": CJO_KEY}, "missing env GH_PAT"),
            ({"CJO_API_KEY": CJO_KEY, "GH_PAT": "  "}, "missing env GH_PAT"),
        ]
        for env, expected in cases:
            with self.subTest(env_keys=sorted(env)):
                fake = FakeCronApi()
                code, out, err, fake_time = self.run_main(fake, env)
                self.assertEqual(code, 2)
                self.assertIn(expected, err)
                self.assertEqual(out, "")
                self.assertEqual(fake.calls, [])
                fake_time.sleep.assert_not_called()
                for secret in SECRETS:
                    if secret in env.values():
                        self.assertNotIn(secret, out + err)

    def test_updates_existing_jobs_and_verifies_each_readback(self):
        titles = [title for title, *_ in setup_jobs.JOBS]
        fake = FakeCronApi(existing_titles=titles, folder_exists=True, folder_id=7)
        env = {"CJO_API_KEY": CJO_KEY, "GH_PAT": GH_PAT}
        code, out, err, fake_time = self.run_main(fake, env)

        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(len(fake.calls), 2 + len(setup_jobs.JOBS) * 2)
        self.assertEqual(fake.calls[0], ("GET", "/folders", None))
        self.assertEqual(fake.calls[1], ("GET", "/jobs", None))
        for index, (title, _hour, _minute, window) in enumerate(setup_jobs.JOBS):
            job_id = 101 + index
            patch_call = fake.calls[2 + index * 2]
            get_call = fake.calls[3 + index * 2]
            self.assertEqual(patch_call[:2], ("PATCH", f"/jobs/{job_id}"))
            self.assertEqual(get_call, ("GET", f"/jobs/{job_id}", None))
            job = patch_call[2]["job"]
            self.assertIs(job["enabled"], True)
            self.assertEqual(job["title"], title)
            self.assertEqual(job["folderId"], 7)
            self.assertEqual(job["notification"], setup_jobs.NOTIFICATION_SETTINGS)
            self.assertEqual(job["notification"]["mode"], 1)
            self.assertEqual(job["extendedData"]["headers"]["Authorization"], f"Bearer {GH_PAT}")
            self.assertEqual(
                json.loads(job["extendedData"]["body"]),
                {"ref": "main", "inputs": {"window": window}},
            )
            self.assertIn(f"updated jobId={job_id} {title} window={window}", out)
            self.assertIn(f"verified jobId={job_id}", out)
        self.assertNotIn("created jobId=", out)
        self.assertEqual(
            [call.args for call in fake_time.sleep.call_args_list],
            [(0.5,)] * len(setup_jobs.JOBS),
        )
        self.assertIn("IMPORTANT: REST API cannot create/list/verify notification channels", out)
        self.assertIn("Settings -> Notification channels", out)
        self.assertIn("done; all 4 jobs verified", out)
        for secret in SECRETS:
            self.assertNotIn(secret, out + err)

    def test_creates_missing_folder_and_jobs_then_verifies(self):
        fake = FakeCronApi(existing_titles=[], folder_exists=False, folder_id=55)
        env = {"CJO_API_KEY": CJO_KEY, "GH_PAT": GH_PAT}
        code, out, err, fake_time = self.run_main(fake, env)

        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(len(fake.calls), 3 + len(setup_jobs.JOBS) * 2)
        self.assertEqual(fake.calls[0], ("GET", "/folders", None))
        self.assertEqual(fake.calls[1][:2], ("PUT", "/folders"))
        self.assertEqual(
            fake.calls[1][2], {"folder": {"title": setup_jobs.FOLDER_TITLE}}
        )
        self.assertEqual(fake.calls[2], ("GET", "/jobs", None))
        for index, (title, _hour, _minute, window) in enumerate(setup_jobs.JOBS):
            job_id = 200 + index
            put_call = fake.calls[3 + index * 2]
            get_call = fake.calls[4 + index * 2]
            self.assertEqual(put_call[:2], ("PUT", "/jobs"))
            self.assertEqual(get_call, ("GET", f"/jobs/{job_id}", None))
            job = put_call[2]["job"]
            self.assertEqual(job["folderId"], 55)
            self.assertEqual(job["notification"]["mode"], 1)
            self.assertEqual(job["title"], title)
            self.assertIn(f"created jobId={job_id} {title} window={window}", out)
            self.assertIn(f"verified jobId={job_id}", out)
        self.assertNotIn("updated jobId=", out)
        self.assertIn("created folder 55", out)
        self.assertEqual(
            [call.args for call in fake_time.sleep.call_args_list],
            [(0.5,)] + [(1.2,)] * len(setup_jobs.JOBS),
        )
        self.assertIn("IMPORTANT: REST API cannot create/list/verify notification channels", out)
        self.assertIn("done; all 4 jobs verified", out)
        for secret in SECRETS:
            self.assertNotIn(secret, out + err)

    def test_verification_failures_still_process_all_jobs_and_return_one(self):
        titles = [title for title, *_ in setup_jobs.JOBS]
        broken_notification = dict(setup_jobs.NOTIFICATION_SETTINGS)
        broken_notification["mode"] = 0
        fake = FakeCronApi(
            existing_titles=titles,
            folder_exists=True,
            override_details={102: {"notification": broken_notification}},
            readback_error_for={103: "GET /jobs/103 failed: HTTP 500: server error"},
        )
        env = {"CJO_API_KEY": CJO_KEY, "GH_PAT": GH_PAT}
        code, out, err, fake_time = self.run_main(fake, env)

        self.assertEqual(code, 1)
        # 4 个任务全部完成写入与回读，不因单个失败中止
        self.assertEqual(len(fake.calls), 2 + len(setup_jobs.JOBS) * 2)
        self.assertEqual(fake.calls[0], ("GET", "/folders", None))
        self.assertEqual(fake.calls[1], ("GET", "/jobs", None))
        for index in range(len(setup_jobs.JOBS)):
            self.assertEqual(fake.calls[2 + index * 2][:2], ("PATCH", f"/jobs/{101 + index}"))
            self.assertEqual(fake.calls[3 + index * 2][:2], ("GET", f"/jobs/{101 + index}"))
        self.assertIn("verified jobId=101", out)
        self.assertIn("verified jobId=104", out)
        self.assertNotIn("verified jobId=102", out)
        self.assertNotIn("verified jobId=103", out)
        self.assertIn("verification FAILED jobId=102", err)
        self.assertIn("notification.mode=0 (expected 1)", err)
        self.assertIn("verification FAILED jobId=103", err)
        self.assertIn("GET /jobs/103 failed: HTTP 500: server error", err)
        self.assertIn("done with verification failures: jobId=102, jobId=103", err)
        self.assertIn("IMPORTANT: REST API cannot create/list/verify notification channels", out)
        for secret in SECRETS:
            self.assertNotIn(secret, out + err)


class ApiTests(unittest.TestCase):
    def test_api_get_sets_auth_and_parses_json(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b'{"ok": true}'
        with mock.patch.object(setup_jobs.urllib.request, "urlopen", return_value=response) as urlopen:
            result = setup_jobs.api(CJO_KEY, "GET", "/jobs")
        self.assertEqual(result, {"ok": True})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.cron-job.org/jobs")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {CJO_KEY}")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(urlopen.call_args.kwargs, {"timeout": 30})

    def test_api_patch_sends_json_body_and_empty_response(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b""
        with mock.patch.object(setup_jobs.urllib.request, "urlopen", return_value=response) as urlopen:
            result = setup_jobs.api(CJO_KEY, "PATCH", "/jobs/123", {"job": {"enabled": True}})
        self.assertEqual(result, {})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.cron-job.org/jobs/123")
        self.assertEqual(request.get_method(), "PATCH")
        self.assertEqual(
            json.loads(request.data.decode("utf-8")), {"job": {"enabled": True}}
        )

    def test_api_http_error_includes_status_and_truncated_body_without_key(self):
        body = b'{"error":"' + b"x" * 400 + b'"}'
        error = urllib.error.HTTPError(
            "https://api.cron-job.org/jobs", 403, "Forbidden", None, io.BytesIO(body)
        )
        with mock.patch.object(setup_jobs.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(RuntimeError) as ctx:
                setup_jobs.api(CJO_KEY, "GET", "/jobs")
        message = str(ctx.exception)
        self.assertIn("cron-job.org API GET /jobs -> HTTP 403", message)
        self.assertIn('{"error":"', message)
        self.assertNotIn("x" * 300, message)
        self.assertNotIn(CJO_KEY, message)


if __name__ == "__main__":
    unittest.main()
