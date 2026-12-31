"""Tests for the TAIFEX handling in scripts/collect.py (offline). Run: python3 -B -I -m unittest discover -s tests -v"""
import contextlib
import gzip
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime
from unittest import mock

sys.dont_write_bytecode = True
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location("collect", os.path.join(REPO, "scripts", "collect.py"))
collect = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collect)

PCR = "PutCallRatio"
PCR_ROW = {"Date": "20261224", "PutVolume": "1", "CallVolume": "2", "PutCallVolumeRatio%": "50.00",
           "PutOI": "3", "CallOI": "4", "PutCallOIRatio%": "75.00"}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TaifexSourceTests(unittest.TestCase):
    def test_all_taifex_sources_use_openapi_and_have_field_lists(self):
        taifex = {k: url for k, (_, url) in collect.SOURCES.items() if k.startswith("taifex_")}
        self.assertEqual(len(taifex), 6)
        for url in taifex.values():
            self.assertTrue(url.startswith("https://openapi.taifex.com.tw/v1/"), url)
            self.assertIn(url[len(collect.TAIFEX_API):], collect.TAIFEX_FIELDS)
        self.assertFalse(any("www.taifex.com.tw" in url for _, url in collect.SOURCES.values()))

    def test_field_lists_start_with_date_and_have_unique_names(self):
        for name, fields in collect.TAIFEX_FIELDS.items():
            self.assertEqual(fields[0], ("Date", "日期"), name)
            self.assertEqual(len({a for a, _ in fields}), len(fields), name)
            self.assertEqual(len({c for _, c in fields}), len(fields), name)

    def test_rename_keeps_order_and_strips_values(self):
        row = dict(PCR_ROW, PutVolume=" 1 ")
        out = collect.rename_taifex(PCR, [row])
        self.assertEqual(list(out[0]), ["日期", "賣權成交量", "買權成交量", "買賣權成交量比率%", "賣權未平倉量",
                                        "買權未平倉量", "買賣權未平倉量比率%"])
        self.assertEqual(out[0]["賣權成交量"], "1")
        self.assertEqual(collect.data_date(out).isoformat(), "2026-12-24")

    def test_rename_rejects_changed_fields(self):
        extra = dict(PCR_ROW, New="x")
        missing = {k: v for k, v in PCR_ROW.items() if k != "PutOI"}
        reordered = dict(reversed(list(PCR_ROW.items())))
        for bad in ([extra], [missing], [reordered], [PCR_ROW, extra], [], {}, ["x"], None):
            with self.assertRaises(ValueError):
                collect.rename_taifex(PCR, bad)

    def test_rename_rejects_non_string_values(self):
        with self.assertRaises(ValueError):
            collect.rename_taifex(PCR, [dict(PCR_ROW, PutVolume=1)])

    def test_fetch_json_renames_taifex_only(self):
        body = ("\ufeff" + json.dumps([PCR_ROW])).encode("utf-8")
        with mock.patch.object(collect.urllib.request, "urlopen", return_value=FakeResponse(body)):
            rows, attempt = collect.fetch_json(collect.TAIFEX_API + PCR)
        self.assertEqual((rows[0]["日期"], attempt), ("20261224", 1))
        with mock.patch.object(collect.urllib.request, "urlopen", return_value=FakeResponse(body)):
            rows, _ = collect.fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")
        self.assertIn("Date", rows[0])

    def test_fetch_json_fails_on_changed_fields(self):
        body = json.dumps([dict(PCR_ROW, New="x")]).encode("utf-8")
        with mock.patch.object(collect.urllib.request, "urlopen", side_effect=lambda *a, **k: FakeResponse(body)), \
                mock.patch.object(collect.time, "sleep"):
            with self.assertRaises(RuntimeError):
                collect.fetch_json(collect.TAIFEX_API + PCR)


OLD, NEW = date(2026, 12, 30), date(2026, 12, 31)
LARGE = "OpenInterestOfLargeTradersFutures"
CHALLENGE = "<!DOCTYPE html><title>Just a moment...</title>"


