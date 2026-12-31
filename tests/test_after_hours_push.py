"""Tests for scripts/after_hours_push.py (offline, fake clock). Run: python3 -B -I -m unittest discover -s tests -v"""
import copy
import importlib.util
import io as stdio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta
from email.message import Message
from unittest import mock

sys.dont_write_bytecode = True
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location("after_hours_push", os.path.join(REPO, "scripts", "after_hours_push.py"))
push = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(push)

TOPIC = "after_hours_ready_dev"
MON, TUE, WED = date(2027, 1, 4), date(2027, 1, 5), date(2027, 1, 6)


def at(day, hour, minute=0, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=push.TPE)


def folders(*days, **override):
    return {name: list(override.get(name, days)) for name in push.FOLDERS}


def entry(day, status="sent"):
    return {"day": day.isoformat(), "status": status, "at": "x"}


def http_error(code, headers=None, body=b'{"error":{"status":"UNAVAILABLE","message":"secret text"}}'):
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError(push.FCM_URL, code, "x", message, stdio.BytesIO(body))


class FakeIO:
    """In-memory main branch. `events` run when the clock passes their time (another run, a new file)."""

    def __init__(self, now, days, state=None, saved=None, posts=(), store_results=(), reachable=True, events=()):
        self.clock, self.main_days, self.main_state = now, days, state or {}
        self.saved = saved or now - timedelta(days=1)
        self.posts, self.store_results, self.is_reachable = list(posts), list(store_results), reachable
        self.events = sorted(events, key=lambda e: e[0])
        self.sent, self.comments, self.commits, self.sleeps, self.outputs = [], [], [], [], {}

    def now(self):
        return self.clock

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.clock += timedelta(seconds=seconds)
        while self.events and self.events[0][0] <= self.clock:
            self.events.pop(0)[1](self)

    def sync(self):
        pass

    def days(self):
        return copy.deepcopy(self.main_days)

    def saved_at(self, paths):
        return self.saved

    def reachable(self, path):
        return self.is_reachable

    def load(self):
        return copy.deepcopy(self.main_state)

    def store(self, state, text):
        ok = self.store_results.pop(0) if self.store_results else True
        if ok:
            self.main_state = copy.deepcopy(state)
            self.commits.append(text)
        return ok

    def comment(self, text):
        self.comments.append(text)
        return True

    def post(self, body, token):
        self.sent.append((body, self.clock, copy.deepcopy(self.main_state)))
        result = self.posts.pop(0) if self.posts else 200
        if isinstance(result, Exception):
            raise result
        return result

    def output(self, name, value):
        self.outputs[name] = value

    def stored(self, mode="send"):
        return self.main_state.get("topics", {}).get(TOPIC, {}).get(mode)


def state(day, status="sent", mode="send"):
    return {"topics": {TOPIC: {mode: entry(day, status)}}}


def run(io, mode="send", token="token"):
    """prepare + deliver, as push.yml does."""
    pending = push.prepare(mode, io)
    if pending:
        push.deliver(*pending, token, io)
    return pending


class QuietTestCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("builtins.print")
        self.printed = patcher.start()
        self.addCleanup(patcher.stop)

    def log(self):
        return "\n".join(" ".join(map(str, call.args)) for call in self.printed.call_args_list)


