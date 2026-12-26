import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import notify_listener as n


FIXED_NOW = datetime(2026, 1, 5, 9, 31, 2, tzinfo=n.BEIJING_TZ)


def make_env(**overrides):
    env = {
        "REDIS_PASSWORD": "redis-secret",
        "REDIS_CHANNEL": "channel-secret",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_USER": "sender@example.com",
        "SMTP_PASS": "smtp-secret",
        "MAIL_TO": "to@example.com, to2@example.com",
    }
    env.update(overrides)
    return env


def make_settings(**overrides):
    return n.load_settings(make_env(**overrides))


def make_classification(data):
    raw = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return n.parse_message(raw)


class ConfigTests(unittest.TestCase):
    def test_defaults_and_secret_repr(self):
        s = make_settings(MAIL_CC="to@example.com, CC@example.com")
        self.assertEqual(s.redis_host, "8.148.243.22")
        self.assertEqual(s.redis_port, 6378)
        self.assertEqual(s.redis_password, "redis-secret")
        self.assertEqual(s.redis_channel, "channel-secret")
        self.assertEqual(s.redis_channel_2, "")
        self.assertEqual(s.redis_channels, ("channel-secret",))
        self.assertEqual(s.channel_stagger_seconds, 2.0)
        self.assertEqual(s.smtp_port, 465)
        self.assertEqual(s.smtp_security, "auto")
        self.assertEqual(s.mail_from, "sender@example.com")
        self.assertEqual(s.mail_to, ("to@example.com", "to2@example.com"))
        self.assertEqual(s.mail_cc, ("CC@example.com",))
        self.assertEqual(s.subject_prefix, "[开单信号]")
        self.assertTrue(s.notify_batch)
        self.assertTrue(s.notify_unknown)
        self.assertFalse(s.notify_startup)
        self.assertEqual(s.dedupe_seconds, 3.0)
        self.assertEqual(s.redis_alert_after, 5)
        self.assertEqual(s.heartbeat_morning_url, "")
        self.assertEqual(s.heartbeat_afternoon_url, "")
        text = repr(s)
        for secret in (
            "redis-secret", "channel-secret", "smtp-secret",
            "sender@example.com", "to@example.com", "CC@example.com",
        ):
            self.assertNotIn(secret, text)

    def test_required_fields(self):
        with self.assertRaises(n.ConfigError) as ctx:
            n.load_settings({}, require_redis=True, require_smtp=True)
        msg = str(ctx.exception)
        for name in (
            "REDIS_PASSWORD", "REDIS_CHANNEL", "SMTP_HOST",
            "SMTP_USER", "SMTP_PASS", "MAIL_TO",
        ):
            self.assertIn(name, msg)

    def test_missing_smtp_pass_mentions_only_name(self):
        env = make_env(SMTP_PASS="")
        with self.assertRaises(n.ConfigError) as ctx:
            n.load_settings(env)
        self.assertIn("SMTP_PASS", str(ctx.exception))
        self.assertNotIn("smtp-secret", str(ctx.exception))

    def test_dry_run_does_not_require_redis_or_smtp(self):
        s = n.load_settings({"MAIL_SUBJECT_PREFIX": "[演练]"}, require_redis=False, require_smtp=False)
        self.assertEqual(s.subject_prefix, "[演练]")
        self.assertEqual(s.mail_to, ())
        self.assertEqual(s.smtp_port, 465)

    def test_empty_values_fall_back_to_defaults(self):
        s = make_settings(
            REDIS_HOST="", REDIS_PORT="", REDIS_CHANNEL_2="",
            SMTP_SECURITY="", SMTP_PORT="", NOTIFY_BATCH="",
            NOTIFY_UNKNOWN="", NOTIFY_STARTUP="", DEDUPE_SECONDS="",
            REDIS_ALERT_AFTER="", CHANNEL_STAGGER_SECONDS="", MAIL_FROM="",
            HEARTBEAT_MORNING_URL="", HEARTBEAT_AFTERNOON_URL="",
        )
        self.assertEqual(s.redis_host, "8.148.243.22")
        self.assertEqual(s.redis_port, 6378)
        self.assertEqual(s.redis_channel_2, "")
        self.assertEqual(s.redis_channels, ("channel-secret",))
        self.assertEqual(s.channel_stagger_seconds, 2.0)
        self.assertEqual(s.smtp_port, 465)
        self.assertEqual(s.smtp_security, "auto")
        self.assertEqual(s.mail_from, "sender@example.com")
        self.assertTrue(s.notify_batch)
        self.assertTrue(s.notify_unknown)
        self.assertFalse(s.notify_startup)
        self.assertEqual(s.dedupe_seconds, 3.0)
        self.assertEqual(s.redis_alert_after, 5)

    def test_second_channel_config_and_secret_repr(self):
        s = make_settings(REDIS_CHANNEL_2="channel-two-secret")
        self.assertEqual(s.redis_channels, ("channel-secret", "channel-two-secret"))
        self.assertEqual(s.channel_slot("channel-secret"), 1)
        self.assertEqual(s.channel_slot("channel-two-secret"), 2)
        self.assertIsNone(s.channel_slot("unknown-channel"))
        text = repr(s)
        self.assertNotIn("channel-two-secret", text)
        redacted = s.redact("a channel-secret b channel-two-secret c redis-secret")
        for secret in ("channel-secret", "channel-two-secret", "redis-secret"):
            self.assertNotIn(secret, redacted)
        self.assertIn("***", redacted)

    def test_second_channel_validation(self):
        with self.assertRaises(n.ConfigError) as ctx:
            n.load_settings(make_env(REDIS_CHANNEL_2="channel-secret"))
        self.assertIn("REDIS_CHANNEL_2", str(ctx.exception))
        self.assertNotIn("channel-secret", str(ctx.exception))

        with self.assertRaises(n.ConfigError) as ctx:
            n.load_settings(make_env(REDIS_CHANNEL_2="line1\nline2"))
        self.assertIn("REDIS_CHANNEL_2", str(ctx.exception))
        self.assertNotIn("line1", str(ctx.exception))

    def test_channel_stagger_option(self):
        self.assertEqual(make_settings(CHANNEL_STAGGER_SECONDS="0").channel_stagger_seconds, 0.0)
        self.assertEqual(make_settings(CHANNEL_STAGGER_SECONDS="1.5").channel_stagger_seconds, 1.5)
        with self.assertRaises(n.ConfigError) as ctx:
            n.load_settings(make_env(CHANNEL_STAGGER_SECONDS="31"))
        self.assertIn("CHANNEL_STAGGER_SECONDS", str(ctx.exception))
        self.assertNotIn("31", str(ctx.exception))
        with self.assertRaises(n.ConfigError) as ctx:
            n.load_settings(make_env(CHANNEL_STAGGER_SECONDS="nan"))
        self.assertIn("CHANNEL_STAGGER_SECONDS", str(ctx.exception))

    def test_port_defaults_follow_security(self):
        self.assertEqual(make_settings(SMTP_SECURITY="ssl").smtp_port, 465)
        self.assertEqual(make_settings(SMTP_SECURITY="starttls").smtp_port, 587)
        self.assertEqual(make_settings(SMTP_SECURITY="none").smtp_port, 25)
        self.assertEqual(make_settings(SMTP_PORT="2525").smtp_port, 2525)

    def test_boolean_and_numeric_options(self):
        s = make_settings(
            NOTIFY_BATCH="0", NOTIFY_UNKNOWN="false", NOTIFY_STARTUP="Yes",
            DEDUPE_SECONDS="0", REDIS_ALERT_AFTER="0", MAIL_FROM="",
        )
        self.assertFalse(s.notify_batch)
        self.assertFalse(s.notify_unknown)
        self.assertTrue(s.notify_startup)
        self.assertEqual(s.dedupe_seconds, 0.0)
        self.assertEqual(s.redis_alert_after, 0)

    def test_invalid_values_do_not_echo_values(self):
        env = make_env(
            REDIS_PORT="not-int", SMTP_PORT="70000", SMTP_SECURITY="tls",
            MAIL_TO="bad-address", DEDUPE_SECONDS="nan", NOTIFY_BATCH="maybe",
            REDIS_ALERT_AFTER="-1", MAIL_SUBJECT_PREFIX="x\ny",
        )
        with self.assertRaises(n.ConfigError) as ctx:
            n.load_settings(env)
        msg = str(ctx.exception)
        for name in (
            "REDIS_PORT", "SMTP_PORT", "SMTP_SECURITY", "MAIL_TO",
            "DEDUPE_SECONDS", "NOTIFY_BATCH", "REDIS_ALERT_AFTER",
            "MAIL_SUBJECT_PREFIX",
        ):
            self.assertIn(name, msg)
        self.assertNotIn("bad-address", msg)
        self.assertNotIn("maybe", msg)

    def test_dotenv_parser(self):
        parsed = n.parse_dotenv(
            "\n".join(
                [
                    "# comment",
                    "export REDIS_HOST=10.0.0.1",
                    'REDIS_PASSWORD="p@ss #1=2"',
                    "SMTP_PASS='single$quote'",
                    "MAIL_SUBJECT_PREFIX=[测试]",
                    "EMPTY=",
                ]
            )
        )
        self.assertEqual(parsed["REDIS_HOST"], "10.0.0.1")
        self.assertEqual(parsed["REDIS_PASSWORD"], "p@ss #1=2")
        self.assertEqual(parsed["SMTP_PASS"], "single$quote")
        self.assertEqual(parsed["MAIL_SUBJECT_PREFIX"], "[测试]")
        self.assertEqual(parsed["EMPTY"], "")
        with self.assertRaises(n.ConfigError):
            n.parse_dotenv("NO_EQUALS_SIGN")
        with self.assertRaises(n.ConfigError):
            n.parse_dotenv("1BAD=value")

    def test_dotenv_file_and_env_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                'REDIS_HOST=10.0.0.1\nREDIS_PASSWORD="dotenv-pass"\nMAIL_TO=a@example.com\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"REDIS_HOST": "env-host"}, clear=True):
                s = n.load_settings(
                    None, require_redis=False, require_smtp=False, dotenv_path=path
                )
            self.assertEqual(s.redis_host, "env-host")
            self.assertEqual(s.redis_password, "dotenv-pass")
            self.assertEqual(s.mail_to, ("a@example.com",))

    def test_redact(self):
        s = make_settings(MAIL_CC="cc@example.com")
        text = "redis-secret/channel-secret/smtp-secret/sender@example.com/to2@example.com/cc@example.com"
        redacted = s.redact(text)
        for secret in (
            "redis-secret", "channel-secret", "smtp-secret",
            "sender@example.com", "to2@example.com", "cc@example.com",
        ):
            self.assertNotIn(secret, redacted)
        self.assertIn("***", redacted)

    def test_heartbeat_urls_config_and_redaction(self):
        morning_url = "https://hc-ping.com/11111111-2222-3333-4444-555555555555"
        afternoon_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee?token=secret-token-123"
        s = make_settings(
            HEARTBEAT_MORNING_URL=morning_url,
            HEARTBEAT_AFTERNOON_URL=afternoon_url,
        )
        self.assertEqual(s.heartbeat_morning_url, morning_url)
        self.assertEqual(s.heartbeat_afternoon_url, afternoon_url)
        self.assertEqual(s.heartbeat_url_for_window("morning"), morning_url)
        self.assertEqual(s.heartbeat_url_for_window("afternoon"), afternoon_url)
        self.assertEqual(s.heartbeat_url_for_window("unknown"), "")
        self.assertEqual(s.heartbeat_url_for_window(None), "")
        repr_text = repr(s)
        redacted = s.redact(
            f"fail {morning_url} {afternoon_url} "
            "11111111-2222-3333-4444-555555555555 secret-token-123"
        )
        for text in (repr_text, redacted):
            for secret in (
                "hc-ping.com", "11111111-2222-3333-4444-555555555555",
                "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "secret-token-123",
            ):
                self.assertNotIn(secret, text)
        self.assertIn("***", redacted)

    def test_heartbeat_url_validation_does_not_echo_value(self):
        bad_values = [
            ("HEARTBEAT_MORNING_URL", "ftp://hc-ping.com/secret-path"),
            ("HEARTBEAT_AFTERNOON_URL", "https://hc-ping.com/has space"),
            ("HEARTBEAT_MORNING_URL", "https://"),
            ("HEARTBEAT_AFTERNOON_URL", "https://hc-ping.com/line1\nline2"),
        ]
        for name, value in bad_values:
            with self.subTest(name=name, value=value):
                with self.assertRaises(n.ConfigError) as ctx:
                    n.load_settings(make_env(**{name: value}))
                message = str(ctx.exception)
                self.assertIn(name, message)
                self.assertNotIn(value, message)
                self.assertNotIn("secret-path", message)


