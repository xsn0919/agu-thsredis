import io
import json
import os
import unittest
import urllib.error
from datetime import datetime
from unittest import mock

import notify_listener as n
import trigger_guard as g

FIXED_NOW = datetime(2026, 1, 5, 8, 25, tzinfo=n.BEIJING_TZ)
TOKEN = "ghp_test_token_secret_value"
SECRETS = (
    TOKEN,
    "channel-secret",
    "redis-secret",
    "smtp-secret",
    "sender@example.com",
    "to@example.com",
)


def make_settings(**overrides):
    env = {
        "REDIS_PASSWORD": "redis-secret",
        "REDIS_CHANNEL": "channel-secret",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_USER": "sender@example.com",
        "SMTP_PASS": "smtp-secret",
        "MAIL_TO": "to@example.com",
    }
    env.update(overrides)
    return n.load_settings(env)


def dispatch_run(
    window="morning",
    *,
    status="queued",
    conclusion=None,
    created_at="2026-01-05T00:00:10Z",
    display_title=None,
    event="workflow_dispatch",
):
    if display_title is None:
        display_title = f"Redex 信号提醒 [{window}]" if window else "Redex 信号提醒 [manual]"
    run = {
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "created_at": created_at,
        "display_title": display_title,
        "name": "Redex 开单信号提醒",
    }
    return run


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