class DecisionTests(QuietTestCase):
    def test_common_day_needs_every_folder(self):
        self.assertEqual(push.common_day(folders(MON, TUE)), TUE)
        self.assertEqual(push.common_day(folders(MON, TUE, taifex_daily_options=[MON])), MON)
        self.assertIsNone(push.common_day(folders(MON, taifex_daily_options=[])))

    def test_large_traders_is_not_required(self):
        self.assertEqual(len(push.FOLDERS), 5)
        self.assertNotIn("taifex_large_traders_futures", push.FOLDERS)

    def test_clock_boundaries(self):
        for hour, minute, expected in ((0, 0, "none"), (1, 59, "none"), (2, 0, "wait"), (7, 29, "wait"),
                                       (7, 30, "go"), (22, 59, "go"), (23, 0, "none"), (23, 59, "none")):
            with self.subTest(hour=hour, minute=minute):
                self.assertEqual(push.decide(at(TUE, hour, minute), MON, entry(date(2026, 12, 31))), expected)

    def test_same_evening_is_not_sent(self):
        self.assertEqual(push.decide(at(TUE, 20), TUE, entry(MON)), "none")

    def test_already_handled_days(self):
        for status in ("sent", "sending", "recorded", "baseline"):
            with self.subTest(status=status):
                self.assertEqual(push.decide(at(TUE, 8), MON, entry(MON, status)), "none")
        self.assertEqual(push.decide(at(TUE, 8), MON, entry(MON, "failed")), "go")

    def test_older_day_is_never_sent(self):
        self.assertEqual(push.decide(at(WED, 8), MON, entry(TUE)), "none")
        self.assertEqual(push.decide(at(WED, 8), MON, entry(TUE, "failed")), "none")

    def test_no_data(self):
        self.assertEqual(push.decide(at(TUE, 8), None, None), "none")

    def test_friday_data_on_saturday(self):
        self.assertEqual(push.decide(at(date(2027, 1, 9), 8), date(2027, 1, 8), entry(date(2027, 1, 7))), "go")

    def test_partial_day(self):
        some = folders(MON, taifex_put_call_ratio=[MON, TUE])
        self.assertIsNone(push.partial_day(at(WED, 8, 59), some))
        self.assertEqual(push.partial_day(at(WED, 9), some), TUE)
        self.assertIsNone(push.partial_day(at(TUE, 22), some))  # still the trading day itself
        self.assertIsNone(push.partial_day(at(WED, 9), folders(MON, TUE)))


class MessageTests(QuietTestCase):
    def test_contract(self):
        now = at(TUE, 7, 30)
        self.assertEqual(push.message(TOPIC, now), {
            "topic": "after_hours_ready_dev",
            "apns": {
                "headers": {"apns-push-type": "alert", "apns-priority": "10", "apns-collapse-id": "after-hours",
                            "apns-expiration": str(int(at(TUE, 11, 30).timestamp()))},
                "payload": {"aps": {"alert": {"title-loc-key": "push.afterHours.title", "loc-key": "push.afterHours.body"},
                                    "sound": "default", "thread-id": "after-hours"},
                            "route": "afterHours"}}})

    def test_expiration_never_passes_23(self):
        for start, end in (((18, 59), (22, 59)), ((19, 0), (23, 0)), ((22, 0), (23, 0))):
            with self.subTest(start=start):
                self.assertEqual(push.expiration(at(TUE, *start)), int(at(TUE, *end).timestamp()))

    def test_only_the_dev_topic(self):
        self.assertEqual(push.TOPICS, ("after_hours_ready_dev",))


