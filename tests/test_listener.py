import io
import json
import logging
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import redis

import notify_listener as n

FIXED_NOW = datetime(2026, 1, 5, 9, 31, 2, tzinfo=n.BEIJING_TZ)
REPO_ROOT = Path(__file__).resolve().parents[1]


def make_env(**overrides):
    env = {
        "REDIS_PASSWORD": "redis-secret",
        "REDIS_CHANNEL": "channel-secret",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_USER": "sender@example.com",
        "SMTP_PASS": "smtp-secret",
        "MAIL_TO": "to@example.com",
    }
    env.update(overrides)
    return env


def make_settings(**overrides):
    return n.load_settings(make_env(**overrides))


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)


class RecordingNotifier:
    def __init__(self):
        self.mails = []
        self.closed = False

    def submit(self, subject, text, html_body, kind="提醒", channel=""):
        self.mails.append((subject, text, html_body, kind, channel))

    def close(self):
        self.closed = True


class FakePubSub:
    def __init__(self, client):
        self.client = client
        self.closed = False
        self.ack_done = False
        self.channel = None
        self.channels = []
        self._pending_acks = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def subscribe(self, *channels):
        self.channels = list(channels)
        self.channel = self.channels[0] if self.channels else None
        self._pending_acks = list(channels)
        self.ack_done = False
        self.client.subscribed.extend(channels)

    def get_message(self, timeout=0.0):
        mode = self.client.ack_mode
        if not self.ack_done and self._pending_acks:
            self.ack_done = True
            if mode == "wrong":
                return {"type": "message", "channel": "wrong", "data": "x"}
            if mode == "partial":
                return {"type": "subscribe", "channel": self._pending_acks.pop(0), "data": 1}
            if mode == "none":
                self.client.clock.now += timeout
                return None
            return {"type": "subscribe", "channel": self._pending_acks.pop(0), "data": 1}
        if self._pending_acks and mode == "normal":
            return {"type": "subscribe", "channel": self._pending_acks.pop(0), "data": 1}
        if not self.client.script:
            self.client.clock.now += timeout
            return None
        action = self.client.script.pop(0)
        kind = action[0]
        if kind == "msg":
            if len(action) == 3:
                channel, data = action[1], action[2]
            else:
                channel, data = self.channel, action[1]
            return {"type": "message", "channel": channel, "data": data}
        if kind == "pong":
            return {"type": "pong", "channel": None, "data": ""}
        if kind == "none":
            self.client.clock.now += timeout
            return None
        if kind == "advance":
            self.client.clock.now += action[1]
            return None
        if kind == "unsubscribe":
            return {"type": "unsubscribe", "channel": self.channel, "data": 0}
        if kind == "raise":
            raise action[1]
        raise AssertionError(f"unknown fake action: {action!r}")

    def ping(self):
        self.client.ping_times.append(self.client.clock.now)

    def close(self):
        self.closed = True


class FakeRedisClient:
    def __init__(self, clock, script=None, ack_mode="normal", fail_enter=None):
        self.clock = clock
        self.script = list(script or [])
        self.ack_mode = ack_mode
        self.fail_enter = fail_enter
        self.subscribed = []
        self.ping_times = []
        self.pubsub_obj = None
        self.closed = False

    def __enter__(self):
        if self.fail_enter is not None:
            raise self.fail_enter
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def pubsub(self):
        self.pubsub_obj = FakePubSub(self)
        return self.pubsub_obj