class FakeOpener:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, request, timeout=0):
        self.calls.append((request, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class PureLogicTests(unittest.TestCase):
    def test_parse_github_datetime(self):
        beijing = g.parse_github_datetime("2026-01-05T00:05:00Z")
        self.assertEqual(beijing, datetime(2026, 1, 5, 8, 5, tzinfo=n.BEIJING_TZ))
        self.assertEqual(beijing.utcoffset(), n.timedelta(hours=8))

        offset = g.parse_github_datetime("2026-01-05T08:05:00+08:00")
        self.assertEqual(offset, beijing)

        naive = g.parse_github_datetime("2026-01-05T08:05:00")
        self.assertEqual(naive, datetime(2026, 1, 5, 16, 5, tzinfo=n.BEIJING_TZ))

        for value in (None, "", "   ", "not-a-date", 123, "2026-13-40T00:00:00Z"):
            with self.subTest(value=value):
                self.assertIsNone(g.parse_github_datetime(value))

    def test_run_window(self):
        self.assertEqual(g.run_window(dispatch_run("morning")), "morning")
        self.assertEqual(g.run_window(dispatch_run("afternoon")), "afternoon")

        manual = dispatch_run("")
        self.assertEqual(manual["display_title"], "Redex 信号提醒 [manual]")
        self.assertEqual(g.run_window(manual), "")

        by_name = dispatch_run("", display_title="")
        by_name["name"] = "Redex 信号提醒 [afternoon]"
        self.assertEqual(g.run_window(by_name), "afternoon")

        preferred = dispatch_run("afternoon")
        preferred["name"] = "Redex 信号提醒 [morning]"
        self.assertEqual(g.run_window(preferred), "afternoon")

        schedule = dispatch_run("morning", event="schedule")
        self.assertEqual(g.run_window(schedule), "")

        # 其他 workflow / 没有标签 / 标签不在末尾都不匹配
        for title in (
            "Redex 信号提醒 [morning] extra",
            "Redex 信号提醒 [morning",
            "Redex 信号提醒 [evening]",
            "",
            None,
        ):
            with self.subTest(title=title):
                self.assertEqual(g.run_window(dispatch_run("", display_title=title)), "")

    def test_is_healthy_run_and_describe_run(self):
        for status in ("queued", "in_progress", "waiting", "requested", "pending", "QUEUED"):
            with self.subTest(status=status):
                self.assertTrue(g.is_healthy_run({"status": status, "conclusion": None}))
        self.assertTrue(
            g.is_healthy_run({"status": "completed", "conclusion": "success"})
        )
        self.assertTrue(
            g.is_healthy_run({"status": "COMPLETED", "conclusion": "SUCCESS"})
        )
        for conclusion in (
            "failure", "cancelled", "timed_out", "skipped", "neutral",
            "action_required", "startup_failure", "stale", None, "",
        ):
            with self.subTest(conclusion=conclusion):
                self.assertFalse(
                    g.is_healthy_run({"status": "completed", "conclusion": conclusion})
                )
        for run in ({}, {"status": ""}, {"status": "completed"}):
            with self.subTest(run=run):
                self.assertFalse(g.is_healthy_run(run))

        self.assertEqual(g.describe_run({"status": "completed", "conclusion": "failure"}), "completed/failure")
        self.assertEqual(g.describe_run({"status": "queued", "conclusion": None}), "queued")
        self.assertEqual(g.describe_run({}), "unknown")

    def test_evaluate_runs_filters_day_window_and_event(self):
        runs = [
            dispatch_run("morning", status="queued", created_at="2026-01-05T00:00:10Z"),
            # 以下都不应计入：其他窗口、schedule、manual、昨天、无时间
            dispatch_run("afternoon", status="completed", conclusion="success"),
            dispatch_run(
                "morning", status="completed", conclusion="success",
                created_at="2026-01-05T00:00:10Z", event="schedule",
            ),
            dispatch_run("morning", display_title="Redex 信号提醒 [manual]"),
            dispatch_run("morning", created_at="2026-01-04T15:59:59Z"),  # 北京 01-04 23:59:59
            dispatch_run("morning", created_at=""),
            "not-a-dict",
        ]
        result = g.evaluate_runs(runs, "morning", FIXED_NOW)
        self.assertTrue(result.healthy)
        self.assertEqual(result.reason, "")
        self.assertEqual(result.matching_count, 1)

        # 北京时间零点边界：UTC 前一天 16:00 属于北京时间当天
        boundary = [dispatch_run("morning", created_at="2026-01-04T16:00:00Z")]
        result = g.evaluate_runs(boundary, "morning", FIXED_NOW)
        self.assertTrue(result.healthy)
        self.assertEqual(result.matching_count, 1)

        # now 用 UTC 表示时也必须按北京时间日期筛选
        utc_now = datetime(2026, 1, 5, 0, 25, tzinfo=n.UTC)
        result = g.evaluate_runs(runs, "morning", utc_now)
        self.assertTrue(result.healthy)

    def test_evaluate_runs_healthy_combinations(self):
        for status, conclusion in (
            ("queued", None),
            ("in_progress", None),
            ("waiting", None),
            ("requested", None),
            ("pending", None),
            ("completed", "success"),
        ):
            with self.subTest(status=status):
                runs = [
                    dispatch_run("afternoon", status="completed", conclusion="failure"),
                    dispatch_run("afternoon", status=status, conclusion=conclusion),
                ]
                result = g.evaluate_runs(runs, "afternoon", FIXED_NOW)
                self.assertTrue(result.healthy)
                self.assertEqual(result.matching_count, 2)
                self.assertEqual(result.observed_status, "")

    def test_evaluate_runs_uses_run_started_at_fallback(self):
        run = dispatch_run("morning", status="completed", conclusion="success", created_at="")
        run["run_started_at"] = "2026-01-05T00:01:00Z"
        result = g.evaluate_runs([run], "morning", FIXED_NOW)
        self.assertTrue(result.healthy)
        self.assertEqual(result.matching_count, 1)

        run["run_started_at"] = "not-a-date"
        result = g.evaluate_runs([run], "morning", FIXED_NOW)
        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, n.TRIGGER_GUARD_MISSING)
        self.assertEqual(result.matching_count, 0)

    def test_evaluate_runs_missing(self):
        runs = [
            dispatch_run("afternoon", status="queued"),
            dispatch_run("morning", event="schedule", status="queued"),
            dispatch_run("morning", created_at="2026-01-04T15:59:59Z"),
            dispatch_run("", display_title="Redex 信号提醒 [manual]"),
        ]
        result = g.evaluate_runs(runs, "morning", FIXED_NOW)
        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, n.TRIGGER_GUARD_MISSING)
        self.assertEqual(result.matching_count, 0)
        self.assertEqual(result.observed_status, "")

        result = g.evaluate_runs([], "morning", FIXED_NOW)
        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, n.TRIGGER_GUARD_MISSING)

    def test_evaluate_runs_unhealthy_reports_latest(self):
        runs = [
            dispatch_run(
                "morning", status="completed", conclusion="failure",
                created_at="2026-01-05T00:00:10Z",
            ),
            dispatch_run(
                "morning", status="completed", conclusion="cancelled",
                created_at="2026-01-05T00:10:00Z",
            ),
            dispatch_run(
                "morning", status="completed", conclusion="timed_out",
                created_at="2026-01-05T00:05:00Z",
            ),
            # 其他窗口的不健康运行不影响 morning
            dispatch_run(
                "afternoon", status="completed", conclusion="failure",
                created_at="2026-01-05T00:20:00Z",
            ),
        ]
        result = g.evaluate_runs(runs, "morning", FIXED_NOW)
        self.assertFalse(result.healthy)
        self.assertEqual(result.reason, n.TRIGGER_GUARD_UNHEALTHY)
        self.assertEqual(result.matching_count, 3)
        self.assertEqual(result.observed_status, "completed/cancelled（当日同窗口相关运行共 3 条）")