class PrepareTests(QuietTestCase):
    def test_waits_until_opening_then_sends_once(self):
        io = FakeIO(at(TUE, 6, 50), folders(MON), state(date(2026, 12, 31)))
        run(io)
        self.assertEqual([when for _, when, _ in io.sent], [at(TUE, 7, 30)])
        self.assertEqual(io.stored()["day"], "2027-01-04")
        self.assertEqual(io.stored()["status"], "sent")
        run(io)
        self.assertEqual(len(io.sent), 1)

    def test_run_without_new_files_still_sends_an_unsent_day(self):
        io = FakeIO(at(TUE, 11, 42), folders(MON), state(date(2026, 12, 31)))
        run(io)
        self.assertEqual(len(io.sent), 1)

    def test_newer_day_during_the_wait_replaces_the_older_one(self):
        io = FakeIO(at(WED, 2), folders(MON), state(date(2026, 12, 31)),
                    events=[(at(WED, 6, 50), lambda i: setattr(i, "main_days", folders(MON, TUE)))])
        run(io)
        self.assertEqual(len(io.sent), 1)
        self.assertEqual(io.stored()["day"], "2027-01-05")

    def test_day_sent_by_another_run_during_the_wait(self):
        io = FakeIO(at(TUE, 6, 50), folders(MON), state(date(2026, 12, 31)),
                    events=[(at(TUE, 7, 0), lambda i: setattr(i, "main_state", state(MON)))])
        self.assertIsNone(run(io))
        self.assertEqual((io.sent, io.commits), ([], []))

    def test_missed_days_send_only_the_newest(self):
        io = FakeIO(at(WED, 8), folders(MON, TUE), state(date(2026, 12, 31)))
        run(io)
        self.assertEqual(len(io.sent), 1)
        self.assertEqual(io.stored()["day"], "2027-01-05")
        self.assertEqual(len(io.comments), 1)
        self.assertIn("2027-01-04", io.comments[0])

    def test_failed_day_replaced_by_a_newer_one_is_reported(self):
        io = FakeIO(at(WED, 8), folders(MON, TUE), state(MON, "failed"))
        run(io)
        self.assertEqual((len(io.sent), len(io.comments)), (1, 1))
        self.assertIn("2027-01-04", io.comments[0])

    def test_fresh_files_wait_for_the_cache(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)), saved=at(TUE, 7, 58))
        run(io)
        self.assertEqual(io.sent[0][1], at(TUE, 8, 3))

    def test_cache_wait_that_passes_23_does_not_send(self):
        io = FakeIO(at(TUE, 22, 58), folders(MON), state(date(2026, 12, 31)), saved=at(TUE, 22, 57))
        self.assertIsNone(run(io))
        self.assertEqual((io.sent, io.commits), ([], []))

    def test_unreachable_files_are_reported_and_left_for_the_next_run(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)), reachable=False)
        self.assertIsNone(run(io))
        self.assertEqual(io.sent, [])
        self.assertEqual(len(io.comments), 1)
        self.assertEqual(io.stored()["day"], "2026-12-31")
        io.is_reachable = True
        run(io)
        self.assertEqual(len(io.sent), 1)

    def test_first_run_only_stores_the_starting_point(self):
        io = FakeIO(at(TUE, 8), folders(MON))
        self.assertIsNone(run(io))
        self.assertEqual(io.stored()["status"], "baseline")
        self.assertEqual(io.sent, [])

    def test_holiday_leaves_nothing(self):
        io = FakeIO(at(WED, 8), folders(MON), state(MON))
        self.assertIsNone(run(io))
        self.assertEqual((io.commits, io.comments), ([], []))

    def test_partial_day_is_reported_once(self):
        io = FakeIO(at(WED, 9, 30), folders(MON, taifex_put_call_ratio=[MON, TUE]), state(MON))
        run(io)
        run(io)
        self.assertEqual(len(io.comments), 1)
        self.assertEqual(io.sent, [])

    def test_state_that_cannot_be_stored_means_no_push(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)), store_results=[False])
        with self.assertRaises(RuntimeError):
            push.prepare("send", io)
        self.assertEqual(io.sent, [])
        run(io)
        self.assertEqual(len(io.sent), 1)


class ModeTests(QuietTestCase):
    def test_record_never_sends(self):
        io = FakeIO(at(TUE, 6, 50), folders(MON), state(date(2026, 12, 31), mode="record"))
        self.assertIsNone(run(io, "record"))
        self.assertEqual(io.sent, [])
        self.assertEqual(io.stored("record"), {"day": "2027-01-04", "status": "recorded", "at": "2027-01-05T07:30:00+08:00"})
        run(io, "record")
        self.assertEqual(len(io.commits), 1)

    def test_off_stores_nothing(self):
        for mode in ("", "off", "SEND"):
            io = FakeIO(at(TUE, 8), folders(MON))
            self.assertIsNone(run(io, mode))
            self.assertEqual((io.commits, io.sent), ([], []))

    def test_switching_to_send_repeats_nothing_and_misses_nothing(self):
        io = FakeIO(at(TUE, 12), folders(MON), state(MON, "recorded", "record"))
        self.assertIsNone(run(io))
        self.assertEqual((io.sent, io.commits), ([], []))
        # Switched in the evening: the first run is next morning, with the new day already saved.
        io.clock, io.main_days = at(WED, 6, 55), folders(MON, TUE)
        run(io)
        self.assertEqual([when for _, when, _ in io.sent], [at(WED, 7, 30)])
        self.assertEqual(io.comments, [])

    def test_late_is_reported(self):
        for mode in ("record", "send"):
            io = FakeIO(at(TUE, 12), folders(MON), state(date(2026, 12, 31), mode=mode))
            run(io, mode)
            self.assertEqual(len(io.comments), 1)
            self.assertIn("晚於 12:00", io.comments[0])


