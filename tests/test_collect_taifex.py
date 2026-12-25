"""Tests for the TAIFEX OpenAPI handling in scripts/collect.py. Run: python3 -B -I -m unittest discover -s tests -v"""
import importlib.util
import io
import json
import os
import sys
import unittest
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


if __name__ == "__main__":
    unittest.main()