class ParsingTests(unittest.TestCase):
    def test_heartbeat_exit_and_invalid(self):
        self.assertEqual(n.parse_message("xintiao").kind, n.KIND_HEARTBEAT)
        self.assertEqual(n.parse_message(" xintiao \n").kind, n.KIND_HEARTBEAT)
        self.assertEqual(n.parse_message("exit").kind, n.KIND_EXIT)
        for raw in ("not-json", "{bad", "", "   "):
            c = n.parse_message(raw)
            self.assertEqual(c.kind, n.KIND_UNKNOWN)
            self.assertIn("非 JSON", c.reason)

    def test_single_buy_signal(self):
        data = {"code": "600777", "strategy": "CA1", "type": 1, "price": 5.56, "num": 3}
        c = make_classification(data)
        self.assertEqual(c.kind, n.KIND_SINGLE)
        self.assertEqual(c.data, data)
        item = c.items[0]
        self.assertEqual(item.code, "600777")
        self.assertEqual(item.strategy, "CA1")
        self.assertEqual(item.label, "买入")
        self.assertEqual(item.side, "buy")
        self.assertEqual(item.price, "5.56")

    def test_single_type_mapping_and_missing_fields(self):
        cases = [
            (1, "buy", "买入"),
            (-1, "sell", "卖出"),
            (0, "pending", "未指定(0)"),
            (2, "other", "其他(2)"),
            ("1", "other", "其他(1)"),
            (True, "other", "其他(true)"),
            (None, "missing", "类型缺失"),
        ]
        for value, side, label in cases:
            c = make_classification({"code": 600777, "strategy": "CA1", "type": value})
            item = c.items[0]
            self.assertEqual((item.side, item.label), (side, label), value)
            self.assertEqual(item.code, "600777")
            self.assertIsNone(item.price)

        c = make_classification({"code": "600777", "strategy": "CA1"})
        self.assertEqual((c.items[0].side, c.items[0].label), ("missing", "类型缺失"))

        c = make_classification({"strategy": "", "type": 1, "price": ""})
        self.assertEqual(c.kind, n.KIND_SINGLE)
        self.assertEqual(c.items[0].code, "（缺失）")
        self.assertEqual(c.items[0].strategy, "（空）")
        self.assertIsNone(c.items[0].price)

    def test_batch_list(self):
        data = [
            {"code": "600777", "strategy": "CA1", "type": 1, "price": 5.56},
            '{"code": "000001", "strategy": "CA1", "type": -1, "price": "10.50"}',
            {"code": "300750", "strategy": "CA3", "type": 0},
            {"code": "600000", "strategy": "X", "type": 2},
            {"strategy": "X", "type": 1},
            {"code": "", "type": 1},
            "not-json",
            123,
            None,
        ]
        c = make_classification(data)
        self.assertEqual(c.kind, n.KIND_BATCH)
        self.assertEqual(
            [(i.code, i.label, i.side) for i in c.items],
            [
                ("600777", "买入", "buy"),
                ("000001", "卖出", "sell"),
                ("300750", "待处理(0)", "pending"),
                ("600000", "其他(2)", "other"),
            ],
        )

    def test_batch_dict(self):
        data = {
            "600777": {"code": "600777", "strategy": "CA1", "type": 1},
            "000001": '{"code": "000001", "strategy": "CA1", "type": -1}',
            "bad": 123,
            "bad2": {"strategy": "CA1", "type": 1},
        }
        c = make_classification(data)
        self.assertEqual(c.kind, n.KIND_BATCH)
        self.assertEqual([(i.code, i.label) for i in c.items], [("600777", "买入"), ("000001", "卖出")])

    def test_batch_without_valid_items_is_unknown(self):
        for data in (
            [],
            {},
            [{}],
            [{"strategy": "CA1", "type": 1}],
            {"code": "600777", "type": 1},
            {"x": "not-json"},
            123,
            "scalar",
            None,
        ):
            c = make_classification(data)
            self.assertEqual(c.kind, n.KIND_UNKNOWN, data)
            self.assertTrue(c.reason)