class DeliverTests(QuietTestCase):
    def deliver(self, *posts, **kwargs):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)), posts=posts, **kwargs)
        run(io)
        return io

    def test_stored_as_sending_before_the_request(self):
        io = self.deliver(200)
        self.assertEqual(io.sent[0][2]["topics"][TOPIC]["send"]["status"], "sending")

    def test_rejected_is_sent_again_by_the_next_run(self):
        io = self.deliver(http_error(403))
        self.assertEqual((len(io.sent), io.stored()["status"], len(io.comments)), (1, "failed", 1))
        run(io)
        self.assertEqual((len(io.sent), io.stored()["status"]), (2, "sent"))

    def test_quota_waits_at_least_a_minute(self):
        io = self.deliver(http_error(429), 200)
        self.assertEqual(io.stored()["status"], "sent")
        self.assertEqual(io.sleeps, [60])

    def test_unavailable_honours_retry_after(self):
        io = self.deliver(http_error(503, {"Retry-After": "45"}), 200)
        self.assertEqual((io.stored()["status"], io.sleeps), ("sent", [45]))

    def test_long_retry_after_is_left_for_the_next_run(self):
        io = self.deliver(http_error(503, {"Retry-After": "3600"}))
        self.assertEqual((io.stored()["status"], io.sleeps), ("failed", []))

    def test_retries_are_limited(self):
        io = self.deliver(http_error(500), http_error(500), http_error(500), 200)
        self.assertEqual((len(io.sent), io.stored()["status"], io.sleeps), (3, "failed", [10, 20]))

    def test_unknown_outcome_is_not_sent_again(self):
        for error in (TimeoutError(), ConnectionResetError(), urllib.error.URLError(TimeoutError()), http_error(502)):
            with self.subTest(error=repr(error)):
                io = self.deliver(error)
                self.assertEqual((io.stored()["status"], len(io.comments)), ("sending", 1))
                run(io)
                self.assertEqual((len(io.sent), len(io.comments)), (1, 1))

    def test_never_connected_is_a_failure(self):
        for reason in (ConnectionRefusedError(), socket.gaierror()):
            self.assertEqual(self.deliver(urllib.error.URLError(reason)).stored()["status"], "failed")

    def test_sent_but_not_stored_is_reported_and_not_repeated(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)), store_results=[True, False])
        with self.assertRaises(RuntimeError):
            run(io)
        self.assertEqual((len(io.sent), io.stored()["status"]), (1, "sending"))
        run(io)
        self.assertEqual((len(io.sent), len(io.comments)), (1, 1))

    def test_no_token_is_a_failure_without_a_request(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)))
        run(io, token="")
        self.assertEqual((io.sent, io.stored()["status"]), ([], "failed"))

    def test_retry_that_reaches_23_stops(self):
        io = FakeIO(at(TUE, 22, 59, 30), folders(MON), state(date(2026, 12, 31)), posts=[http_error(429), 200])
        run(io)
        self.assertEqual((len(io.sent), io.stored()["status"]), (1, "failed"))

    def test_one_failing_topic_does_not_stop_the_other(self):
        io = FakeIO(at(TUE, 8), folders(MON), {"topics": {"a": {"send": entry(MON, "sending")}, "b": {"send": entry(MON, "sending")}}},
                    posts=[http_error(400), 200])
        self.assertFalse(push.deliver(MON, ["a", "b"], "token", io))
        stored = io.main_state["topics"]
        self.assertEqual((stored["a"]["send"]["status"], stored["b"]["send"]["status"]), ("failed", "sent"))

    def test_neither_token_nor_error_text_is_published(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)), posts=[http_error(403)])
        run(io, token="ya29.TOKEN")
        text = self.log() + "".join(io.comments) + json.dumps(io.main_state)
        self.assertNotIn("ya29", text)
        self.assertNotIn("secret text", text)
        self.assertIn("HTTP 403 UNAVAILABLE", text)

    def test_only_a_day_stored_as_sending_is_delivered(self):
        for stored in ({}, state(MON, "sent"), state(MON, "recorded", "record"), state(TUE, "sending")):
            io = FakeIO(at(TUE, 8), folders(MON), stored)
            with self.assertRaises(RuntimeError):
                push.deliver(MON, [TOPIC], "token", io)
            self.assertEqual(io.sent, [])

    def test_nothing_is_sent_outside_the_window(self):
        for hour, minute in ((0, 10), (7, 29), (23, 0)):
            io = FakeIO(at(TUE, hour, minute), folders(MON))
            self.assertEqual(push.send(TOPIC, "token", io)[0], "failed")
            self.assertEqual(io.sent, [])

    def test_check_validates_only(self):
        io = FakeIO(at(TUE, 8), folders(MON))
        self.assertTrue(push.check("token", io))
        self.assertIs(io.sent[0][0]["validate_only"], True)
        self.assertEqual((io.commits, io.main_state), ([], {}))
        io.posts = [http_error(403)]
        self.assertFalse(push.check("token", io))


