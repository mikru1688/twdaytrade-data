"""Tests for scripts/wait_taifex.py (offline, fake clock). Run: python3 -B -I -m unittest discover -s tests -v"""
import importlib.util
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.dont_write_bytecode = True
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location("wait_taifex", os.path.join(REPO, "scripts", "wait_taifex.py"))
wait_taifex = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wait_taifex)
collect = wait_taifex.collect

OLD, NEW = date(2026, 12, 28), date(2026, 12, 29)
TAIFEX = [n for n in collect.SOURCES if n.startswith("taifex_")]


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=collect.TPE)


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


class WaitTests(unittest.TestCase):
    def run_wait(self, start, switch, stored=OLD, closed=(), fail_until=None):
        """`switch`: source name -> time it starts to show NEW (missing = never)."""
        clock = Clock(start)
        self.requests = []

        def fetch(url):
            name = next(n for n, (_, u) in collect.SOURCES.items() if u == url)
            self.requests.append((clock.now, name))
            if fail_until and clock.now < fail_until:
                raise RuntimeError("HTTPError: 403")
            day = NEW if name in switch and clock.now >= switch[name] else OLD
            return [{"日期": day.strftime("%Y%m%d")}], 1

        with mock.patch.object(collect, "fetch_json", fetch), \
                mock.patch.object(collect, "non_trading_days", lambda: (set(closed), True)), \
                mock.patch.object(collect, "traded_days", lambda: set()), \
                mock.patch.object(collect, "stored_date", lambda folder: stored), \
                mock.patch("builtins.print"):
            result = wait_taifex.wait(clock, clock.sleep)
        self.end = clock.now
        return result

    def test_collects_within_one_poll_after_all_sources_switch(self):
        switch = {n: at(30, 7) for n in TAIFEX}
        self.assertEqual(self.run_wait(at(30, 4, 48), switch), "collect")
        self.assertGreaterEqual(self.end, at(30, 7))
        self.assertLess(self.end, at(30, 7, 17))

    def test_one_request_per_poll_before_the_switch(self):
        self.run_wait(at(30, 4, 48), {n: at(30, 7) for n in TAIFEX})
        before = [r for r in self.requests if r[0] < at(30, 7)]
        self.assertEqual({n for _, n in before}, {TAIFEX[0]})
        gaps = [b[0] - a[0] for a, b in zip(before, before[1:])]
        self.assertTrue(all(g >= timedelta(minutes=15) for g in gaps))
        self.assertEqual(len(self.requests) - len(before), 6)

    def test_waits_for_the_last_source(self):
        switch = {n: at(30, 6) for n in TAIFEX}
        switch[TAIFEX[-1]] = at(30, 7, 30)
        self.assertEqual(self.run_wait(at(30, 4, 48), switch), "collect")
        self.assertGreaterEqual(self.end, at(30, 7, 30))

    def test_partial_at_deadline_still_collects(self):
        self.assertEqual(self.run_wait(at(30, 5), {TAIFEX[0]: at(30, 6)}), "collect")
        self.assertLessEqual(self.end, at(30, 9))

    def test_nothing_by_deadline_stops(self):
        self.assertEqual(self.run_wait(at(30, 5), {}), "stop")
        self.assertLessEqual(self.end, at(30, 9))
        self.assertGreater(self.end, at(30, 8, 40))

    def test_fetch_errors_do_not_end_the_wait(self):
        switch = {n: at(30, 5) for n in TAIFEX}
        self.assertEqual(self.run_wait(at(30, 4, 48), switch, fail_until=at(30, 6)), "collect")

    def test_on_time_start_needs_two_jobs_and_reaches_the_morning(self):
        switch = {n: at(30, 7) for n in TAIFEX}
        self.assertEqual(self.run_wait(at(29, 21, 16), switch), "continue")
        self.assertLessEqual(self.end - at(29, 21, 16), timedelta(minutes=350))
        self.assertEqual(self.run_wait(self.end + timedelta(minutes=1), switch), "collect")
        self.assertLess(self.end, at(30, 7, 17))

    def test_already_stored_makes_no_request(self):
        self.assertEqual(self.run_wait(at(30, 7, 23), {}, stored=NEW), "stop")
        self.assertEqual(self.requests, [])

    def test_holiday_does_not_wait(self):
        # 12/29 closed: the expected day is 12/28, already stored; same after midnight.
        for start in (at(29, 21, 16), at(30, 3)):
            self.assertEqual(self.run_wait(start, {}, closed=[NEW]), "stop")
            self.assertEqual(self.requests, [])

    def test_friday_data_is_awaited_on_saturday(self):
        # 2026-12-26 is a Saturday; 12/25 was a holiday, so use 12/18 -> 12/19.
        with mock.patch.object(wait_taifex, "published", lambda n, d: d == date(2026, 12, 18)):
            self.assertEqual(self.run_wait(at(19, 2, 8), {}, stored=date(2026, 12, 17)), "collect")

    def test_delayed_daytime_start_does_not_wait(self):
        for start in (at(30, 9), at(30, 12, 10), at(30, 14, 34), at(30, 19, 59)):
            self.assertEqual(self.run_wait(start, {}), "stop")
            self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