class DedupeAndTrackerTests(unittest.TestCase):
    def test_dedupe_cache(self):
        now = [100.0]
        cache = n.DedupeCache(3.0, clock=lambda: now[0])
        self.assertFalse(cache.is_duplicate("a"))
        self.assertTrue(cache.is_duplicate("a"))
        self.assertFalse(cache.is_duplicate("b"))
        now[0] = 103.0
        self.assertFalse(cache.is_duplicate("a"))
        self.assertTrue(cache.is_duplicate("a"))
        disabled = n.DedupeCache(0, clock=lambda: now[0])
        self.assertFalse(disabled.is_duplicate("x"))
        self.assertFalse(disabled.is_duplicate("x"))

    def test_dedupe_is_independent_per_channel(self):
        now = [100.0]
        cache = n.DedupeCache(3.0, clock=lambda: now[0])
        self.assertFalse(cache.is_duplicate("same", "chan-a"))
        self.assertTrue(cache.is_duplicate("same", "chan-a"))
        self.assertFalse(cache.is_duplicate("same", "chan-b"))
        self.assertTrue(cache.is_duplicate("same", "chan-b"))
        self.assertFalse(cache.is_duplicate("other", "chan-a"))
        now[0] = 103.0
        self.assertFalse(cache.is_duplicate("same", "chan-a"))

    def test_redis_alert_tracker(self):
        now = [0.0]
        tracker = n.RedisAlertTracker(3, cooldown=10.0, clock=lambda: now[0])
        self.assertFalse(tracker.record_failure())
        self.assertFalse(tracker.record_failure())
        self.assertTrue(tracker.record_failure())
        self.assertEqual(tracker.failures, 3)
        self.assertFalse(tracker.record_failure())
        self.assertFalse(tracker.record_failure())
        now[0] = 10.0
        self.assertTrue(tracker.record_failure())
        self.assertEqual(tracker.failures, 6)
        self.assertEqual(tracker.record_success(), 6)
        self.assertEqual(tracker.failures, 0)
        now[0] = 12.0
        self.assertFalse(tracker.record_failure())
        self.assertFalse(tracker.record_failure())
        self.assertFalse(tracker.record_failure())
        now[0] = 20.0
        self.assertTrue(tracker.record_failure())
        disabled = n.RedisAlertTracker(0, clock=lambda: 0.0)
        for _ in range(10):
            self.assertFalse(disabled.record_failure())


class FakeSmtpBase:
    instances = []
    supports_starttls = True
    fail_send = None

    def __init__(self, host, port, timeout, context=None):
        self.init_args = (host, port, timeout, context)
        self.calls = []
        self.sent_message = None
        FakeSmtpBase.instances.append(self)

    def ehlo(self):
        self.calls.append("ehlo")
        return (250, b"ok")

    def has_extn(self, name):
        self.calls.append(f"has_extn:{name}")
        return self.supports_starttls

    def starttls(self, context=None):
        self.calls.append(("starttls", context is not None))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, message, from_addr=None, to_addrs=None):
        self.calls.append(("send_message", from_addr, tuple(to_addrs)))
        self.sent_message = message
        if FakeSmtpBase.fail_send is not None:
            raise FakeSmtpBase.fail_send

    def quit(self):
        self.calls.append("quit")

    def close(self):
        self.calls.append("close")