class MainTests(QuietTestCase):
    def main(self, command, io, **env):
        with mock.patch.dict(os.environ, env):
            return push.main(["x", command], io)

    def test_outputs(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)))
        self.assertEqual(self.main("prepare", io, PUSH_MODE="send"), 0)
        self.assertEqual(io.outputs, {"send": "true", "day": "2027-01-04", "topics": TOPIC})
        self.assertEqual(self.main("deliver", io, DAY="2027-01-04", TOPICS=TOPIC, ACCESS_TOKEN="t"), 0)
        self.assertEqual(io.stored()["status"], "sent")

    def test_record_and_off_do_not_ask_for_a_token(self):
        for mode in ("record", "off"):
            io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31), mode="record"))
            self.main("prepare", io, PUSH_MODE=mode)
            self.assertEqual(io.outputs, {"send": "false"})

    def test_failed_delivery_fails_the_job(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(MON, "sending"), posts=[http_error(403)])
        self.assertEqual(self.main("deliver", io, DAY="2027-01-04", TOPICS=TOPIC, ACCESS_TOKEN="t"), 1)

    def test_a_crash_is_reported(self):
        io = FakeIO(at(TUE, 8), folders(MON), state(date(2026, 12, 31)), store_results=[False])
        with self.assertRaises(RuntimeError):
            self.main("prepare", io, PUSH_MODE="send")
        self.assertEqual((len(io.comments), io.outputs), (1, {}))

    def test_failed_check_fails_the_job(self):
        self.assertEqual(self.main("check", FakeIO(at(TUE, 8), folders(MON), posts=[http_error(403)])), 1)

    def test_unknown_command(self):
        self.assertEqual(self.main("send", FakeIO(at(TUE, 8), folders(MON))), 2)


