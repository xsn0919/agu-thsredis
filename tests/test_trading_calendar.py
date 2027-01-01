import io
import json
import logging
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

import notify_listener as n
import trading_calendar as tc

BEIJING = timezone(timedelta(hours=8))


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


class RoutingOpener:
    def __init__(self, routes):
        self.routes = routes
        self.urls = []

    def __call__(self, request, timeout=0):
        url = request.full_url
        self.urls.append(url)
        for key, value in self.routes.items():
            if key in url:
                if isinstance(value, BaseException):
                    raise value
                return FakeResponse(value)
        raise AssertionError(f"unexpected url: {url}")


def szse_payload(date_str: str, flag: str) -> bytes:
    return json.dumps(
        {"data": [{"jyrq": date_str, "jybz": flag, "zrxh": 1}]},
        ensure_ascii=False,
    ).encode("utf-8")


def tencent_payload(timestamp: str) -> bytes:
    parts = ["0"] * 38
    parts[30] = timestamp
    text = 'v_sh000300="' + "~".join(parts) + '";'
    return text.encode("latin-1")


def never_called(request, timeout=0):
    raise AssertionError(f"network should not be called: {request.full_url}")


class TradingCalendarTests(unittest.TestCase):
    def test_weekend_is_non_trading_without_network(self):
        status = tc.resolve_trading_day(
            datetime(2027, 1, 2, 10, 0, tzinfo=BEIJING), opener=never_called
        )
        self.assertFalse(status.is_trading_day)
        self.assertTrue(status.confirmed)
        self.assertEqual(status.source, "weekend")

    def test_builtin_2027_calendar(self):
        cases = [
            ("2027-01-01", False),
            ("2027-02-05", False),
            ("2027-02-08", False),
            ("2027-05-03", False),
            ("2027-10-01", False),
            ("2027-10-07", False),
            ("2027-01-04", True),
            ("2027-02-15", True),
            ("2027-12-31", True),
        ]
        for date_str, expected in cases:
            with self.subTest(date=date_str):
                day = datetime.fromisoformat(f"{date_str}T10:00:00+08:00")
                status = tc.resolve_trading_day(day, opener=never_called)
                self.assertEqual(status.is_trading_day, expected)
                self.assertTrue(status.confirmed)
                self.assertEqual(status.source, "builtin-calendar")

    def test_builtin_2026_calendar(self):
        holiday = tc.resolve_trading_day(
            datetime(2026, 5, 1, 10, 0, tzinfo=BEIJING), opener=never_called
        )
        self.assertFalse(holiday.is_trading_day)
        trading = tc.resolve_trading_day(
            datetime(2026, 1, 5, 10, 0, tzinfo=BEIJING), opener=never_called
        )
        self.assertTrue(trading.is_trading_day)
        self.assertEqual(trading.source, "builtin-calendar")

    def test_other_year_uses_szse_calendar(self):
        opener = RoutingOpener({"szse.cn": szse_payload("2028-01-03", "0")})
        status = tc.resolve_trading_day(
            datetime(2028, 1, 3, 10, 0, tzinfo=BEIJING), opener=opener
        )
        self.assertFalse(status.is_trading_day)
        self.assertTrue(status.confirmed)
        self.assertEqual(status.source, "szse-calendar")
        self.assertEqual(len(opener.urls), 1)

    def test_other_year_szse_trading_day(self):
        opener = RoutingOpener({"szse.cn": szse_payload("2028-01-03", "1")})
        status = tc.resolve_trading_day(
            datetime(2028, 1, 3, 10, 0, tzinfo=BEIJING), opener=opener
        )
        self.assertTrue(status.is_trading_day)
        self.assertTrue(status.confirmed)
        self.assertEqual(status.source, "szse-calendar")

    def test_other_year_tencent_fallback_holiday_after_0945(self):
        opener = RoutingOpener(
            {
                "szse.cn": urllib.error.URLError("blocked"),
                "qt.gtimg.cn": tencent_payload("20271231150000"),
            }
        )
        status = tc.resolve_trading_day(
            datetime(2028, 1, 3, 10, 0, tzinfo=BEIJING), opener=opener
        )
        self.assertFalse(status.is_trading_day)
        self.assertTrue(status.confirmed)
        self.assertEqual(status.source, "tencent-quote")

    def test_other_year_tencent_before_0945_fails_open_unconfirmed(self):
        opener = RoutingOpener(
            {
                "szse.cn": urllib.error.URLError("blocked"),
                "qt.gtimg.cn": tencent_payload("20271231150000"),
            }
        )
        status = tc.resolve_trading_day(
            datetime(2028, 1, 3, 9, 25, tzinfo=BEIJING), opener=opener
        )
        self.assertTrue(status.is_trading_day)
        self.assertFalse(status.confirmed)
        self.assertEqual(status.source, "weekday-fallback")

    def test_other_year_tencent_today_quote_confirms_trading_day(self):
        opener = RoutingOpener(
            {
                "szse.cn": urllib.error.URLError("blocked"),
                "qt.gtimg.cn": tencent_payload("20280103093500"),
            }
        )
        status = tc.resolve_trading_day(
            datetime(2028, 1, 3, 9, 40, tzinfo=BEIJING), opener=opener
        )
        self.assertTrue(status.is_trading_day)
        self.assertTrue(status.confirmed)
        self.assertEqual(status.source, "tencent-quote")

    def test_other_year_all_sources_fail_fails_open(self):
        opener = RoutingOpener(
            {
                "szse.cn": urllib.error.URLError("blocked"),
                "qt.gtimg.cn": urllib.error.URLError("blocked"),
            }
        )
        status = tc.resolve_trading_day(
            datetime(2028, 1, 3, 10, 0, tzinfo=BEIJING), opener=opener
        )
        self.assertTrue(status.is_trading_day)
        self.assertFalse(status.confirmed)
        self.assertEqual(status.source, "weekday-fallback")

    def test_szse_missing_date_falls_back_to_tencent(self):
        opener = RoutingOpener(
            {
                "szse.cn": szse_payload("2028-01-04", "1"),
                "qt.gtimg.cn": tencent_payload("20271231150000"),
            }
        )
        status = tc.resolve_trading_day(
            datetime(2028, 1, 3, 10, 0, tzinfo=BEIJING), opener=opener
        )
        self.assertFalse(status.is_trading_day)
        self.assertEqual(status.source, "tencent-quote")

    def test_cli_github_output_holiday(self):
        holiday = tc.TradingDayStatus(
            "2027-01-01", "08:00:00", False, True, "builtin-calendar", "内置休市日历"
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "github_output.txt")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": out_file}), mock.patch.object(
                tc, "resolve_trading_day", return_value=holiday
            ):
                code = tc.main(["--github-output"])
            self.assertEqual(code, 0)
            with open(out_file, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "is_trading_day=false\n")

    def test_cli_fail_open_on_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "github_output.txt")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": out_file}), mock.patch.object(
                tc, "resolve_trading_day", side_effect=RuntimeError("boom")
            ):
                code = tc.main(["--github-output"])
            self.assertEqual(code, 0)
            with open(out_file, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "is_trading_day=true\n")


class ListenerWindowTradingDayTests(unittest.TestCase):
    def test_window_skips_holiday_without_connecting(self):
        old_handlers = logging.root.handlers[:]
        old_level = logging.root.level
        out = io.StringIO()
        try:
            with mock.patch.object(
                n, "beijing_now", return_value=datetime(2027, 1, 1, 8, 0, tzinfo=BEIJING)
            ), mock.patch.object(n, "SignalListener") as listener_cls, redirect_stdout(out):
                code = n.main(["--window", "morning"])
            self.assertEqual(code, 0)
            listener_cls.assert_not_called()
            self.assertIn("非 A 股交易日", out.getvalue())
            self.assertIn("本次不启动监听", out.getvalue())
        finally:
            logging.root.handlers[:] = old_handlers
            logging.root.setLevel(old_level)


if __name__ == "__main__":
    unittest.main()
