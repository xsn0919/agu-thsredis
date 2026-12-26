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


def valid_details(
    title, folder_id=7, *, hour=8, minute=0, window="morning", token=GH_PAT
):
    job = setup_jobs.job_payload(title, hour, minute, window, folder_id, token)["job"]
    return {"jobId": 101, **job}


def verify(details, title, folder_id=7, *, hour=8, minute=0, window="morning"):
    return setup_jobs.verify_job_details(
        details, title, hour, minute, window, folder_id, GH_PAT
    )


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
        some_failed=False,
    ):
        self.some_failed = some_failed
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
                ],
                "someFailed": self.some_failed,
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
    def setUp(self):
        self.title = setup_jobs.JOBS[0][0]

    def test_valid_details_accepted(self):
        details = valid_details(self.title, folder_id=7)
        self.assertEqual(verify(details, self.title, 7), [])

        # API 返回额外字段（如 selectedChannels 为空）不影响校验
        details["notification"]["selectedChannels"] = []
        details["nextExecution"] = 123
        self.assertEqual(verify(details, self.title, 7), [])

        # 请求头名按大小写不敏感匹配；请求体按 JSON 语义比较（键顺序无关）
        details["extendedData"]["headers"]["authorization"] = details[
            "extendedData"
        ]["headers"].pop("Authorization")
        details["extendedData"]["body"] = json.dumps(
            {"inputs": {"window": "morning"}, "ref": "main"}
        )
        self.assertEqual(verify(details, self.title, 7), [])

    def test_missing_or_invalid_details(self):
        for details in (None, {}, [], "bad", 1):
            with self.subTest(details=details):
                self.assertEqual(
                    verify(details, "title", 7),
                    ["jobDetails missing or invalid"],
                )

    def test_mismatched_fields_reported(self):
        details = valid_details(self.title, folder_id=7)
        details["enabled"] = False
        details["title"] = "other title"
        details["folderId"] = 99
        problems = verify(details, self.title, 7)
        self.assertEqual(
            problems,
            ["enabled is not true", "title mismatch", "folderId mismatch"],
        )

        for enabled in (None, 1, "true", 0):
            with self.subTest(enabled=enabled):
                details = valid_details(self.title, folder_id=7)
                details["enabled"] = enabled
                self.assertEqual(verify(details, self.title, 7), ["enabled is not true"])

        for folder_id in (None, True, "7", 0):
            with self.subTest(folder_id=folder_id):
                details = valid_details(self.title, folder_id=7)
                details["folderId"] = folder_id
                self.assertEqual(verify(details, self.title, 7), ["folderId mismatch"])

    def test_request_fields_and_auth_verified(self):
        cases = [
            ("url", "https://example.invalid/dispatch", "url mismatch"),
            ("requestMethod", 0, "requestMethod=0 (expected 1)"),
            ("requestMethod", True, "requestMethod=True (expected 1)"),
            ("requestTimeout", 60, "requestTimeout=60 (expected 30)"),
            ("requestTimeout", "30", "requestTimeout='30' (expected 30)"),
            ("saveResponses", False, "saveResponses=False (expected True)"),
            ("redirectSuccess", True, "redirectSuccess=True (expected False)"),
        ]
        for key, value, expected_problem in cases:
            with self.subTest(key=key, value=value):
                details = valid_details(self.title)
                details[key] = value
                self.assertEqual(verify(details, self.title), [expected_problem])

        details = valid_details(self.title)
        del details["url"]
        self.assertEqual(verify(details, self.title), ["url mismatch"])

        for auth in (None, "bad", {"enable": True, "user": "", "password": ""}):
            with self.subTest(auth=auth):
                details = valid_details(self.title)
                details["auth"] = auth
                self.assertEqual(verify(details, self.title), ["auth.enable is not false"])

    def test_schedule_verified(self):
        cases = [
            ("timezone", "UTC", "schedule.timezone='UTC' (expected 'Asia/Shanghai')"),
            ("expiresAt", 1, "schedule.expiresAt=1 (expected 0)"),
            ("hours", [9], "schedule.hours=[9] (expected [8])"),
            ("hours", [True], "schedule.hours=[True] (expected [8])"),
            ("minutes", [15], "schedule.minutes=[15] (expected [0])"),
            ("mdays", [1], "schedule.mdays=[1] (expected [-1])"),
            ("months", [12], "schedule.months=[12] (expected [-1])"),
            (
                "wdays",
                [1, 2, 3, 4],
                "schedule.wdays=[1, 2, 3, 4] (expected [1, 2, 3, 4, 5])",
            ),
        ]
        for key, value, expected_problem in cases:
            with self.subTest(key=key, value=value):
                details = valid_details(self.title)
                details["schedule"][key] = value
                self.assertEqual(verify(details, self.title), [expected_problem])

        details = valid_details(self.title)
        del details["schedule"]["hours"]
        self.assertEqual(
            verify(details, self.title),
            ["schedule.hours is missing (expected [8])"],
        )
        for schedule in (None, "bad", []):
            with self.subTest(schedule=schedule):
                details = valid_details(self.title)
                details["schedule"] = schedule
                self.assertEqual(verify(details, self.title), ["schedule missing"])

    def test_extended_data_headers_and_body_verified_without_leaking_pat(self):
        for extended in (None, "bad", []):
            with self.subTest(extended=extended):
                details = valid_details(self.title)
                details["extendedData"] = extended
                self.assertEqual(verify(details, self.title), ["extendedData missing"])

        details = valid_details(self.title)
        details["extendedData"]["headers"] = None
        self.assertEqual(verify(details, self.title), ["extendedData.headers missing"])

        wrong_fake_pat = "ghp_should_never_appear_in_problems"
        details = valid_details(self.title)
        details["extendedData"]["headers"]["Authorization"] = f"Bearer {wrong_fake_pat}"
        problems = verify(details, self.title)
        self.assertEqual(problems, ["extendedData.headers.Authorization mismatch"])
        self.assertNotIn(wrong_fake_pat, repr(problems))

        details = valid_details(self.title)
        del details["extendedData"]["headers"]["Authorization"]
        self.assertEqual(
            verify(details, self.title),
            ["extendedData.headers.Authorization missing or duplicated"],
        )

        details = valid_details(self.title)
        headers = details["extendedData"]["headers"]
        headers["authorization"] = headers["Authorization"]
        self.assertEqual(
            verify(details, self.title),
            ["extendedData.headers.Authorization missing or duplicated"],
        )

        details = valid_details(self.title)
        details["extendedData"]["headers"]["Accept"] = "application/json"
        self.assertEqual(
            verify(details, self.title),
            ["extendedData.headers.Accept mismatch"],
        )

        for body in (
            "",
            "not json",
            json.dumps({"ref": "dev", "inputs": {"window": "morning"}}),
            json.dumps({"ref": "main", "inputs": {"window": "afternoon"}}),
            json.dumps({"ref": "main", "inputs": {"window": "morning"}, "extra": 1}),
            None,
        ):
            with self.subTest(body=body):
                details = valid_details(self.title)
                details["extendedData"]["body"] = body
                self.assertEqual(
                    verify(details, self.title),
                    ["extendedData.body mismatch (expected ref=main and window input)"],
                )

    def test_missing_notification(self):
        for notification in (None, "bad", []):
            with self.subTest(notification=notification):
                details = valid_details(self.title)
                details["notification"] = notification
                self.assertEqual(verify(details, self.title), ["notification missing"])

    def test_notification_mismatches_and_strict_types(self):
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
                details = valid_details(self.title)
                details["notification"][key] = value
                self.assertEqual(verify(details, self.title), [expected_problem])

        details = valid_details(self.title)
        del details["notification"]["mode"]
        self.assertEqual(
            verify(details, self.title),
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

    def test_initial_api_failure_returns_one_without_traceback(self):
        fake = mock.Mock(side_effect=RuntimeError("HTTP 429 quota exceeded"))
        env = {"CJO_API_KEY": CJO_KEY, "GH_PAT": GH_PAT}
        code, out, err, fake_time = self.run_main(fake, env)

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(fake.call_count, 1)
        self.assertIn("setup failed before updating jobs", err)
        self.assertIn("HTTP 429", err)
        fake_time.sleep.assert_not_called()
        for secret in SECRETS:
            self.assertNotIn(secret, err)

    def test_jobs_list_some_failed_refuses_to_modify(self):
        titles = [title for title, *_ in setup_jobs.JOBS]
        fake = FakeCronApi(existing_titles=titles, some_failed=True)
        env = {"CJO_API_KEY": CJO_KEY, "GH_PAT": GH_PAT}
        code, out, err, fake_time = self.run_main(fake, env)

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(fake.calls, [("GET", "/folders", None), ("GET", "/jobs", None)])
        self.assertIn("someFailed=true", err)
        self.assertIn("refusing to update", err)
        self.assertNotIn("done;", out)
        fake_time.sleep.assert_not_called()
        for secret in SECRETS:
            self.assertNotIn(secret, out + err)

    def test_duplicate_managed_job_titles_refuse_to_modify(self):
        titles = [title for title, *_ in setup_jobs.JOBS]
        duplicate_title = titles[1]
        fake = FakeCronApi(existing_titles=[titles[0], duplicate_title, duplicate_title])
        env = {"CJO_API_KEY": CJO_KEY, "GH_PAT": GH_PAT}
        code, out, err, fake_time = self.run_main(fake, env)

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(fake.calls, [("GET", "/folders", None), ("GET", "/jobs", None)])
        self.assertIn("duplicate managed jobs found", err)
        self.assertIn(repr(duplicate_title), err)
        self.assertIn("[102, 103]", err)
        self.assertIn("delete the duplicate jobs", err)
        self.assertNotIn("done;", out)
        fake_time.sleep.assert_not_called()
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