class NetworkTests(QuietTestCase):
    def open(self, status=200, error=None):
        response = mock.MagicMock()
        response.__enter__.return_value.status = status
        patcher = mock.patch.object(push.urllib.request, "urlopen", return_value=response, side_effect=error)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_fcm_request(self):
        opened = self.open()
        self.assertEqual(push.IO().post({"message": {}}, "TOKEN"), 200)
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://fcm.googleapis.com/v1/projects/twdaytrade-41a99/messages:send")
        self.assertEqual((request.method, request.get_header("Authorization")), ("POST", "Bearer TOKEN"))
        self.assertEqual(json.loads(request.data), {"message": {}})

    def test_reachable(self):
        opened = self.open()
        self.assertTrue(push.IO().reachable("data/x"))
        request = opened.call_args.args[0]
        self.assertEqual((request.method, request.full_url),
                         ("HEAD", "https://raw.githubusercontent.com/mikru1688/twdaytrade-data/main/data/x"))
        opened.side_effect = http_error(404)
        self.assertFalse(push.IO().reachable("data/x"))

    def test_files_include_the_chart(self):
        files = push.files_for(MON)
        self.assertEqual(len(files), 6)
        self.assertIn("data/raw/taifex_daily_options/2027-01-04.json.gz", files)
        self.assertIn("data/derived/retail_long_short.json.gz", files)

    def test_error_name_is_filtered(self):
        for body in (b"not json", b'{"error":{"status":"bad name <x>"}}', b"{}"):
            self.assertEqual(push.error_status(http_error(400, body=body)), "")

    def test_comment_only_goes_to_the_collector_issue(self):
        with mock.patch.object(push.subprocess, "run") as called:
            called.return_value = mock.Mock(stdout="1\n", returncode=0)
            self.assertTrue(push.IO().comment("text"))
            self.assertIn('.author.login == "app/github-actions"', called.call_args_list[0].args[0][-1])
            self.assertEqual(called.call_args_list[1].args[0], ["gh", "issue", "comment", "1", "--body", "text"])
            called.reset_mock()
            called.return_value = mock.Mock(stdout="", returncode=0)
            self.assertFalse(push.IO().comment("text"))
            self.assertEqual(called.call_count, 1)