class FetchTests(unittest.TestCase):
    def test_fetch_builds_request_and_filters_non_dict_runs(self):
        opener = FakeOpener(
            FakeResponse(
                json.dumps(
                    {
                        "total_count": 3,
                        "workflow_runs": [{"id": 1}, "bad", {"id": 2}, None],
                    }
                ).encode("utf-8")
            )
        )
        runs = g.fetch_workflow_dispatch_runs(
            "xsn0919/agu-thsredis",
            TOKEN,
            api_url="https://api.github.example/",
            timeout=7.5,
            opener=opener,
        )
        self.assertEqual(runs, [{"id": 1}, {"id": 2}])
        self.assertEqual(len(opener.calls), 1)
        request, timeout = opener.calls[0]
        self.assertEqual(timeout, 7.5)
        self.assertEqual(
            request.full_url,
            "https://api.github.example/repos/xsn0919/agu-thsredis/actions/workflows/"
            "signal-notifier.yml/runs?event=workflow_dispatch&per_page=100",
        )
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(request.headers.get("X-github-api-version"), "2022-11-28")
        self.assertEqual(request.headers.get("User-agent"), "signal-notifier-trigger-guard")

    def test_fetch_default_api_url(self):
        opener = FakeOpener(FakeResponse(b'{"workflow_runs": []}'))
        self.assertEqual(
            g.fetch_workflow_dispatch_runs("owner/repo", TOKEN, api_url="", opener=opener),
            [],
        )
        request, _ = opener.calls[0]
        self.assertTrue(
            request.full_url.startswith(
                "https://api.github.com/repos/owner/repo/actions/workflows/signal-notifier.yml/runs"
            )
        )

    def test_fetch_rejects_invalid_repo_before_network(self):
        for repo in ("", "no-slash", "a/b/c", "owner/repo?x=1", "owner/repo\n"):
            with self.subTest(repo=repo):
                opener = FakeOpener(FakeResponse(b'{"workflow_runs": []}'))
                with self.assertRaises(ValueError):
                    g.fetch_workflow_dispatch_runs(repo, TOKEN, opener=opener)
                self.assertEqual(opener.calls, [])

    def test_fetch_http_error_does_not_expose_token(self):
        url = "https://api.github.com/repos/owner/repo/actions/workflows/signal-notifier.yml/runs"
        error = urllib.error.HTTPError(
            url, 403, "Forbidden", None, io.BytesIO(f"denied {TOKEN}".encode())
        )
        with self.assertRaises(RuntimeError) as ctx:
            g.fetch_workflow_dispatch_runs("owner/repo", TOKEN, opener=FakeOpener(error))
        message = str(ctx.exception)
        self.assertIn("HTTP 403", message)
        self.assertNotIn(TOKEN, message)

    def test_fetch_url_error_and_invalid_payloads(self):
        with self.assertRaises(RuntimeError) as ctx:
            g.fetch_workflow_dispatch_runs(
                "owner/repo", TOKEN, opener=FakeOpener(urllib.error.URLError("connection refused"))
            )
        self.assertIn("connection refused", str(ctx.exception))

        for body in (
            b"not json",
            b"[]",
            b'{"workflow_runs": "nope"}',
            b'{"workflow_runs": {}}',
            b"\xff\xfe",
            b"",
        ):
            with self.subTest(body=body):
                with self.assertRaises(RuntimeError) as ctx:
                    g.fetch_workflow_dispatch_runs(
                        "owner/repo", TOKEN, opener=FakeOpener(FakeResponse(body))
                    )
                self.assertIn("返回格式异常", str(ctx.exception))
                self.assertNotIn(TOKEN, str(ctx.exception))

    def test_safe_error_redacts_token_and_settings_secrets(self):
        settings = make_settings()
        exc = RuntimeError(
            f"{TOKEN} channel-secret redis-secret smtp-secret sender@example.com to@example.com"
        )
        text = g._safe_error(exc, TOKEN, settings)
        self.assertIn("***", text)
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        self.assertEqual(g._safe_error(RuntimeError("plain"), "", settings), "plain")


