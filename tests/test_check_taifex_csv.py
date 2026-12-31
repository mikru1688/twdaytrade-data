"""Tests for scripts/check_taifex_csv.py (offline). Run: python3 -B -I -m unittest discover -s tests -v"""
import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date
from unittest import mock

sys.dont_write_bytecode = True
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location("check_taifex_csv", os.path.join(REPO, "scripts", "check_taifex_csv.py"))
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)

HEADER = "日期,賣權成交量,買權成交量,買賣權成交量比率%,賣權未平倉量,買權未平倉量,買賣權未平倉量比率%"
CSV = f"\ufeff{HEADER}\r\n20261229,1,2,50.00,3,4,75.00\r\n20261230,1,2,50.00,3,4,75.00\r\n"
CHALLENGE = "<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>"


class Opener:
    def __init__(self, answer):
        self.answer, self.requests = answer, []

    def __call__(self, request, timeout):
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return io.BytesIO(self.answer)


def http_error(code):
    return urllib.error.HTTPError(probe.URL, code, "x", {}, io.BytesIO(CHALLENGE.encode()))


def read(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class CheckTests(unittest.TestCase):
    def ask(self, answer):
        opener = Opener(answer.encode("utf-8") if isinstance(answer, str) else answer)
        result = probe.check(opener)
        self.assertEqual(len(opener.requests), 1, "one request, whatever the answer")
        return result, opener.requests[0]

    def test_known_csv_is_back_with_newest_day_in_any_order(self):
        self.assertEqual(self.ask(CSV)[0][:2], ("back", date(2026, 12, 30)))
        lines = CSV.strip().split("\r\n")
        self.assertEqual(self.ask("\r\n".join([lines[0], lines[2], lines[1]]))[0][1], date(2026, 12, 30))

    def test_403_is_blocked(self):
        self.assertEqual(self.ask(http_error(403))[0], ("blocked", None, "HTTP 403"))

    def test_everything_else_is_unclear(self):
        for answer in (http_error(404), http_error(503), TimeoutError("timed out"), CHALLENGE, "", HEADER,
                       HEADER + "\r\n20261230,1\r\n", CSV.replace("買權成交量", "其他"), b"\xa4\xe9\xb4\xc1"):
            with self.subTest(answer=str(answer)[:40]):
                self.assertEqual(self.ask(answer)[0][:2], ("unclear", None))

    def test_request_is_plain_and_names_the_collector(self):
        request = self.ask(CSV)[1]
        self.assertEqual(request.full_url, probe.URL)
        self.assertEqual(dict(request.header_items()), {"User-agent": probe.collect.UA})
        self.assertIn("twdaytrade-data-collector", probe.collect.UA)


class MainTests(unittest.TestCase):
    def run_main(self, checked):
        with tempfile.TemporaryDirectory() as folder:
            out, before = os.path.join(folder, "out"), os.getcwd()
            os.chdir(folder)
            try:
                with mock.patch.object(probe, "check", return_value=checked), \
                        mock.patch.dict(os.environ, {"GITHUB_OUTPUT": out, "RUN_URL": "https://example.com/run"}), \
                        contextlib.redirect_stdout(io.StringIO()) as log:
                    self.assertEqual(probe.main(), 0)
                return read(out), read("comment.md"), log.getvalue()
            finally:
                os.chdir(before)

    def test_back_writes_the_comment(self):
        output, text, _ = self.run_main(("back", date(2026, 12, 30), "x"))
        self.assertEqual(output, "result=back\n")
        for part in (probe.MARKER, "2026-12-30", "PutCallRatio", "沒有自動切換", "https://example.com/run"):
            self.assertIn(part, text)

    def test_blocked_and_unclear_write_no_comment(self):
        for result, warns in (("blocked", False), ("unclear", True)):
            output, text, log = self.run_main((result, None, "x"))
            self.assertEqual((output, text), (f"result={result}\n", None))
            self.assertEqual("::warning::" in log, warns)


class WiringTests(unittest.TestCase):
    def test_workflow_uses_the_marker_and_the_collector_keeps_its_source(self):
        with open(os.path.join(REPO, ".github", "workflows", "check-taifex-csv.yml"), encoding="utf-8") as fh:
            self.assertIn(f"grep -qF '{probe.MARKER}'", fh.read())
        self.assertFalse(any("www.taifex.com.tw" in url for _, url in probe.collect.SOURCES.values()))


if __name__ == "__main__":
    unittest.main()