class GitTests(QuietTestCase):
    """IO.sync, store and saved_at against a real local repository."""

    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.origin, self.ours, self.other = (os.path.join(temp.name, n) for n in ("origin.git", "ours", "other"))
        config = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GITHUB_ACTIONS": "true",
                  **{f"GIT_{who}_{what}": "t@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
        for patcher in (mock.patch.dict(os.environ, config), mock.patch.object(push, "REPO_ROOT", self.ours)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.git(temp.name, "init", "-q", "--bare", "-b", "main", self.origin)
        self.git(temp.name, "clone", "-q", self.origin, self.other)
        self.commit_other("data/raw/taifex_put_call_ratio/2027-01-04.json.gz")
        self.git(temp.name, "clone", "-q", self.origin, self.ours)
        self.io = push.IO()
        self.io.sleep = lambda seconds: None

    def git(self, folder, *args):
        return subprocess.run(["git", "-C", folder, *args], check=True, capture_output=True, text=True).stdout

    def commit_other(self, path):
        full = os.path.join(self.other, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(path)
        self.git(self.other, "add", ".")
        self.git(self.other, "commit", "-qm", path)
        self.git(self.other, "push", "-q", "origin", "HEAD:main")

    def test_store_survives_a_collection_pushed_meanwhile(self):
        self.commit_other("data/raw/taifex_daily_futures/2027-01-04.json.gz")
        self.assertTrue(self.io.store({"topics": {}}, "push: test"))
        files = self.git(self.origin, "ls-tree", "-r", "--name-only", "main")
        self.assertIn(push.STATE_FILE, files)
        self.assertIn("taifex_daily_futures/2027-01-04", files)

    def test_store_reports_a_push_that_never_works(self):
        self.git(self.ours, "remote", "set-url", "origin", self.origin + "-missing")
        self.assertFalse(self.io.store({"topics": {}}, "push: test"))

    def test_sync_sees_new_files_and_commit_time(self):
        self.commit_other("data/raw/taifex_put_call_ratio/2027-01-05.json.gz")
        self.io.sync()
        self.assertEqual(max(self.io.days()["taifex_put_call_ratio"]), TUE)
        age = self.io.now() - self.io.saved_at(["data/raw/taifex_put_call_ratio/2027-01-05.json.gz"])
        self.assertLess(abs(age.total_seconds()), 60)

    def test_sync_refuses_to_reset_a_local_checkout(self):
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": ""}), self.assertRaises(RuntimeError):
            self.io.sync()


class WorkflowTests(QuietTestCase):
    def read(self, name):
        with open(os.path.join(REPO, ".github", "workflows", name), encoding="utf-8") as fh:
            return fh.read()

    def test_every_schedule_has_a_slot_name(self):
        text = self.read("collect.yml")
        crons = re.findall(r'- cron: "([^"]+)"', text)
        slots = dict(re.findall(r'"([^"]+)"\) echo "slot=([^"]+)"', text))
        self.assertEqual(set(crons), set(slots))
        self.assertEqual(slots["13 23 * * 0-5"], "07:13 檢查")
        self.assertEqual(slots["17 1 * * 1-6"], "09:17 備援")

    def test_push_is_separate_from_collection_and_retry(self):
        text = self.read("push.yml")
        self.assertIn('workflows: ["Collect open data"]', text)
        self.assertNotIn("workflow_run.conclusion", text)
        self.assertNotIn("After-hours push", self.read("retry.yml"))
        self.assertNotIn("group: collect", text)
        self.assertIn("group: after-hours-push\n      cancel-in-progress: false", text)

    def test_morning_collection_starts_the_push_check(self):
        """Its completion raises no workflow_run, because GITHUB_TOKEN started it."""
        step = self.read("collect.yml").split("- name: Start the push check")[1].split("\n\n")[0]
        self.assertIn("if: always() && inputs.slot == '換日補抓'", step)
        self.assertIn("continue-on-error: true", step)
        self.assertIn("for i in 1 2 3; do", step)
        self.assertIn('gh api "repos/$GITHUB_REPOSITORY/dispatches" -f event_type=collected && exit 0', step)
        self.assertIn("repository_dispatch:\n    types: [collected]", self.read("push.yml"))

    def test_schedule_can_wait_until_the_opening(self):
        """Needed when the data was complete the evening before and no collection ends in the early morning."""
        text = self.read("push.yml")
        (minute, hour, days), = re.findall(r'- cron: "(\d+) (\d+) \* \* (\S+)"', text)
        self.assertEqual(days, "1-5")  # UTC days: Tuesday to Saturday in Taipei
        start = (int(hour) + 8 - 24, int(minute))
        self.assertGreaterEqual(start, push.WAIT_FROM)
        limit = int(re.search(r"timeout-minutes: (\d+)", text).group(1))
        wait = (push.OPEN[0] - start[0]) * 60 + push.OPEN[1] - start[1]
        self.assertLess(wait + push.SETTLE_SECONDS // 60 + push.URL_ATTEMPTS * push.URL_RETRY_SECONDS // 60, limit)

    def test_push_job_settings(self):
        push_job, check_job = self.read("push.yml").split("\n  check:\n")
        self.assertIn("if: github.event_name != 'workflow_dispatch' && (vars.PUSH_MODE == 'record' || vars.PUSH_MODE == 'send')", push_job)
        self.assertIn("if: github.event_name == 'workflow_dispatch'", check_job)
        self.assertEqual(push_job.count("if: steps.prepare.outputs.send == 'true'"), 2)
        self.assertEqual(push_job.count("continue-on-error: true"), 1)
        self.assertIn("fetch-depth: 0", push_job)
        self.assertIn("ref: main", push_job)
        self.assertEqual(re.findall(r"^      ([a-z-]+): write$", push_job, re.M), ["contents", "issues", "id-token"])
        self.assertEqual(re.findall(r"^      ([a-z-]+): write$", check_job, re.M), ["id-token"])
        for job in (push_job, check_job):
            self.assertIn("access_token_scopes: https://www.googleapis.com/auth/firebase.messaging\n", job)
        self.assertNotIn("write-all", push_job + check_job)
        self.assertNotIn("push.py deliver", check_job)

    def test_third_party_action_is_pinned_and_no_key_is_used(self):
        text = self.read("push.yml")
        uses = re.findall(r"uses: (\S+)", text)
        self.assertEqual(len(uses), 4)
        for item in uses:
            self.assertRegex(item, r"@[0-9a-f]{40}$")
        self.assertNotIn("secrets.", text)
        self.assertNotIn("credentials_json", text)
        self.assertEqual(text.count("create_credentials_file: false"), 2)


if __name__ == "__main__":
    unittest.main()