class SmtpTests(unittest.TestCase):
    def setUp(self):
        FakeSmtpBase.instances = []
        FakeSmtpBase.supports_starttls = True
        FakeSmtpBase.fail_send = None

    def test_build_message_is_multipart_alternative(self):
        settings = make_settings(MAIL_CC="cc@example.com")
        msg = n.build_message(settings, "主题测试", "纯文本", "<p>HTML</p>")
        self.assertEqual(msg["Subject"], "主题测试")
        self.assertEqual(msg["From"], "sender@example.com")
        self.assertEqual(msg["To"], "to@example.com, to2@example.com")
        self.assertEqual(msg["Cc"], "cc@example.com")
        self.assertIsNotNone(msg["Message-ID"])
        self.assertIsNotNone(msg["Date"])
        self.assertTrue(msg.is_multipart())
        self.assertEqual(
            [part.get_content_type() for part in msg.iter_parts()],
            ["text/plain", "text/html"],
        )
        self.assertEqual(msg.get_body(("plain",)).get_content().strip(), "纯文本")
        self.assertEqual(msg.get_body(("html",)).get_content().strip(), "<p>HTML</p>")

    def test_auto_port_465_uses_ssl(self):
        with mock.patch.object(n.smtplib, "SMTP_SSL", FakeSmtpBase), mock.patch.object(
            n.smtplib, "SMTP", side_effect=AssertionError("plain SMTP must not be used")
        ):
            n.SmtpSender(make_settings(MAIL_CC="cc@example.com")).send(
                "主题", "纯文本", "<p>HTML</p>"
            )
        server = FakeSmtpBase.instances[0]
        host, port, timeout, context = server.init_args
        self.assertEqual((host, port), ("smtp.example.com", 465))
        self.assertIsNotNone(context)
        self.assertNotIn("starttls", str(server.calls))
        self.assertIn(("login", "sender@example.com", "smtp-secret"), server.calls)
        self.assertIn(
            ("send_message", "sender@example.com", ("to@example.com", "to2@example.com", "cc@example.com")),
            server.calls,
        )
        self.assertEqual(server.calls[-1], "quit")
        self.assertEqual(server.sent_message["Subject"], "主题")

    def test_auto_port_587_uses_starttls(self):
        with mock.patch.object(n.smtplib, "SMTP", FakeSmtpBase), mock.patch.object(
            n.smtplib, "SMTP_SSL", side_effect=AssertionError("SSL must not be used")
        ):
            n.SmtpSender(make_settings(SMTP_PORT="587")).send("s", "t", "<p>h</p>")
        server = FakeSmtpBase.instances[0]
        self.assertIsNone(server.init_args[3])
        self.assertEqual(server.init_args[:2], ("smtp.example.com", 587))
        self.assertIn(("starttls", True), server.calls)
        self.assertEqual(server.calls.count("ehlo"), 2)
        self.assertEqual(server.calls[-1], "quit")

    def test_auto_other_port_upgrades_when_supported(self):
        with mock.patch.object(n.smtplib, "SMTP", FakeSmtpBase), mock.patch.object(
            n.smtplib, "SMTP_SSL", side_effect=AssertionError("SSL must not be used")
        ):
            n.SmtpSender(make_settings(SMTP_PORT="2525")).send("s", "t", "<p>h</p>")
        self.assertIn(("starttls", True), FakeSmtpBase.instances[0].calls)

        FakeSmtpBase.instances = []
        FakeSmtpBase.supports_starttls = False
        with mock.patch.object(n.smtplib, "SMTP", FakeSmtpBase), mock.patch.object(
            n.smtplib, "SMTP_SSL", side_effect=AssertionError("SSL must not be used")
        ):
            n.SmtpSender(make_settings(SMTP_PORT="2525")).send("s", "t", "<p>h</p>")
        calls = FakeSmtpBase.instances[0].calls
        self.assertFalse(any(isinstance(c, tuple) and c[0] == "starttls" for c in calls))
        self.assertIn("has_extn:starttls", calls)

    def test_explicit_starttls_and_none(self):
        with mock.patch.object(n.smtplib, "SMTP", FakeSmtpBase), mock.patch.object(
            n.smtplib, "SMTP_SSL", side_effect=AssertionError("SSL must not be used")
        ):
            n.SmtpSender(make_settings(SMTP_SECURITY="starttls", SMTP_PORT="2525")).send("s", "t", "h")
        self.assertIn(("starttls", True), FakeSmtpBase.instances[0].calls)

        FakeSmtpBase.instances = []
        with mock.patch.object(n.smtplib, "SMTP", FakeSmtpBase), mock.patch.object(
            n.smtplib, "SMTP_SSL", side_effect=AssertionError("SSL must not be used")
        ):
            n.SmtpSender(make_settings(SMTP_SECURITY="none", SMTP_PORT="25")).send("s", "t", "h")
        calls = FakeSmtpBase.instances[0].calls
        self.assertFalse(any(isinstance(c, tuple) and c[0] == "starttls" for c in calls))
        self.assertIn(("login", "sender@example.com", "smtp-secret"), calls)

    def test_send_failure_quits_and_raises(self):
        FakeSmtpBase.fail_send = RuntimeError("smtp down")
        with mock.patch.object(n.smtplib, "SMTP_SSL", FakeSmtpBase), mock.patch.object(
            n.smtplib, "SMTP", side_effect=AssertionError("unexpected")
        ):
            with self.assertRaises(RuntimeError):
                n.SmtpSender(make_settings()).send("s", "t", "h")
        self.assertEqual(FakeSmtpBase.instances[0].calls[-1], "quit")

    def test_quit_failure_is_ignored(self):
        def bad_quit():
            raise OSError("socket already closed")

        class QuitFailSmtp(FakeSmtpBase):
            def quit(self):
                bad_quit()

        with mock.patch.object(n.smtplib, "SMTP_SSL", QuitFailSmtp), mock.patch.object(
            n.smtplib, "SMTP", side_effect=AssertionError("unexpected")
        ):
            n.SmtpSender(make_settings()).send("s", "t", "h")
        self.assertTrue(QuitFailSmtp.instances)

    def test_smtp_security_auto_context_is_not_none(self):
        with mock.patch.object(n.smtplib, "SMTP_SSL", FakeSmtpBase), mock.patch.object(
            n.smtplib, "SMTP", side_effect=AssertionError("unexpected")
        ):
            n.SmtpSender(make_settings(SMTP_SECURITY="ssl")).send("s", "t", "h")
        self.assertIsNotNone(FakeSmtpBase.instances[0].init_args[3])