def compact(day):
    return f"{day:%Y%m%d}"


def csv_text(name, day, count=3):
    columns = [c for _, c in collect.TAIFEX_FIELDS[name]]
    return "\ufeff" + "".join(",".join(r) + "\r\n" for r in [columns] + [[compact(day)] + [" 1 "] * (len(columns) - 1)] * count)


def api_text(name, day, count=3):
    fields = [a for a, _ in collect.TAIFEX_FIELDS[name]]
    return json.dumps([dict.fromkeys(fields, "1") | {"Date": compact(day)}] * count)


class FakeSite:
    """Answers for both TAIFEX addresses: name -> date, text or exception (or a list of them, one per request)."""

    def __init__(self, csv, api):
        self.csv, self.api, self.asked = csv, api, []

    def __call__(self, request, timeout):
        url = request.full_url
        is_csv = url.startswith(collect.TAIFEX_CSV)
        name = url[len(collect.TAIFEX_CSV if is_csv else collect.TAIFEX_API):]
        self.asked.append(("csv" if is_csv else "api", name))
        assert request.get_header("User-agent") == collect.UA
        answers = self.csv if is_csv else self.api
        answer = answers[name] if isinstance(answers, dict) else answers
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "x", {}, None)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, date):
            answer = (csv_text if is_csv else api_text)(name, answer)
        return FakeResponse(answer.encode("utf-8"))


class ReaderTests(unittest.TestCase):
    def fetch(self, site, name=PCR, reader=None):
        with mock.patch.object(collect.urllib.request, "urlopen", site), mock.patch.object(collect.time, "sleep"):
            rows, _, note = (reader or collect.TaifexReader()).fetch(collect.TAIFEX_API + name, NEW)
        return collect.data_date(rows), note

    def test_both_addresses_give_identical_rows(self):
        for name in collect.TAIFEX_FIELDS:
            self.assertEqual(collect.parse_taifex_csv(name, csv_text(name, NEW)),
                             collect.rename_taifex(name, json.loads(api_text(name, NEW))), name)

    def test_quoted_values_and_blank_lines(self):
        text = csv_text(PCR, NEW, 1).replace(" 1 ", '"1,234"', 1) + "\r\n"
        rows = collect.parse_taifex_csv(PCR, text)
        self.assertEqual((len(rows), rows[0]["賣權成交量"]), (1, "1,234"))

    def test_current_csv_is_enough(self):
        site = FakeSite(csv=NEW, api=OLD)
        self.assertEqual(self.fetch(site), (NEW, "CSV"))
        self.assertEqual(site.asked, [("csv", PCR)])

    def test_403_is_not_repeated_and_not_asked_again_in_the_run(self):
        site, reader = FakeSite(csv=403, api=NEW), collect.TaifexReader()
        self.assertEqual(self.fetch(site, reader=reader), (NEW, "OpenAPI (CSV: HTTP 403)"))
        self.assertEqual(self.fetch(site, LARGE, reader), (NEW, "OpenAPI (CSV: HTTP 403)"))
        self.assertEqual(site.asked, [("csv", PCR), ("api", PCR), ("api", LARGE)])

    def test_other_errors_are_repeated_once(self):
        site = FakeSite(csv=[TimeoutError("x"), NEW], api=OLD)
        self.assertEqual(self.fetch(site), (NEW, "CSV"))
        site, reader = FakeSite(csv=503, api=NEW), collect.TaifexReader()
        self.assertEqual(self.fetch(site, reader=reader), (NEW, "OpenAPI (CSV: HTTP 503)"))
        self.assertEqual(site.asked, [("csv", PCR), ("csv", PCR), ("api", PCR)])

    def test_unexpected_content_falls_back_for_that_dataset_only(self):
        good = csv_text(PCR, NEW)
        for bad in (CHALLENGE, "", good.split("\r\n")[0], good.replace("買權成交量", "其他"), good + "20261231,1\r\n",
                    good.replace("20261231", "20261399")):
            with self.subTest(bad=bad[:30]):
                site, reader = FakeSite(csv={PCR: bad, LARGE: NEW}, api=NEW), collect.TaifexReader()
                day, note = self.fetch(site, reader=reader)
                self.assertEqual((day, note.startswith("OpenAPI (CSV")), (NEW, True))
                self.assertEqual(self.fetch(site, LARGE, reader), (NEW, "CSV"))

    def test_csv_that_is_behind_gives_way_to_a_newer_openapi_only(self):
        self.assertEqual(self.fetch(FakeSite(csv=OLD, api=NEW)), (NEW, "OpenAPI (CSV has 2026-12-30)"))
        self.assertEqual(self.fetch(FakeSite(csv=OLD, api=OLD)), (OLD, "CSV"))
        day, note = self.fetch(FakeSite(csv=OLD, api=500))
        self.assertEqual((day, note.startswith("CSV; OpenAPI: ")), (OLD, True))

    def test_both_failing_names_both_reasons(self):
        with self.assertRaisesRegex(RuntimeError, "HTTP Error 500.*CSV: HTTP 403"):
            self.fetch(FakeSite(csv=403, api=500))