class FakeFactory:
    def __init__(self, clients):
        self.clients = list(clients)
        self.created = 0

    def __call__(self):
        client = self.clients[min(self.created, len(self.clients) - 1)]
        self.created += 1
        return client


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger(f"test.listener.{self.id()}")
        self.clock = FakeClock(1000.0)

    def make_listener(self, settings, factory, notifier, **overrides):
        params = {
            "idle_seconds": 5.0,
            "io_timeout": 2.0,
            "receive_timeout": 1.0,
            "max_backoff": 30.0,
            "stable_seconds": 30.0,
            "status_interval": 60.0,
            "alert_tracker": n.RedisAlertTracker(
                settings.redis_alert_after, cooldown=100.0, clock=self.clock
            ),
        }
        params.update(overrides)
        processor = n.SignalProcessor(
            settings,
            notifier,
            logger=self.logger,
            clock=self.clock,
            now_provider=lambda: FIXED_NOW,
        )
        return n.SignalListener(
            settings,
            redis_factory=factory,
            processor=processor,
            notifier=notifier,
            logger=self.logger,
            clock=self.clock,
            sleep=self.clock.sleep,
            now_provider=lambda: FIXED_NOW,
            **params,
        )

    def test_subscribe_receive_ignore_and_dedupe(self):
        settings = make_settings()
        notifier = RecordingNotifier()
        single = json.dumps(
            {"code": "600777", "strategy": "CA1", "type": 1, "price": 5.56},
            ensure_ascii=False,
        )
        batch = json.dumps(
            [
                {"code": "600777", "strategy": "CA1", "type": 1},
                {"code": "000001", "strategy": "CA1", "type": -1},
            ]
        )
        client = FakeRedisClient(
            self.clock,
            script=[
                ("msg", "xintiao"),
                ("msg", single),
                ("msg", "exit"),
                ("msg", batch),
                ("msg", single),
                ("msg", "xintiao"),
            ],
        )
        factory = FakeFactory([client])
        listener = self.make_listener(settings, factory, notifier, status_interval=3.0)
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(4.5)

        self.assertEqual(stats.heartbeats, 2)
        self.assertEqual(stats.single, 1)
        self.assertEqual(stats.batch, 1)
        self.assertEqual(stats.unknown, 0)
        self.assertEqual(stats.duplicates, 1)
        self.assertEqual(stats.exits, 1)
        self.assertEqual(stats.errors, 0)
        self.assertEqual([m[3] for m in notifier.mails], ["单只信号", "批量信号"])
        self.assertEqual(client.subscribed, ["channel-secret"])
        self.assertEqual(factory.created, 1)
        self.assertTrue(client.closed)
        self.assertTrue(client.pubsub_obj.closed)
        self.assertEqual(client.ping_times, [])
        self.assertAlmostEqual(self.clock.now, 1005.0)

        log_text = "\n".join(cm.output)
        self.assertIn("已连接 Redex 并订阅频道", log_text)
        self.assertIn("监听中", log_text)
        for secret in ("600777", "000001", "CA1", "channel-secret", "redis-secret"):
            self.assertNotIn(secret, log_text)

    def test_ping_pong_then_timeout_reconnect(self):
        settings = make_settings(REDIS_ALERT_AFTER="5")
        notifier = RecordingNotifier()
        client1 = FakeRedisClient(
            self.clock,
            script=[
                ("none",),
                ("none",),
                ("none",),
                ("pong",),
                ("none",),
                ("none",),
                ("none",),
                ("none",),
                ("none",),
            ],
        )
        client2 = FakeRedisClient(self.clock, script=[("msg", "xintiao")])
        factory = FakeFactory([client1, client2])
        listener = self.make_listener(
            settings, factory, notifier,
            idle_seconds=3.0, io_timeout=2.0, receive_timeout=1.0,
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(12.0)

        # t=1003 第一次 PING → PONG 回应；t=1006 第二次 PING → 5 秒内无响应 → 重连
        self.assertEqual(client1.ping_times, [1003.0, 1006.0])
        self.assertEqual(factory.created, 2)
        self.assertEqual(self.clock.sleeps, [1.0])
        self.assertTrue(client1.closed)
        self.assertTrue(client1.pubsub_obj.closed)
        self.assertTrue(client2.closed)
        self.assertEqual(client2.ping_times, [])
        self.assertEqual(stats.heartbeats, 1)
        self.assertEqual(notifier.mails, [])
        log_text = "\n".join(cm.output)
        self.assertIn("连续第 1 次", log_text)
        self.assertIn("PING 无响应", log_text)
        self.assertIn("已恢复", log_text)

    def test_redis_failure_alert_redacted_and_throttled(self):
        settings = make_settings(REDIS_ALERT_AFTER="2")
        notifier = RecordingNotifier()
        error = redis.ConnectionError(
            "connect failed redis-secret channel-secret sender@example.com to@example.com"
        )
        fail_client = FakeRedisClient(self.clock, fail_enter=error)
        factory = FakeFactory([fail_client])
        listener = self.make_listener(
            settings, factory, notifier, max_backoff=3.0,
            alert_tracker=n.RedisAlertTracker(2, cooldown=100.0, clock=self.clock),
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(10.0)

        self.assertEqual(factory.created, 5)
        self.assertEqual(self.clock.sleeps, [1.0, 2.0, 3.0, 3.0, 1.0])
        self.assertEqual(stats.heartbeats, 0)
        self.assertEqual(len(notifier.mails), 1)
        subject, text, html_body, kind, channel = notifier.mails[0]
        self.assertEqual(kind, "Redis 告警")
        self.assertEqual(subject, "[开单信号][channel-secret] 监听异常：Redex 订阅连续失败")
        self.assertEqual(channel, "")
        self.assertIn("监听频道: channel-secret", text)
        self.assertIn("连续失败次数: 2", text)
        error_line = next(line for line in text.splitlines() if line.startswith("最近一次错误:"))
        for secret in (
            "redis-secret", "channel-secret", "sender@example.com", "to@example.com"
        ):
            self.assertNotIn(secret, error_line)
        self.assertIn("***", error_line)
        self.assertIn("***", html_body)
        self.assertNotIn("redis-secret", text)
        self.assertNotIn("redis-secret", html_body)
        self.assertNotIn("sender@example.com", text)
        self.assertNotIn("to@example.com", html_body)
        log_text = "\n".join(cm.output)
        self.assertIn("连续第 5 次", log_text)
        self.assertIn("***", log_text)
        for secret in ("redis-secret", "channel-secret", "sender@example.com", "to@example.com"):
            self.assertNotIn(secret, log_text)

    def test_two_channel_subscription_route_logs_and_alert(self):
        settings = make_settings(
            REDIS_CHANNEL="chan-a",
            REDIS_CHANNEL_2="chan-b",
            DEDUPE_SECONDS="10",
            REDIS_ALERT_AFTER="2",
        )
        notifier = RecordingNotifier()
        single = json.dumps(
            {"code": "600777", "strategy": "CA1", "type": 1, "price": 5.56},
            ensure_ascii=False,
        )
        client = FakeRedisClient(
            self.clock,
            script=[
                ("msg", "chan-a", single),
                ("msg", "chan-b", single),
                ("msg", "chan-a", single),
                ("msg", "chan-b", "xintiao"),
                ("msg", "not-subscribed", "hello"),
                ("msg", "chan-b", "exit"),
            ],
        )
        factory = FakeFactory([client])
        listener = self.make_listener(settings, factory, notifier, status_interval=1.0)
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(5.0)

        self.assertEqual(client.subscribed, ["chan-a", "chan-b"])
        self.assertEqual(factory.created, 1)
        self.assertEqual(stats.single, 2)
        self.assertEqual(stats.duplicates, 1)
        self.assertEqual(stats.heartbeats, 1)
        self.assertEqual(stats.skipped, 1)
        self.assertEqual(stats.exits, 1)
        self.assertEqual(stats.errors, 0)
        self.assertEqual(stats.channel_stats(1).single, 1)
        self.assertEqual(stats.channel_stats(1).duplicates, 1)
        self.assertEqual(stats.channel_stats(1).heartbeats, 0)
        self.assertEqual(stats.channel_stats(2).single, 1)
        self.assertEqual(stats.channel_stats(2).heartbeats, 1)
        self.assertEqual(stats.channel_stats(2).exits, 1)
        self.assertEqual(stats.channel_stats(2).skipped, 0)
        self.assertEqual([m[3] for m in notifier.mails], ["单只信号", "单只信号"])
        self.assertEqual([m[4] for m in notifier.mails], ["chan-a", "chan-b"])
        self.assertTrue(notifier.mails[0][0].startswith("[开单信号][chan-a] 买入 600777"))
        self.assertTrue(notifier.mails[1][0].startswith("[开单信号][chan-b] 买入 600777"))
        self.assertIn("来源频道: chan-a", notifier.mails[0][1])
        self.assertNotIn("chan-b", notifier.mails[0][1])
        self.assertIn("来源频道: chan-b", notifier.mails[1][1])
        self.assertIn(">chan-a</code>", notifier.mails[0][2])
        self.assertIn(">chan-b</code>", notifier.mails[1][2])

        log_text = "\n".join(cm.output)
        self.assertIn("已连接 Redex 并订阅频道", log_text)
        self.assertIn("共 2 个", log_text)
        self.assertIn("频道1", log_text)
        self.assertIn("频道2", log_text)
        self.assertIn("未订阅频道", log_text)
        for secret in ("chan-a", "chan-b", "redis-secret", "600777", "CA1"):
            self.assertNotIn(secret, log_text)

        # 两个频道共用同一条 Redis 连接；连接失败告警里带上两个频道名，错误字段仍脱敏
        fail_client = FakeRedisClient(
            self.clock,
            fail_enter=redis.ConnectionError("connect failed chan-a chan-b redis-secret"),
        )
        fail_factory = FakeFactory([fail_client])
        alert_notifier = RecordingNotifier()
        alert_listener = self.make_listener(
            settings,
            fail_factory,
            alert_notifier,
            max_backoff=1.0,
            alert_tracker=n.RedisAlertTracker(2, cooldown=100.0, clock=self.clock),
        )
        with self.assertLogs(self.logger, level="INFO") as alert_logs:
            alert_stats = alert_listener.run(4.0)
        self.assertEqual(alert_stats.single, 0)
        self.assertEqual(len(alert_notifier.mails), 1)
        subject, text, html_body, kind, channel = alert_notifier.mails[0]
        self.assertEqual(kind, "Redis 告警")
        self.assertEqual(channel, "")
        self.assertEqual(
            subject, "[开单信号][chan-a、chan-b] 监听异常：Redex 订阅连续失败"
        )
        self.assertIn("监听频道: chan-a、chan-b", text)
        error_line = next(line for line in text.splitlines() if line.startswith("最近一次错误:"))
        self.assertNotIn("chan-a", error_line)
        self.assertNotIn("chan-b", error_line)
        self.assertNotIn("redis-secret", error_line)
        self.assertIn("***", error_line)
        self.assertIn("chan-a、chan-b", html_body)
        alert_log_text = "\n".join(alert_logs.output)
        for secret in ("chan-a", "chan-b", "redis-secret"):
            self.assertNotIn(secret, alert_log_text)

    def test_partial_subscribe_ack_triggers_reconnect(self):
        settings = make_settings(REDIS_CHANNEL="chan-a", REDIS_CHANNEL_2="chan-b", REDIS_ALERT_AFTER="0")
        notifier = RecordingNotifier()
        partial = FakeRedisClient(self.clock, ack_mode="partial")
        good = FakeRedisClient(self.clock, script=[("msg", "chan-b", "xintiao")])
        factory = FakeFactory([partial, good])
        listener = self.make_listener(
            settings, factory, notifier, io_timeout=2.0, receive_timeout=1.0, idle_seconds=10.0
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(8.0)
        self.assertEqual(factory.created, 2)
        self.assertEqual(partial.subscribed, ["chan-a", "chan-b"])
        self.assertTrue(partial.closed)
        self.assertTrue(partial.pubsub_obj.closed)
        self.assertEqual(stats.heartbeats, 1)
        self.assertEqual(stats.channel_stats(2).heartbeats, 1)
        self.assertEqual(notifier.mails, [])
        log_text = "\n".join(cm.output)
        self.assertIn("未收到频道订阅确认", log_text)
        self.assertIn("已恢复", log_text)
        self.assertEqual(self.clock.sleeps, [1.0])
        for secret in ("chan-a", "chan-b"):
            self.assertNotIn(secret, log_text)

    def test_unstable_flapping_connections_trigger_alert(self):
        settings = make_settings(REDIS_ALERT_AFTER="2")
        notifier = RecordingNotifier()
        flaky1 = FakeRedisClient(
            self.clock, script=[("raise", redis.ConnectionError("drop-1"))]
        )
        flaky2 = FakeRedisClient(
            self.clock, script=[("raise", redis.ConnectionError("drop-2"))]
        )
        good = FakeRedisClient(self.clock, script=[("msg", "xintiao")])
        factory = FakeFactory([flaky1, flaky2, good])
        listener = self.make_listener(
            settings, factory, notifier, stable_seconds=30.0, idle_seconds=10.0
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(10.0)

        # 两次都在订阅成功后 30 秒内断开：属于连续失败，第 2 次触发告警
        self.assertEqual(factory.created, 3)
        self.assertEqual(stats.heartbeats, 1)
        self.assertEqual(len(notifier.mails), 1)
        self.assertEqual(notifier.mails[0][3], "Redis 告警")
        self.assertIn("连续失败次数: 2", notifier.mails[0][1])
        log_text = "\n".join(cm.output)
        self.assertIn("连续第 2 次", log_text)
        self.assertIn("已恢复", log_text)

    def test_stable_connection_resets_failure_streak(self):
        settings = make_settings(REDIS_ALERT_AFTER="2")
        notifier = RecordingNotifier()
        fail_enter = FakeRedisClient(
            self.clock, fail_enter=redis.ConnectionError("first failure")
        )
        stable_then_drop = FakeRedisClient(
            self.clock,
            script=[("none",)] * 30 + [("raise", redis.ConnectionError("drop after stable"))],
        )
        good = FakeRedisClient(self.clock, script=[("msg", "xintiao")])
        factory = FakeFactory([fail_enter, stable_then_drop, good])
        listener = self.make_listener(
            settings, factory, notifier, stable_seconds=30.0,
            idle_seconds=100.0, receive_timeout=1.0,
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(40.0)

        # 第一次失败 → 第二次连接稳定 30 秒后断开，计数清零，重新从第 1 次算起
        self.assertEqual(factory.created, 3)
        self.assertEqual(stats.heartbeats, 1)
        self.assertEqual(notifier.mails, [])
        log_text = "\n".join(cm.output)
        self.assertEqual(log_text.count("连续第 1 次"), 2)
        self.assertNotIn("连续第 2 次", log_text)

    def test_bad_subscribe_ack_triggers_reconnect(self):
        settings = make_settings(REDIS_ALERT_AFTER="0")
        notifier = RecordingNotifier()
        bad = FakeRedisClient(self.clock, ack_mode="wrong")
        good = FakeRedisClient(self.clock, script=[("msg", "xintiao")])
        factory = FakeFactory([bad, good])
        listener = self.make_listener(
            settings, factory, notifier, io_timeout=2.0, receive_timeout=1.0, idle_seconds=10.0
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(8.0)

        self.assertEqual(factory.created, 2)
        self.assertTrue(bad.closed)
        self.assertTrue(bad.pubsub_obj.closed)
        self.assertTrue(good.closed)
        self.assertEqual(stats.heartbeats, 1)
        self.assertEqual(notifier.mails, [])
        self.assertEqual(self.clock.sleeps, [1.0])
        log_text = "\n".join(cm.output)
        self.assertIn("未收到频道订阅确认", log_text)
        self.assertIn("已恢复", log_text)

    def test_unsubscribe_message_triggers_reconnect(self):
        settings = make_settings(REDIS_ALERT_AFTER="0")
        notifier = RecordingNotifier()
        first = FakeRedisClient(self.clock, script=[("unsubscribe",)])
        second = FakeRedisClient(self.clock, script=[("msg", "xintiao")])
        factory = FakeFactory([first, second])
        listener = self.make_listener(settings, factory, notifier)
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(6.0)
        self.assertEqual(factory.created, 2)
        self.assertEqual(stats.heartbeats, 1)
        self.assertIn("订阅已被取消", "\n".join(cm.output))

    def test_on_subscribed_callback_once_and_error_does_not_stop_listener(self):
        settings = make_settings()
        notifier = RecordingNotifier()
        client = FakeRedisClient(self.clock, script=[("msg", "xintiao")])
        factory = FakeFactory([client])
        calls = []

        def callback():
            calls.append(self.clock.now)
            raise RuntimeError("heartbeat failed channel-secret redis-secret")

        listener = self.make_listener(
            settings, factory, notifier, on_subscribed=callback
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(2.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(stats.heartbeats, 1)
        self.assertEqual(stats.errors, 0)
        log_text = "\n".join(cm.output)
        self.assertIn("订阅成功回调执行失败", log_text)
        self.assertIn("***", log_text)
        for secret in ("channel-secret", "redis-secret"):
            self.assertNotIn(secret, log_text)

    def test_on_subscribed_callback_waits_for_full_ack_and_only_once(self):
        settings = make_settings(REDIS_CHANNEL="chan-a", REDIS_CHANNEL_2="chan-b", REDIS_ALERT_AFTER="0")
        notifier = RecordingNotifier()
        partial = FakeRedisClient(self.clock, ack_mode="partial")
        good = FakeRedisClient(self.clock, script=[("msg", "xintiao")])
        factory = FakeFactory([partial, good])
        calls = []
        listener = self.make_listener(
            settings, factory, notifier, on_subscribed=lambda: calls.append(self.clock.now),
            io_timeout=2.0, receive_timeout=1.0, idle_seconds=10.0,
        )
        with self.assertLogs(self.logger, level="INFO") as cm:
            stats = listener.run(8.0)
        self.assertEqual(factory.created, 2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(stats.heartbeats, 1)
        self.assertIn("未收到频道订阅确认", "\n".join(cm.output))

    def test_ping_heartbeat_success_failure_and_redaction(self):
        class FakeResponse:
            def __init__(self, status):
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class FakeOpener:
            def __init__(self, result):
                self.result = result
                self.calls = []

            def __call__(self, request, timeout=0):
                self.calls.append((request, timeout))
                if isinstance(self.result, Exception):
                    raise self.result
                return FakeResponse(self.result)

        settings = make_settings(
            HEARTBEAT_MORNING_URL="https://hc-ping.com/11111111-2222-3333-4444-555555555555"
        )
        url = settings.heartbeat_url_for_window("morning")
        opener = FakeOpener(200)
        with self.assertLogs(self.logger, level="INFO") as cm:
            ok = n.ping_heartbeat(
                url, "morning", logger=self.logger, redact=settings.redact, opener=opener
            )
        self.assertTrue(ok)
        self.assertEqual(len(opener.calls), 1)
        request, timeout = opener.calls[0]
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(timeout, n.HEARTBEAT_TIMEOUT)
        success_log = "\n".join(cm.output)
        self.assertIn("心跳已上报", success_log)
        self.assertNotIn("hc-ping.com", success_log)
        self.assertNotIn("11111111-2222-3333-4444-555555555555", success_log)

        leaky_error = RuntimeError(f"boom {url} 11111111-2222-3333-4444-555555555555")
        with self.assertLogs(self.logger, level="WARNING") as cm:
            ok = n.ping_heartbeat(
                url, "morning", logger=self.logger, redact=settings.redact,
                opener=FakeOpener(leaky_error),
            )
        self.assertFalse(ok)
        failure_log = "\n".join(cm.output)
        self.assertIn("心跳发送失败", failure_log)
        self.assertIn("***", failure_log)
        self.assertNotIn("hc-ping.com", failure_log)
        self.assertNotIn("11111111-2222-3333-4444-555555555555", failure_log)

        with self.assertLogs(self.logger, level="WARNING") as cm:
            ok = n.ping_heartbeat(
                url, "morning", logger=self.logger, redact=settings.redact,
                opener=FakeOpener(503),
            )
        self.assertFalse(ok)
        self.assertIn("HTTP 503", "\n".join(cm.output))
        self.assertFalse(
            n.ping_heartbeat(
                "", "morning", logger=self.logger, redact=settings.redact,
                opener=FakeOpener(200),
            )
        )

    def test_zero_duration_does_not_connect(self):
        settings = make_settings()
        notifier = RecordingNotifier()
        factory = mock.Mock()
        listener = self.make_listener(settings, factory, notifier)
        stats = listener.run(0.0)
        self.assertEqual(
            (stats.heartbeats, stats.single, stats.batch, stats.unknown, stats.errors),
            (0, 0, 0, 0, 0),
        )
        factory.assert_not_called()


class WindowAndCliTests(unittest.TestCase):
    def test_window_deadlines(self):
        morning_now = datetime(2026, 1, 5, 9, 10, tzinfo=n.BEIJING_TZ)
        morning = n.window_deadline(morning_now, "morning")
        self.assertEqual(morning, datetime(2026, 1, 5, 11, 35, tzinfo=n.BEIJING_TZ))
        self.assertEqual((morning - morning_now).total_seconds(), 145 * 60)

        noon = datetime(2026, 1, 5, 12, 0, tzinfo=n.BEIJING_TZ)
        self.assertEqual(
            n.window_deadline(noon, "afternoon"),
            datetime(2026, 1, 5, 15, 5, tzinfo=n.BEIJING_TZ),
        )
        self.assertLess((n.window_deadline(noon, "morning") - noon).total_seconds(), 0)

        # UTC 时间输入也必须按北京时间计算
        utc_now = datetime(2026, 1, 5, 4, 55, tzinfo=timezone.utc)  # 北京 12:55
        self.assertEqual(
            n.window_deadline(utc_now, "afternoon"),
            datetime(2026, 1, 5, 15, 5, tzinfo=n.BEIJING_TZ),
        )

    def test_parse_args(self):
        args = n.parse_args(["--window", "morning"])
        self.assertEqual(args.window, "morning")
        self.assertFalse(args.dry_run)

        args = n.parse_args(["--minutes", "180", "--dry-run", "--announce"])
        self.assertEqual(args.minutes, 180)
        self.assertTrue(args.dry_run)
        self.assertTrue(args.announce)

        args = n.parse_args(["--test-mail", "--dry-run"])
        self.assertTrue(args.test_mail)
        self.assertTrue(args.dry_run)

        args = n.parse_args(["--failure-alert", "morning", "--dry-run"])
        self.assertEqual(args.failure_alert, "morning")
        self.assertTrue(args.dry_run)

        bad_cases = [
            [],
            ["--minutes", "0"],
            ["--minutes", "181"],
            ["--minutes", "abc"],
            ["--window", "evening"],
            ["--window", "morning", "--minutes", "5"],
            ["--test-mail", "--minutes", "5"],
            ["--test-mail", "--announce"],
            ["--failure-alert", "evening"],
            ["--failure-alert", "morning", "--window", "morning"],
            ["--failure-alert", "morning", "--test-mail"],
            ["--failure-alert", "morning", "--announce"],
        ]
        for argv in bad_cases:
            with self.subTest(argv=argv):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    n.parse_args(argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_expired_window_exits_zero_without_connecting(self):
        env = make_env()
        old_handlers = logging.root.handlers[:]
        old_level = logging.root.level
        out = io.StringIO()
        try:
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                n, "beijing_now", return_value=datetime(2026, 1, 5, 12, 0, tzinfo=n.BEIJING_TZ)
            ), mock.patch.object(n, "SignalListener") as listener_cls, redirect_stdout(out):
                code = n.main(["--window", "morning"])
            self.assertEqual(code, 0)
            listener_cls.assert_not_called()
            self.assertIn("已过，本次不启动监听", out.getvalue())
        finally:
            logging.root.handlers[:] = old_handlers
            logging.root.setLevel(old_level)

    def test_cli_test_mail_dry_run_subprocess(self):
        config_keys = {
            "REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD", "REDIS_CHANNEL",
            "REDIS_CHANNEL_2", "HEARTBEAT_MORNING_URL", "HEARTBEAT_AFTERNOON_URL",
            "SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY",
            "SMTP_USER", "SMTP_PASS", "MAIL_FROM", "MAIL_TO", "MAIL_CC",
            "MAIL_SUBJECT_PREFIX", "NOTIFY_BATCH", "NOTIFY_UNKNOWN",
            "NOTIFY_STARTUP", "DEDUPE_SECONDS", "REDIS_ALERT_AFTER",
            "CHANNEL_STAGGER_SECONDS",
        }
        env = {k: v for k, v in os.environ.items() if k not in config_keys}
        env["PYTHONIOENCODING"] = "utf-8"
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "notify_listener.py"), "--test-mail", "--dry-run"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DRY-RUN EMAIL BEGIN", result.stdout)
        self.assertIn("[开单信号] 邮件通道测试", result.stdout)
        self.assertIn("不代表", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_cli_failure_alert_dry_run_subprocess(self):
        config_keys = {
            "REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD", "REDIS_CHANNEL",
            "REDIS_CHANNEL_2", "HEARTBEAT_MORNING_URL", "HEARTBEAT_AFTERNOON_URL",
            "SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY",
            "SMTP_USER", "SMTP_PASS", "MAIL_FROM", "MAIL_TO", "MAIL_CC",
            "MAIL_SUBJECT_PREFIX", "NOTIFY_BATCH", "NOTIFY_UNKNOWN",
            "NOTIFY_STARTUP", "DEDUPE_SECONDS", "REDIS_ALERT_AFTER",
            "CHANNEL_STAGGER_SECONDS", "RUN_URL",
        }
        env = {k: v for k, v in os.environ.items() if k not in config_keys}
        env["PYTHONIOENCODING"] = "utf-8"
        env["RUN_URL"] = "https://github.com/xsn0919/agu-thsredis/actions/runs/999"
        for window, expected in (
            ("morning", "自动运行失败告警（上午窗口）"),
            ("afternoon", "自动运行失败告警（下午窗口）"),
            ("unknown", "自动运行失败告警（自动窗口，时段未识别）"),
        ):
            with self.subTest(window=window):
                result = subprocess.run(
                    [
                        sys.executable, str(REPO_ROOT / "notify_listener.py"),
                        "--failure-alert", window, "--dry-run",
                    ],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("DRY-RUN EMAIL BEGIN", result.stdout)
                self.assertIn(f"[开单信号] {expected}", result.stdout)
                self.assertIn("仅用于通知自动触发或运行异常", result.stdout)
                self.assertIn("不是成交回报", result.stdout)
                self.assertNotIn("本邮件仅表示监听频道收到了原始开单信号", result.stdout)
                self.assertIn(env["RUN_URL"], result.stdout)
                self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