def wait_until(predicate, timeout=3.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.logger = n.logging.getLogger(f"test.dispatcher.{self.id()}")

    def test_send_success_and_logs_do_not_leak_subject(self):
        sent = []
        d = n.MailDispatcher(
            lambda s, t, h: sent.append((s, t, h)), logger=self.logger
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            d.start()
            d.submit("[开单信号] 买入 600777 · 策略 CA1", "TEXT-SECRET 600777", "<p>x</p>", kind="单只信号")
            self.assertTrue(wait_until(lambda: len(sent) == 1))
            d.close(flush_seconds=0.5)
        self.assertEqual(sent[0][0], "[开单信号] 买入 600777 · 策略 CA1")
        log_text = "\n".join(cm.output)
        self.assertIn("单只信号", log_text)
        self.assertIn("已发送", log_text)
        self.assertNotIn("600777", log_text)
        self.assertNotIn("TEXT-SECRET", log_text)
        self.assertNotIn("买入", log_text)

    def test_initial_retries_then_success_and_redaction(self):
        calls = []

        def send(subject, text, html_body):
            calls.append(subject)
            if len(calls) <= 2:
                raise RuntimeError("temporary failure smtp-secret for to@example.com")

        redact = lambda value: str(value).replace("smtp-secret", "***").replace("to@example.com", "***")
        d = n.MailDispatcher(
            send, logger=self.logger, redact=redact,
            initial_attempts=3, initial_delays=(0.01, 0.01), pending_backoff=(5.0,),
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            d.start()
            d.submit("subject-secret", "t", "h", kind="测试邮件")
            self.assertTrue(wait_until(lambda: len(calls) == 3))
            d.close(flush_seconds=0.5)
        log_text = "\n".join(cm.output)
        self.assertIn("第 1/3 次", log_text)
        self.assertIn("第 2/3 次", log_text)
        self.assertIn("已发送", log_text)
        self.assertNotIn("smtp-secret", log_text)
        self.assertNotIn("to@example.com", log_text)
        self.assertIn("***", log_text)
        self.assertNotIn("subject-secret", log_text)

    def test_failed_mail_enters_pending_and_close_flushes(self):
        state = {"fail": True, "calls": 0, "sent": 0}

        def send(subject, text, html_body):
            state["calls"] += 1
            if state["fail"]:
                raise RuntimeError("smtp down")
            state["sent"] += 1

        d = n.MailDispatcher(
            send, logger=self.logger, initial_attempts=3, initial_delays=(0.0, 0.0),
            pending_backoff=(3600.0,), flush_seconds=1.0,
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            d.start()
            d.submit("s", "t", "h", kind="待重试")
            self.assertTrue(wait_until(lambda: any("后台重试" in line for line in cm.output)))
            self.assertEqual(state["calls"], 3)
            state["fail"] = False
            d.close(flush_seconds=1.0)
        self.assertEqual(state["sent"], 1)
        log_text = "\n".join(cm.output)
        self.assertIn("退出 flush", log_text)
        self.assertIn("发送成功", log_text)

    def test_pending_retry_succeeds_in_background(self):
        state = {"fail": True, "calls": 0, "sent": 0}

        def send(subject, text, html_body):
            state["calls"] += 1
            if state["fail"]:
                raise RuntimeError("down")
            state["sent"] += 1

        d = n.MailDispatcher(
            send, logger=self.logger, initial_attempts=2, initial_delays=(0.0, 0.0),
            pending_backoff=(0.05,), flush_seconds=0.5,
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            d.start()
            d.submit("s", "t", "h", kind="后台重试")
            self.assertTrue(wait_until(lambda: any("后台重试" in line for line in cm.output)))
            state["fail"] = False
            self.assertTrue(wait_until(lambda: state["sent"] == 1))
            d.close(flush_seconds=0.5)
        self.assertGreaterEqual(state["calls"], 3)
        self.assertIn("已发送", "\n".join(cm.output))

    def test_flush_deadline_drops_remaining(self):
        import time

        state = {"slow": False}

        def send(subject, text, html_body):
            if state["slow"]:
                time.sleep(0.2)
                raise RuntimeError("still down")
            raise RuntimeError("down")

        d = n.MailDispatcher(
            send, logger=self.logger, initial_attempts=1, initial_delays=(),
            pending_backoff=(3600.0,), flush_seconds=0.05,
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            d.start()
            d.submit("a", "t", "h", kind="待发A")
            d.submit("b", "t", "h", kind="待发B")
            self.assertTrue(
                wait_until(lambda: sum("后台重试" in line for line in cm.output) >= 2)
            )
            state["slow"] = True
            d.close(flush_seconds=0.05)
        log_text = "\n".join(cm.output)
        self.assertIn("仍有 1 封邮件未发送", log_text)
        self.assertIn("退出 flush", log_text)

    def test_close_without_items_and_submit_after_close(self):
        d = n.MailDispatcher(lambda s, t, h: None, logger=self.logger)
        d.start()
        d.close(flush_seconds=0.1)
        self.assertFalse(d._thread.is_alive())
        with self.assertRaises(RuntimeError):
            d.submit("s", "t", "h")
        d.close(flush_seconds=0.1)  # 幂等

    def test_channel_stagger_due_time_helper(self):
        clock = [100.0]
        d = n.MailDispatcher(
            lambda s, t, h: None,
            logger=self.logger,
            channel_stagger_seconds=2.0,
            clock=lambda: clock[0],
        )
        item_a = n.OutgoingMail(1, "k", "s", "t", "h", channel="chan-a")
        item_b = n.OutgoingMail(2, "k", "s", "t", "h", channel="chan-b")
        d._last_dispatch_channel = "chan-a"
        d._last_dispatch_at = 99.0
        self.assertEqual(d._due_at(item_a), 0.0)
        self.assertEqual(d._due_at(item_b), 101.0)
        item_b.next_attempt_at = 102.0
        self.assertEqual(d._due_at(item_b), 102.0)
        item_b.channel = ""
        self.assertEqual(d._due_at(item_b), 102.0)

        disabled = n.MailDispatcher(
            lambda s, t, h: None,
            logger=self.logger,
            channel_stagger_seconds=0.0,
            clock=lambda: clock[0],
        )
        disabled._last_dispatch_channel = "chan-a"
        disabled._last_dispatch_at = 99.0
        item_c = n.OutgoingMail(3, "k", "s", "t", "h", channel="chan-b")
        self.assertEqual(disabled._due_at(item_c), 0.0)

    def test_channel_stagger_delays_only_when_switching_channels(self):
        import time

        sent = []
        d = n.MailDispatcher(
            lambda s, t, h: sent.append((s, time.monotonic())),
            logger=self.logger,
            initial_attempts=1,
            channel_stagger_seconds=0.15,
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            d.start()
            d.submit("first", "t", "h", kind="测试", channel="chan-secret-a")
            self.assertTrue(wait_until(lambda: len(sent) == 1))
            d.submit("second", "t", "h", kind="测试", channel="chan-secret-b")
            self.assertTrue(wait_until(lambda: len(sent) == 2, timeout=2.0))
            d.close(flush_seconds=0.5)
        self.assertEqual([item[0] for item in sent], ["first", "second"])
        self.assertGreaterEqual(sent[1][1] - sent[0][1], 0.1)
        log_text = "\n".join(cm.output)
        self.assertNotIn("chan-secret-a", log_text)
        self.assertNotIn("chan-secret-b", log_text)


class RecordingNotifier:
    def __init__(self, fail=False):
        self.fail = fail
        self.mails = []
        self.closed = False

    def submit(self, subject, text, html_body, kind="提醒", channel=""):
        if self.fail:
            raise RuntimeError("notifier down smtp-secret to@example.com")
        self.mails.append((subject, text, html_body, kind, channel))

    def close(self):
        self.closed = True


class ProcessorTests(unittest.TestCase):
    def setUp(self):
        self.logger = n.logging.getLogger(f"test.processor.{self.id()}")
        self.clock = [100.0]

    def make_processor(self, settings, notifier):
        return n.SignalProcessor(
            settings, notifier, logger=self.logger,
            clock=lambda: self.clock[0], now_provider=lambda: FIXED_NOW,
        )

    def test_ignores_heartbeat_and_exit(self):
        notifier = RecordingNotifier()
        processor = self.make_processor(make_settings(), notifier)
        self.assertEqual(processor.handle_raw("xintiao"), "heartbeat")
        self.assertEqual(processor.handle_raw("exit"), "exit")
        self.assertEqual(notifier.mails, [])

    def test_dedupes_and_logs_without_signal_details(self):
        notifier = RecordingNotifier()
        processor = self.make_processor(make_settings(), notifier)
        single = json.dumps({"code": "600777", "strategy": "CA1", "type": 1, "price": 5.56})
        other = json.dumps({"code": "000001", "strategy": "CA3", "type": -1})
        with self.assertLogs(self.logger, level="INFO") as cm:
            self.assertEqual(processor.handle_raw(single), "single")
            self.assertEqual(processor.handle_raw(single), "duplicate")
            self.assertEqual(processor.handle_raw(other), "single")
            self.clock[0] += 3.01
            self.assertEqual(processor.handle_raw(single), "single")
        self.assertEqual(len(notifier.mails), 3)
        self.assertEqual(notifier.mails[0][3], "单只信号")
        self.assertIn("[开单信号] 买入 600777 · 策略 CA1 · 信号价 5.56", notifier.mails[0][0])
        log_text = "\n".join(cm.output)
        self.assertNotIn("600777", log_text)
        self.assertNotIn("000001", log_text)
        self.assertNotIn("CA1", log_text)
        self.assertNotIn("CA3", log_text)
        self.assertIn("重复", log_text)

    def test_batch_and_unknown_toggles(self):
        notifier = RecordingNotifier()
        settings = make_settings(NOTIFY_BATCH="0", NOTIFY_UNKNOWN="0")
        processor = self.make_processor(settings, notifier)
        batch = json.dumps([{"code": "600777", "strategy": "CA1", "type": 1}])
        self.assertEqual(processor.handle_raw(batch), "skipped")
        self.assertEqual(processor.handle_raw("hello"), "skipped")
        self.assertEqual(notifier.mails, [])

        notifier2 = RecordingNotifier()
        processor2 = self.make_processor(make_settings(), notifier2)
        self.assertEqual(processor2.handle_raw(batch), "batch")
        self.assertEqual(processor2.handle_raw("hello"), "unknown")
        self.assertEqual([m[3] for m in notifier2.mails], ["批量信号", "未识别消息"])
        self.assertEqual(notifier2.mails[0][0], "[开单信号] 批量信号 1 只（买入 1 / 卖出 0）")

    def test_notifier_failure_is_logged_redacted_and_returns_error(self):
        notifier = RecordingNotifier(fail=True)
        processor = self.make_processor(make_settings(), notifier)
        with self.assertLogs(self.logger, level="ERROR") as cm:
            outcome = processor.handle_raw(
                json.dumps({"code": "600777", "strategy": "CA1", "type": 1})
            )
        self.assertEqual(outcome, "error")
        log_text = "\n".join(cm.output)
        self.assertIn("***", log_text)
        self.assertNotIn("smtp-secret", log_text)
        self.assertNotIn("to@example.com", log_text)

    def test_channels_render_separately_and_dedupe_independently(self):
        notifier = RecordingNotifier()
        settings = make_settings(REDIS_CHANNEL_2="channel-two-secret")
        processor = self.make_processor(settings, notifier)
        single = json.dumps(
            {"code": "600777", "strategy": "CA1", "type": 1, "price": 5.56},
            ensure_ascii=False,
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            self.assertEqual(processor.handle_raw(single, "channel-secret"), "single")
            self.assertEqual(processor.handle_raw(single, "channel-two-secret"), "single")
            self.assertEqual(processor.handle_raw(single, "channel-secret"), "duplicate")
            self.assertEqual(processor.handle_raw("hello", "channel-two-secret"), "unknown")

        self.assertEqual([m[3] for m in notifier.mails], ["单只信号", "单只信号", "未识别消息"])
        self.assertEqual(
            [m[4] for m in notifier.mails],
            ["channel-secret", "channel-two-secret", "channel-two-secret"],
        )
        self.assertTrue(notifier.mails[0][0].startswith("[开单信号][channel-secret] 买入 600777"))
        self.assertTrue(
            notifier.mails[1][0].startswith("[开单信号][channel-two-secret] 买入 600777")
        )
        self.assertIn("来源频道: channel-secret", notifier.mails[0][1])
        self.assertNotIn("channel-two-secret", notifier.mails[0][1])
        self.assertIn("来源频道: channel-two-secret", notifier.mails[1][1])
        self.assertIn("来源频道", notifier.mails[1][2])
        self.assertIn(">channel-two-secret</code>", notifier.mails[1][2])
        self.assertIn("频道 channel-two-secret", notifier.mails[2][2])
        log_text = "\n".join(cm.output)
        for name in ("channel-secret", "channel-two-secret", "600777", "CA1"):
            self.assertNotIn(name, log_text)
        self.assertIn("频道2", log_text)
        self.assertIn("按频道独立去重", log_text)


class RenderingTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()

    def test_single_buy_email(self):
        data = {
            "code": "600777",
            "strategy": "CA1",
            "type": 1,
            "price": 5.56,
            "num": 3,
            "close": 5.4,
            "time": 1735689600000000,
        }
        subject, text, html_body = n.render_signal(
            self.settings, make_classification(data), FIXED_NOW
        )
        self.assertEqual(subject, "[开单信号] 买入 600777 · 策略 CA1 · 信号价 5.56")
        self.assertIn(n.IMPORTANT_NOTICE, text)
        self.assertIn("方向: 买入", text)
        self.assertIn("接收时间（北京时间）: 2026-01-05 09:31:02", text)
        self.assertIn("2025-01-01 08:00:00", text)
        self.assertIn("time: 1735689600000000", text)
        self.assertIn('"code": "600777"', text)
        self.assertIn(raw_marker := text.split("原始消息（未经格式化）:\n", 1)[1].split("\n\n--", 1)[0], text)
        self.assertTrue(raw_marker)
        self.assertNotIn(n.SINGLE_TYPE_NOTE, text)
        self.assertIn("<!DOCTYPE html>", html_body)
        self.assertIn("600777", html_body)
        self.assertIn("不是成交回报", html_body)
        self.assertIn("原始消息（格式化 JSON）", html_body)
        self.assertIn("2025-01-01 08:00:00", html_body)

    def test_single_sell_without_price_and_nonstandard_type_note(self):
        subject, text, _ = n.render_signal(
            self.settings,
            make_classification({"code": "000001", "strategy": "CA1", "type": -1}),
            FIXED_NOW,
        )
        self.assertEqual(subject, "[开单信号] 卖出 000001 · 策略 CA1")
        self.assertNotIn(n.SINGLE_TYPE_NOTE, text)

        subject, text, html_body = n.render_signal(
            self.settings,
            make_classification({"code": "000001", "strategy": "CA1", "type": 0}),
            FIXED_NOW,
        )
        self.assertEqual(subject, "[开单信号] 未指定(0) 000001 · 策略 CA1")
        self.assertIn(n.SINGLE_TYPE_NOTE, text)
        self.assertIn("原程序", html_body)

    def test_subject_sanitizes_newlines_and_is_bounded(self):
        data = {
            "code": "600777\nBcc: evil@example.com",
            "strategy": "S" * 300,
            "type": 1,
            "price": "5.56\r\nX-Test: 1",
        }
        subject, _, _ = n.render_signal(self.settings, make_classification(data), FIXED_NOW)
        self.assertNotIn("\n", subject)
        self.assertNotIn("\r", subject)
        self.assertLessEqual(len(subject), 220)
        self.assertTrue(subject.startswith("[开单信号] 买入 600777 Bcc: evil@example.com"))

    def test_html_escapes_dynamic_content(self):
        data = {
            "code": "<img src=x onerror=alert(1)>",
            "strategy": "<b>S</b>&",
            "type": 1,
            "note": "<script>alert('x')</script>",
        }
        subject, _, html_body = n.render_signal(self.settings, make_classification(data), FIXED_NOW)
        self.assertIn("买入", subject)
        self.assertNotIn("<img src=x", html_body)
        self.assertNotIn("<b>S</b>", html_body)
        self.assertNotIn("<script>alert", html_body)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html_body)
        self.assertIn("&lt;b&gt;S&lt;/b&gt;&amp;", html_body)
        self.assertIn("&lt;script&gt;alert(", html_body)

    def test_batch_email(self):
        data = [
            {"code": "600777", "strategy": "CA1", "type": 1, "price": 5.56},
            {"code": "000001", "strategy": "CA1", "type": -1, "price": 10.5},
            {"code": "300750", "strategy": "CA3", "type": 1},
        ]
        subject, text, html_body = n.render_signal(self.settings, make_classification(data), FIXED_NOW)
        self.assertEqual(subject, "[开单信号] 批量信号 3 只（买入 2 / 卖出 1）")
        self.assertIn("1. 买入 600777 · 策略 CA1 · 信号价 5.56", text)
        self.assertIn("2. 卖出 000001 · 策略 CA1 · 信号价 10.5", text)
        self.assertIn("3. 买入 300750 · 策略 CA3", text)
        self.assertIn(n.BATCH_TYPE_NOTE, text)
        self.assertIn(n.IMPORTANT_NOTICE, text)
        self.assertIn("批量信号 3 只（买入 2 / 卖出 1）", html_body)
        self.assertIn("300750", html_body)

    def test_batch_subject_counts_extra_categories(self):
        data = [
            {"code": "600777", "type": 1},
            {"code": "000001", "type": 0},
            {"code": "300750", "type": 9},
            {"code": "600000"},
        ]
        subject, text, _ = n.render_signal(self.settings, make_classification(data), FIXED_NOW)
        self.assertEqual(
            subject,
            "[开单信号] 批量信号 4 只（买入 1 / 卖出 0 / 待处理 1 / 其他 1 / 类型缺失 1）",
        )
        self.assertIn("1. 买入 600777", text)
        self.assertNotIn("策略 （空）", text)

    def test_unknown_email(self):
        raw = "a message that is not json <tag>"
        subject, text, html_body = n.render_signal(
            self.settings, n.parse_message(raw), FIXED_NOW
        )
        self.assertEqual(subject, "[开单信号] 未识别消息")
        self.assertIn("非 JSON 消息", text)
        self.assertIn(raw, text)
        self.assertIn("&lt;tag&gt;", html_body)
        self.assertNotIn("a message that is not json <tag>", html_body)

    def test_custom_prefix(self):
        settings = make_settings(MAIL_SUBJECT_PREFIX="[ALERT]")
        subject, _, _ = n.render_signal(settings, n.parse_message("oops"), FIXED_NOW)
        self.assertEqual(subject, "[ALERT] 未识别消息")

    def test_channel_label_and_escape_in_rendered_subjects_and_bodies(self):
        data = {"code": "600777", "strategy": "CA1", "type": 1, "price": 5.56}
        subject, text, html_body = n.render_signal(
            self.settings, make_classification(data), FIXED_NOW, channel="chan<A>"
        )
        self.assertEqual(subject, "[开单信号][chan<A>] 买入 600777 · 策略 CA1 · 信号价 5.56")
        self.assertIn("【原始开单信号提醒 · 频道 chan<A>】", text)
        self.assertIn("来源频道: chan<A>", text)
        self.assertIn("来源频道", html_body)
        self.assertIn(">chan&lt;A&gt;</code>", html_body)
        self.assertIn("原始开单信号提醒 · 频道 chan&lt;A&gt;", html_body)

        batch_subject, batch_text, batch_html = n.render_signal(
            self.settings,
            make_classification([{"code": "600777", "strategy": "CA1", "type": 1}]),
            FIXED_NOW,
            channel="chan<A>",
        )
        self.assertEqual(batch_subject, "[开单信号][chan<A>] 批量信号 1 只（买入 1 / 卖出 0）")
        self.assertIn("来源频道: chan<A>", batch_text)
        self.assertIn("来源频道：<strong>chan&lt;A&gt;</strong>", batch_html)

        unknown_subject, unknown_text, unknown_html = n.render_signal(
            self.settings, n.parse_message("oops"), FIXED_NOW, channel="chan<A>"
        )
        self.assertEqual(unknown_subject, "[开单信号][chan<A>] 未识别消息")
        self.assertIn("来源频道: chan<A>", unknown_text)
        self.assertIn("来源频道：<strong>chan&lt;A&gt;</strong>", unknown_html)

    def test_channel_name_cannot_inject_subject_headers(self):
        data = {"code": "600777", "strategy": "CA1", "type": 1}
        channel = "chan\nBcc: evil@example.com\r\n<script>"
        subject, text, html_body = n.render_signal(
            self.settings, make_classification(data), FIXED_NOW, channel=channel
        )
        self.assertNotIn("\n", subject)
        self.assertNotIn("\r", subject)
        self.assertTrue(subject.startswith("[开单信号][chan Bcc: evil@example.com <script>]"))
        self.assertNotIn(channel, text)
        self.assertNotIn("<script>", html_body)
        self.assertIn("&lt;script&gt;", html_body)

    def test_test_mail(self):
        subject, text, html_body = n.render_test_mail(self.settings, FIXED_NOW)
        self.assertEqual(subject, "[开单信号] 邮件通道测试")
        self.assertIn("不代表", text)
        self.assertIn("2026-01-05 09:31:02", text)
        self.assertIn("已配置监听频道: channel-secret", text)
        self.assertIn("邮件通道测试", html_body)

        two = make_settings(REDIS_CHANNEL_2="channel-two-secret")
        _, text2, html2 = n.render_test_mail(two, FIXED_NOW)
        self.assertIn("channel-secret、channel-two-secret", text2)
        self.assertIn("channel-secret、channel-two-secret", html2)

    def test_startup_mail(self):
        deadline = datetime(2026, 1, 5, 11, 35, tzinfo=n.BEIJING_TZ)
        subject, text, html_body = n.render_startup(
            self.settings, "上午窗口（北京时间 01-05 11:35 截止）", deadline, FIXED_NOW
        )
        self.assertEqual(subject, "[开单信号][channel-secret] 监听已启动")
        self.assertIn("监听频道: channel-secret", text)
        self.assertIn("上午窗口", text)
        self.assertIn("2026-01-05 11:35:00", text)
        self.assertIn("不代表已收到任何信号", text)
        self.assertIn("2026-01-05 11:35:00", html_body)

        two = make_settings(REDIS_CHANNEL_2="channel-two-secret")
        subject2, text2, html2 = n.render_startup(
            two, "上午窗口", deadline, FIXED_NOW
        )
        self.assertEqual(subject2, "[开单信号][channel-secret、channel-two-secret] 监听已启动")
        self.assertIn("channel-secret、channel-two-secret", text2)
        self.assertIn("channel-secret、channel-two-secret", html2)

    def test_redis_alert_redacts_secrets(self):
        error = (
            "connect failed redis-secret channel-secret smtp-secret "
            "sender@example.com to@example.com cc@example.com"
        )
        settings = make_settings(MAIL_CC="cc@example.com")
        subject, text, html_body = n.render_redis_alert(settings, 5, error, FIXED_NOW)
        self.assertEqual(subject, "[开单信号][channel-secret] 监听异常：Redex 订阅连续失败")
        self.assertIn("监听频道: channel-secret", text)
        self.assertIn("连续失败次数: 5", text)
        # 错误字段必须脱敏；频道名只在“监听频道”标签行显式出现一次
        error_line = next(line for line in text.splitlines() if line.startswith("最近一次错误:"))
        for secret in ("redis-secret", "channel-secret", "smtp-secret", "sender@example.com"):
            self.assertNotIn(secret, error_line)
        self.assertIn("***", error_line)
        self.assertIn("***", html_body)
        for secret in (
            "redis-secret", "smtp-secret",
            "sender@example.com", "to@example.com", "cc@example.com",
        ):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, html_body)

        two = make_settings(REDIS_CHANNEL_2="channel-two-secret")
        subject2, text2, html2 = n.render_redis_alert(two, 5, error, FIXED_NOW)
        self.assertEqual(
            subject2,
            "[开单信号][channel-secret、channel-two-secret] 监听异常：Redex 订阅连续失败",
        )
        self.assertIn("监听频道: channel-secret、channel-two-secret", text2)
        self.assertIn("channel-secret、channel-two-secret", html2)

    def test_run_failure_alert_is_ops_only_and_has_no_channel_names(self):
        run_url = "https://github.com/xsn0919/agu-thsredis/actions/runs/123456"
        subject, text, html_body = n.render_run_failure_alert(
            self.settings, "morning", FIXED_NOW, run_url=run_url
        )
        self.assertEqual(subject, "[开单信号] 自动运行失败告警（上午窗口）")
        self.assertIn(n.OPS_NOTICE, text)
        for body in (text, html_body):
            self.assertIn("不是成交回报", body)
            self.assertNotIn(n.IMPORTANT_NOTICE, body)
            self.assertNotIn("本邮件仅表示监听频道收到了", body)
            self.assertNotIn("channel-secret", body)
        self.assertIn("仅用于通知<strong>自动触发或运行异常</strong>", html_body)
        self.assertIn(run_url, text)
        self.assertIn(run_url, html_body)
        self.assertIn("自动运行失败告警", html_body)
        self.assertIn("cron-job.org 请求成功（HTTP 204）只代表", text)

        unknown_subject, unknown_text, _ = n.render_run_failure_alert(
            self.settings, "unknown", FIXED_NOW, run_url="javascript:alert(1)"
        )
        self.assertEqual(unknown_subject, "[开单信号] 自动运行失败告警（自动窗口，时段未识别）")
        self.assertIn("自动窗口（时段未识别）", unknown_text)
        self.assertNotIn("javascript:", unknown_text)

        bad_url = "https://example.com/run\nBcc: evil@example.com"
        _, bad_url_text, _ = n.render_run_failure_alert(
            self.settings, "afternoon", FIXED_NOW, run_url=bad_url
        )
        self.assertNotIn("Bcc:", bad_url_text)
        self.assertNotIn("evil@example.com", bad_url_text)

    def test_trigger_guard_alert_missing_before_and_after_deadline(self):
        before = datetime(2026, 1, 5, 8, 25, tzinfo=n.BEIJING_TZ)
        deadline = datetime(2026, 1, 5, 11, 35, tzinfo=n.BEIJING_TZ)
        subject, text, html_body = n.render_trigger_guard_alert(
            self.settings, "morning", reason=n.TRIGGER_GUARD_MISSING,
            now=before, deadline=deadline,
        )
        self.assertEqual(subject, "[开单信号] cron-job.org 主触发异常（上午窗口）")
        self.assertIn(n.OPS_NOTICE, text)
        for body in (text, html_body):
            self.assertNotIn(n.IMPORTANT_NOTICE, body)
            self.assertNotIn("本邮件仅表示监听频道收到了", body)
            self.assertNotIn("channel-secret", body)
        self.assertIn("仅用于通知<strong>自动触发或运行异常</strong>", html_body)
        self.assertIn("2026-01-05 11:35:00", text)
        self.assertIn("仍在运行期内", text)
        self.assertIn("Settings → Notification channels", text)
        self.assertIn("HEARTBEAT_MORNING_URL", text)

        after = datetime(2026, 1, 5, 13, 41, tzinfo=n.BEIJING_TZ)
        _, after_text, after_html = n.render_trigger_guard_alert(
            self.settings, "morning", reason=n.TRIGGER_GUARD_MISSING,
            now=after, deadline=deadline,
        )
        self.assertIn("已过", after_text)
        self.assertIn("无法再监听本窗口", after_text)
        self.assertIn("可能漏掉开单信号", after_html)

    def test_trigger_guard_alert_unhealthy_escapes_and_labels_window(self):
        now = datetime(2026, 1, 5, 12, 20, tzinfo=n.BEIJING_TZ)
        deadline = datetime(2026, 1, 5, 15, 5, tzinfo=n.BEIJING_TZ)
        subject, text, html_body = n.render_trigger_guard_alert(
            self.settings,
            "afternoon",
            reason=n.TRIGGER_GUARD_UNHEALTHY,
            observed_status="completed/failure<script>（当日同窗口相关运行共 1 条）",
            now=now,
            deadline=deadline,
        )
        self.assertEqual(subject, "[开单信号] cron-job.org 触发的运行异常（下午窗口）")
        self.assertIn("completed/failure", text)
        self.assertIn("相关运行共 1 条", text)
        self.assertIn("&lt;script&gt;", html_body)
        self.assertNotIn("<script>", html_body)
        self.assertIn("cron-job.org 触发的运行异常", html_body)
        self.assertIn("仍在运行期内", text)
        self.assertNotIn("channel-secret", text + html_body)


if __name__ == "__main__":
    unittest.main()