class MainTests(unittest.TestCase):
    """Whole runs on the evening of NEW with two TAIFEX sources."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.sources = {n: s for n, s in collect.SOURCES.items() if n in ("taifex_put_call_ratio", "taifex_large_traders_futures")}

    def run_main(self, site, hour=22):
        status = os.path.join(self.root, "status.json")
        clock = mock.Mock(wraps=datetime)
        clock.now.return_value = datetime(2026, 12, 31, hour, tzinfo=collect.TPE)
        with mock.patch.multiple(collect, ROOT=self.root, SOURCES=self.sources, datetime=clock,
                                 non_trading_days=lambda: (set(), True), traded_days=lambda: {OLD, NEW}), \
                mock.patch.object(collect.time, "sleep"), mock.patch.object(collect.urllib.request, "urlopen", site), \
                mock.patch.dict(os.environ, {"STATUS_PATH": status}), contextlib.redirect_stdout(io.StringIO()):
            code = collect.main()
        with open(status, encoding="utf-8") as fh:
            result = json.load(fh)
        return code, result["overall"], [(s["status"], s["dataDate"], s["saved"], s["note"]) for s in result["sources"]]

    def files(self, name="taifex_put_call_ratio"):
        folder = os.path.join(self.root, name)
        out = {}
        for f in sorted(os.listdir(folder)):
            with gzip.open(os.path.join(folder, f)) as fh:
                out[f[:10]] = json.load(fh)[0]["日期"]
        return out

    def test_evening_csv_then_refused_csv_keeps_the_newer_file(self):
        self.assertEqual(self.run_main(FakeSite(csv=OLD, api=OLD)), (0, "PENDING", [("PENDING", "2026-12-30", True, "CSV")] * 2))
        self.assertEqual(self.run_main(FakeSite(csv=NEW, api=OLD)), (0, "OK", [("OK", "2026-12-31", True, "CSV")] * 2))
        kept = "kept; source has 2026-12-30; OpenAPI (CSV: HTTP 403)"
        self.assertEqual(self.run_main(FakeSite(csv=403, api=OLD)), (0, "OK", [("OK", "2026-12-31", False, kept)] * 2))
        self.assertEqual(self.files(), {"2026-12-30": "20261230", "2026-12-31": "20261231"})
        # The OpenAPI reaches the same day: identical content, nothing is written.
        same = "unchanged; OpenAPI (CSV: HTTP 403)"
        self.assertEqual(self.run_main(FakeSite(csv=403, api=NEW)), (0, "OK", [("OK", "2026-12-31", False, same)] * 2))

    def test_both_addresses_down(self):
        code, overall, _ = self.run_main(FakeSite(csv=403, api=500))
        self.assertEqual((code, overall), (1, "FAILED"))
        self.run_main(FakeSite(csv=NEW, api=OLD))
        code, overall, sources = self.run_main(FakeSite(csv=403, api=500))
        self.assertEqual((code, overall, sources[0][0]), (0, "OK", "STALE"))


if __name__ == "__main__":
    unittest.main()