class ParserTests(unittest.TestCase):
    def test_parse_args(self):
        args = g.build_arg_parser().parse_args(["--window", "morning", "--dry-run"])
        self.assertEqual(args.window, "morning")
        self.assertTrue(args.dry_run)

        args = g.build_arg_parser().parse_args(["--window", "afternoon"])
        self.assertEqual(args.window, "afternoon")
        self.assertFalse(args.dry_run)

        for argv in ([], ["--window", "evening"], ["--dry-run"]):
            with self.subTest(argv=argv):
                with mock.patch("sys.stderr", io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        g.build_arg_parser().parse_args(argv)
                self.assertEqual(ctx.exception.code, 2)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()
        self.env = {
            "GITHUB_REPOSITORY": "xsn0919/agu-thsredis",
            "GITHUB_TOKEN": TOKEN,
        }

    def test_healthy_run_exits_zero_without_sending_mail(self):
        runs = [dispatch_run("morning", status="queued")]
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            n, "configure_logging"
        ), mock.patch.object(n, "beijing_now", return_value=FIXED_NOW), mock.patch.object(
            n, "load_settings", return_value=self.settings
        ) as load_settings, mock.patch.object(
            g, "fetch_workflow_dispatch_runs", return_value=runs
        ) as fetch, mock.patch.object(n, "SmtpSender") as smtp_cls, mock.patch.object(
            n, "send_direct_with_retries"
        ) as send_direct:
            with self.assertLogs(g.LOG, level="INFO") as cm:
                code = g.main(["--window", "morning"])

        self.assertEqual(code, 0)
        load_settings.assert_called_once_with(require_redis=False, require_smtp=True)
        fetch.assert_called_once_with(
            "xsn0919/agu-thsredis", TOKEN, api_url="https://api.github.com"
        )
        smtp_cls.assert_not_called()
        send_direct.assert_not_called()
        log_text = "\n".join(cm.output)
        self.assertIn("上午窗口触发检查通过", log_text)
        self.assertIn("共 1 条相关运行", log_text)
        for secret in SECRETS:
            self.assertNotIn(secret, log_text)

    def test_missing_trigger_sends_ops_alert_and_redacts_logs(self):
        env = dict(self.env)
        env["GITHUB_API_URL"] = "https://api.github.example"
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            n, "configure_logging"
        ), mock.patch.object(n, "beijing_now", return_value=FIXED_NOW), mock.patch.object(
            n, "load_settings", return_value=self.settings
        ), mock.patch.object(
            g, "fetch_workflow_dispatch_runs", return_value=[]
        ) as fetch, mock.patch.object(n, "SmtpSender") as smtp_cls, mock.patch.object(
            n, "send_direct_with_retries"
        ) as send_direct:
            with self.assertLogs(g.LOG, level="INFO") as cm:
                code = g.main(["--window", "morning"])

        self.assertEqual(code, 0)
        fetch.assert_called_once_with(
            "xsn0919/agu-thsredis", TOKEN, api_url="https://api.github.example"
        )
        smtp_cls.assert_called_once_with(self.settings)
        self.assertEqual(send_direct.call_count, 1)
        args, kwargs = send_direct.call_args
        sender, settings, subject, text, html_body, logger = args
        self.assertIs(sender, smtp_cls.return_value)
        self.assertIs(settings, self.settings)
        self.assertIs(logger, g.LOG)
        self.assertEqual(kwargs, {"kind": "触发告警"})
        self.assertEqual(subject, "[开单信号] cron-job.org 主触发异常（上午窗口）")
        self.assertIn("未发现今天该窗口", text)
        self.assertIn(n.OPS_NOTICE, text)
        self.assertNotIn(n.IMPORTANT_NOTICE, text)
        self.assertNotIn("本邮件仅表示监听频道收到了", text)
        self.assertIn("cron-job.org 主触发异常", html_body)
        self.assertNotIn("channel-secret", text + html_body)
        self.assertNotIn("redis-secret", text + html_body)
        log_text = "\n".join(cm.output)
        self.assertIn("未发现健康的主触发运行", log_text)
        self.assertIn("触发告警邮件已发送", log_text)
        for secret in SECRETS:
            self.assertNotIn(secret, log_text)

    def test_unhealthy_trigger_sends_run_unhealthy_alert(self):
        runs = [
            dispatch_run(
                "morning", status="completed", conclusion="failure",
                created_at="2026-01-05T00:00:10Z",
            ),
            dispatch_run(
                "morning", status="completed", conclusion="cancelled",
                created_at="2026-01-05T00:10:00Z",
            ),
        ]
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            n, "configure_logging"
        ), mock.patch.object(n, "beijing_now", return_value=FIXED_NOW), mock.patch.object(
            n, "load_settings", return_value=self.settings
        ), mock.patch.object(
            g, "fetch_workflow_dispatch_runs", return_value=runs
        ), mock.patch.object(n, "SmtpSender"), mock.patch.object(
            n, "send_direct_with_retries"
        ) as send_direct:
            with self.assertLogs(g.LOG, level="INFO") as cm:
                code = g.main(["--window", "morning"])

        self.assertEqual(code, 0)
        self.assertEqual(send_direct.call_count, 1)
        _, _, subject, text, html_body, _ = send_direct.call_args.args
        self.assertEqual(subject, "[开单信号] cron-job.org 触发的运行异常（上午窗口）")
        self.assertIn("completed/cancelled", text)
        self.assertIn("相关运行共 2 条", text)
        self.assertIn(n.OPS_NOTICE, text)
        self.assertNotIn(n.IMPORTANT_NOTICE, text)
        self.assertNotIn("channel-secret", text + html_body)
        self.assertIn("未发现健康的主触发运行（run_unhealthy；当日同窗口相关运行 2 条）", "\n".join(cm.output))

    def test_send_failure_returns_one_without_leaking_secrets(self):
        leaky = RuntimeError(
            f"smtp down {TOKEN} channel-secret redis-secret smtp-secret "
            "sender@example.com to@example.com"
        )
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            n, "configure_logging"
        ), mock.patch.object(n, "beijing_now", return_value=FIXED_NOW), mock.patch.object(
            n, "load_settings", return_value=self.settings
        ), mock.patch.object(
            g, "fetch_workflow_dispatch_runs", return_value=[]
        ), mock.patch.object(n, "SmtpSender"), mock.patch.object(
            n, "send_direct_with_retries", side_effect=leaky
        ):
            with self.assertLogs(g.LOG, level="INFO") as cm:
                code = g.main(["--window", "morning"])

        self.assertEqual(code, 1)
        log_text = "\n".join(cm.output)
        self.assertIn("触发告警邮件发送失败", log_text)
        self.assertIn("***", log_text)
        for secret in SECRETS:
            self.assertNotIn(secret, log_text)

    def test_api_query_failure_returns_one_without_sending(self):
        error = RuntimeError(f"GitHub Actions API 查询失败：HTTP 500 {TOKEN} channel-secret")
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            n, "configure_logging"
        ), mock.patch.object(n, "beijing_now", return_value=FIXED_NOW), mock.patch.object(
            n, "load_settings", return_value=self.settings
        ), mock.patch.object(
            g, "fetch_workflow_dispatch_runs", side_effect=error
        ), mock.patch.object(n, "SmtpSender") as smtp_cls, mock.patch.object(
            n, "send_direct_with_retries"
        ) as send_direct:
            with self.assertLogs(g.LOG, level="INFO") as cm:
                code = g.main(["--window", "morning"])

        self.assertEqual(code, 1)
        smtp_cls.assert_not_called()
        send_direct.assert_not_called()
        log_text = "\n".join(cm.output)
        self.assertIn("跳过告警", log_text)
        self.assertIn("HTTP 500", log_text)
        self.assertIn("***", log_text)
        for secret in SECRETS:
            self.assertNotIn(secret, log_text)

    def test_missing_github_env_returns_one(self):
        cases = [
            ({}, "缺少 GITHUB_REPOSITORY 或 GITHUB_TOKEN"),
            ({"GITHUB_REPOSITORY": "xsn0919/agu-thsredis"}, "缺少 GITHUB_REPOSITORY 或 GITHUB_TOKEN"),
            ({"GITHUB_TOKEN": TOKEN}, "缺少 GITHUB_REPOSITORY 或 GITHUB_TOKEN"),
            (
                {"GITHUB_REPOSITORY": "xsn0919/agu-thsredis", "GITHUB_TOKEN": "   "},
                "缺少 GITHUB_REPOSITORY 或 GITHUB_TOKEN",
            ),
        ]
        for env, expected_log in cases:
            with self.subTest(env_keys=sorted(env)):
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                    n, "configure_logging"
                ), mock.patch.object(n, "beijing_now", return_value=FIXED_NOW), mock.patch.object(
                    n, "load_settings", return_value=self.settings
                ), mock.patch.object(
                    g, "fetch_workflow_dispatch_runs"
                ) as fetch, mock.patch.object(n, "SmtpSender") as smtp_cls:
                    with self.assertLogs(g.LOG, level="INFO") as cm:
                        code = g.main(["--window", "morning"])

                self.assertEqual(code, 1)
                fetch.assert_not_called()
                smtp_cls.assert_not_called()
                log_text = "\n".join(cm.output)
                self.assertIn(expected_log, log_text)
                for secret in SECRETS:
                    self.assertNotIn(secret, log_text)

    def test_config_error_returns_two(self):
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            n, "configure_logging"
        ), mock.patch.object(n, "beijing_now", return_value=FIXED_NOW), mock.patch.object(
            n, "load_settings", side_effect=n.ConfigError("SMTP_HOST 缺失")
        ), mock.patch.object(g, "fetch_workflow_dispatch_runs") as fetch:
            with self.assertLogs(g.LOG, level="INFO") as cm:
                code = g.main(["--window", "morning"])

        self.assertEqual(code, 2)
        fetch.assert_not_called()
        log_text = "\n".join(cm.output)
        self.assertIn("配置错误：SMTP_HOST 缺失", log_text)
        self.assertNotIn("Traceback", log_text)

    def test_dry_run_prints_alert_without_smtp_or_sending(self):
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            n, "configure_logging"
        ), mock.patch.object(n, "beijing_now", return_value=FIXED_NOW), mock.patch.object(
            n, "load_settings", return_value=self.settings
        ) as load_settings, mock.patch.object(
            g, "fetch_workflow_dispatch_runs", return_value=[]
        ), mock.patch.object(n, "DryRunSender") as dry_cls, mock.patch.object(
            n, "SmtpSender"
        ) as smtp_cls, mock.patch.object(n, "send_direct_with_retries") as send_direct:
            with self.assertLogs(g.LOG, level="INFO") as cm:
                code = g.main(["--window", "afternoon", "--dry-run"])

        self.assertEqual(code, 0)
        load_settings.assert_called_once_with(require_redis=False, require_smtp=False)
        dry_cls.assert_called_once_with(g.LOG)
        dry_cls.return_value.send.assert_called_once()
        subject, text, html_body = dry_cls.return_value.send.call_args.args
        self.assertEqual(subject, "[开单信号] cron-job.org 主触发异常（下午窗口）")
        self.assertIn(n.OPS_NOTICE, text)
        self.assertNotIn(n.IMPORTANT_NOTICE, text)
        self.assertIn("cron-job.org 主触发异常", html_body)
        smtp_cls.assert_not_called()
        send_direct.assert_not_called()
        log_text = "\n".join(cm.output)
        self.assertIn("触发检查演练完成", log_text)
        for secret in SECRETS:
            self.assertNotIn(secret, log_text)


if __name__ == "__main__":
    unittest.main()
