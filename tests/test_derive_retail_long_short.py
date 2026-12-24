"""Tests for scripts/derive_retail_long_short.py. Run: python3 -B -I -m unittest discover -s tests -v"""
import contextlib
import gzip
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location("derive", os.path.join(REPO, "scripts", "derive_retail_long_short.py"))
derive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(derive)

DAY = "2026-12-16"


def future(code="MTX", month="202612", oi="100", last="36825", session="一般", day=DAY):
    return {"日期": day.replace("-", ""), "契約代號": code, "到期月份(週別)": month, "最後成交價": last,
            "結算價": "0", "未沖銷契約數": oi, "交易時段": session}


def figure(name="小型臺指期貨", investor="自營商", long="10", short="4", net=None, day=DAY):
    if net is None:
        net = str(int(long.replace(",", "")) - int(short.replace(",", "")))
    return {"日期": day.replace("-", ""), "商品名稱": name, "身份別": investor,
            "多方未平倉口數": long, "空方未平倉口數": short, "多空未平倉口數淨額": net}


def futures_day(day=DAY):
    return [future(day=day), future("TMF", day=day)]


def figures_day(day=DAY):
    return [figure(name, investor, day=day) for _, name in derive.PRODUCTS for investor in derive.INVESTORS]


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="derive-test-")
        self.addCleanup(shutil.rmtree, self.root)

    def save(self, source, day, rows):
        folder = os.path.join(self.root, "data", "raw", source)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"{day}.json.gz"), "wb") as fh:
            fh.write(derive.gzip_bytes(json.dumps(rows, ensure_ascii=False).encode("utf-8")))

    def save_day(self, day=DAY, futures=None, figures=None):
        self.save(derive.FUTURES, day, futures_day(day) if futures is None else futures)
        self.save(derive.INSTITUTIONAL, day, figures_day(day) if figures is None else figures)

    def product(self, code="MTX", day=DAY):
        document, _ = derive.build(self.root)
        return next(d for d in document["days"] if d["date"] == day)[code]

    def run_main(self, *args, status=None):
        env = {"STATUS_PATH": status or os.path.join(self.root, "absent.json")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            code = derive.main(list(args), root=self.root)
        return code, out.getvalue()

    def output(self):
        with open(os.path.join(self.root, derive.OUTPUT), "rb") as fh:
            return fh.read()


class OpenInterest(Base):
    def open_interest(self, *extra):
        self.save_day(futures=futures_day() + list(extra))
        return self.product()["openInterest"]

    def test_after_hours_rows_are_excluded(self):
        self.assertEqual(self.open_interest(future(oi="7", session="盤後")), "100")

    def test_spread_rows_are_excluded(self):
        self.assertEqual(self.open_interest(future(month="202612/202701", oi="7"),
                                            future(month="202612W4/202701", oi="7")), "100")

    def test_weekly_and_expiring_contracts_are_included(self):
        # The base row is the month expiring on DAY (settlement price 0).
        self.assertEqual(self.open_interest(future(month="202612W4", oi="1,005"),
                                            future(month="202701F1", oi="2")), "1107")

    def test_unknown_expiry_is_invalid(self):
        for month in ("2026W1", "202613", "202612W6", "202612X1"):
            with self.subTest(month=month):
                self.save_day(futures=futures_day() + [future(month=month)])
                with self.assertRaises(derive.InvalidData):
                    derive.build(self.root)

    def test_missing_values_are_skipped(self):
        self.assertEqual(self.open_interest(future(month="202701", oi="-"), future(month="202702", oi="NULL"),
                                            future(month="202703", oi="")), "100")

    def test_unreadable_value_is_invalid(self):
        self.save_day(futures=futures_day() + [future(month="202701", oi="1.5")])
        with self.assertRaises(derive.InvalidData):
            derive.build(self.root)

    def test_no_usable_row_makes_the_product_null(self):
        self.save_day(futures=[future(oi="-"), future("TMF")])
        self.assertIsNone(self.product())
        self.assertIsNotNone(self.product("TMF"))


class Institutional(Base):
    def test_sum_and_first_row_per_investor(self):
        self.save_day(figures=figures_day() + [figure(long="999", short="0")])
        self.assertEqual((self.product()["institutionalLong"], self.product()["institutionalShort"]), ("30", "12"))

    def test_missing_investor_makes_the_product_null(self):
        self.save_day(figures=[r for r in figures_day()
                               if not (r["商品名稱"] == "小型臺指期貨" and r["身份別"] == "投信")])
        self.assertIsNone(self.product())
        self.assertIsNotNone(self.product("TMF"))

    def test_unreadable_value_makes_the_product_null(self):
        for key in ("多方未平倉口數", "空方未平倉口數", "多空未平倉口數淨額"):
            with self.subTest(key=key):
                rows = figures_day()
                rows[0][key] = "-"
                self.save_day(figures=rows)
                self.assertIsNone(self.product())

    def test_net_mismatch_is_invalid(self):
        rows = figures_day()
        rows[0]["多空未平倉口數淨額"] = "5"
        self.save_day(figures=rows)
        with self.assertRaises(derive.InvalidData):
            derive.build(self.root)


class Close(Base):
    def close(self, futures):
        self.save_day(futures=futures + [future("TMF")])
        product = self.product()
        return product["close"], product["closeContractMonth"]

    def test_near_month_on_settlement_day(self):
        self.assertEqual(self.close([future(month="202701", last="38530"), future(month="202612W4", last="1"),
                                     future(), future(last="2", session="盤後")]), ("36825", "202612"))

    def test_next_month_after_expiry(self):
        # The expiring weekly contract sorts before the next month and must not be taken as near month.
        self.assertEqual(self.close([future(month="202612W4", last="3"), future(month="202702", last="1"),
                                     future(month="202701", last="38530")]), ("38530", "202701"))

    def test_unusable_price_is_null(self):
        for last in ("0", "-", "", "NULL", "-1", "abc"):
            with self.subTest(last=last):
                self.assertEqual(self.close([future(last=last), future(month="202701")]), (None, None))
                self.assertEqual(self.product()["openInterest"], "200")


class Calendar(Base):
    def put_call(self, *days):
        self.save(derive.CALENDAR, max(days), [{"日期": d.replace("-", "")} for d in sorted(days, reverse=True)])

    def test_gap_is_null_and_single_file_days_after_last_are_not_listed(self):
        self.save_day("2026-12-14")
        self.save_day("2026-12-16")
        self.save(derive.FUTURES, "2026-12-15", futures_day("2026-12-15"))
        self.save(derive.FUTURES, "2026-12-17", futures_day("2026-12-17"))
        self.put_call("2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17")
        days = derive.build(self.root)[0]["days"]
        self.assertEqual([d["date"] for d in days], ["2026-12-14", "2026-12-15", "2026-12-16"])
        self.assertEqual(derive.build(self.root)[1], ["2026-12-15 missing daily file"])
        self.assertEqual(days[1], {"date": "2026-12-15", "MTX": None, "TMF": None})

    def test_calendar_day_without_any_file_is_null(self):
        self.save_day("2026-12-14")
        self.save_day("2026-12-16")
        self.put_call("2026-12-14", "2026-12-15", "2026-12-16")
        self.assertEqual(derive.build(self.root)[0]["days"][1]["MTX"], None)

    def test_date_column_must_match_the_file_name(self):
        for source, rows in ((derive.FUTURES, futures_day("2026-12-15")),
                             (derive.INSTITUTIONAL, figures_day("2026-12-15"))):
            with self.subTest(source=source):
                self.save_day()
                self.save(source, DAY, rows)
                with self.assertRaises(derive.InvalidData):
                    derive.build(self.root)

    def test_one_file_with_two_dates_is_invalid(self):
        for source, rows in ((derive.FUTURES, futures_day() + futures_day("2026-12-15")),
                             (derive.INSTITUTIONAL, figures_day() + figures_day("2026-12-15"))):
            with self.subTest(source=source):
                self.save_day()
                self.save(source, DAY, rows)
                with self.assertRaises(derive.InvalidData):
                    derive.build(self.root)

    def test_daily_futures_without_a_product_is_invalid(self):
        for rows in ([future("TMF")], [future(), future("TMF", session="盤後")],
                     [future(), future("TMF", session="日盤")]):
            with self.subTest(rows=rows):
                self.save_day(futures=rows)
                with self.assertRaises(derive.InvalidData):
                    derive.build(self.root)

    def test_institutional_file_without_a_product_is_invalid_and_keeps_the_old_file(self):
        self.save_day()
        self.run_main()
        before = self.output()
        rows = figures_day()
        for row in rows:
            row["商品名稱"] = row["商品名稱"].replace("小型臺指期貨", "小型臺指")
        self.save_day(figures=rows)
        code, text = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("no row for 小型臺指期貨", text)
        self.assertEqual(self.output(), before)

    def test_no_paired_day_is_invalid(self):
        self.save(derive.FUTURES, DAY, futures_day())
        with self.assertRaises(derive.InvalidData):
            derive.build(self.root)


class Output(Base):
    def test_weekly_tmf_is_included_and_warned(self):
        self.save_day(futures=futures_day() + [future("TMF", "202612W4", "5")])
        document, warnings = derive.build(self.root)
        self.assertEqual(document["days"][0]["TMF"]["openInterest"], "105")
        self.assertEqual(warnings, [f"{DAY} TMF has weekly contracts (included)"])

    def test_values_are_strings_and_bytes_are_deterministic(self):
        self.save_day()
        self.assertEqual(self.run_main()[0], 0)
        first = self.output()
        path = os.path.join(self.root, derive.OUTPUT)
        os.utime(path, (0, 0))
        self.assertIn("saved=False", self.run_main()[1])
        self.assertEqual(os.path.getmtime(path), 0)
        os.remove(path)
        self.run_main()
        self.assertEqual(self.output(), first)
        self.assertEqual(first[3:8], bytes(5))
        document = json.loads(gzip.decompress(first))
        self.assertIsNone(derive.check_structure(document))
        self.assertEqual(document["schemaVersion"], 1)
        self.assertEqual([a["dataset"] for a in document["attribution"]], ["11319", "11596"])
        for code, _ in derive.PRODUCTS:
            self.assertEqual(list(document["days"][0][code]), list(derive.PRODUCT_KEYS))
            self.assertTrue(all(isinstance(v, str) for v in document["days"][0][code].values()))
        self.assertEqual(os.listdir(os.path.dirname(path)), [os.path.basename(path)])

    def test_check_detects_difference_without_writing(self):
        self.save_day()
        self.assertEqual(self.run_main("--check")[0], 1)
        self.assertFalse(os.path.exists(os.path.join(self.root, derive.OUTPUT)))
        self.run_main()
        before = self.output()
        self.assertEqual(self.run_main("--check")[0], 0)
        self.save_day(futures=[future(oi="101"), future("TMF")])
        code, text = self.run_main("--check")
        self.assertEqual(code, 1)
        self.assertIn(f"{DAY} MTX.openInterest", text)
        self.assertEqual(self.output(), before)

    def test_check_rejects_a_time_in_the_gzip_header(self):
        self.save_day()
        self.run_main()
        raw = gzip.decompress(self.output())
        with open(os.path.join(self.root, derive.OUTPUT), "wb") as fh:
            fh.write(gzip.compress(raw, mtime=1))
        self.assertEqual(self.run_main("--check")[0], 1)


class Status(Base):
    def status_file(self, overall="OK"):
        path = os.path.join(self.root, "status.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"overall": overall, "sources": [{"source": "other"}]}, fh)
        return path

    def read(self, path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_ok_adds_one_row_and_keeps_overall(self):
        self.save_day()
        path = self.status_file("FAILED")
        self.run_main(status=path)
        self.assertEqual(self.run_main(status=path)[0], 0)
        state = self.read(path)
        self.assertEqual(state["overall"], "FAILED")
        self.assertEqual([s["source"] for s in state["sources"]], ["other", "derived_retail_long_short"])
        row = state["sources"][1]
        self.assertEqual((row["kind"], row["status"], row["dataDate"], row["rows"], row["attempts"]),
                         ("derived", "OK", DAY, 1, 0))

    def test_invalid_keeps_the_old_file(self):
        self.save_day()
        self.run_main()
        before = self.output()
        self.save_day(futures=[future(month="bad|x"), future("TMF")])
        path = self.status_file()
        self.assertEqual(self.run_main(status=path)[0], 2)
        state = self.read(path)
        self.assertEqual(state["overall"], "INVALID")
        self.assertEqual(state["sources"][-1]["status"], "INVALID")
        self.assertNotIn("|", state["sources"][-1]["note"])
        self.assertEqual(self.output(), before)

    def test_corrupt_daily_file_is_invalid(self):
        self.save_day()
        with open(os.path.join(self.root, "data", "raw", derive.FUTURES, f"{DAY}.json.gz"), "wb") as fh:
            fh.write(b"not gzip")
        path = self.status_file()
        self.assertEqual(self.run_main(status=path)[0], 2)
        self.assertEqual(self.read(path)["overall"], "INVALID")


class RealData(unittest.TestCase):
    """The 2026-12-23 files in this repository match the reference chart."""

    def test_near_month_close(self):
        days = {d["date"]: d for d in derive.build(REPO)[0]["days"]}
        # On both days a weekly contract sorts before the near month.
        for date, closes in (("2026-12-17", ("38530", "38526")), ("2026-12-23", ("37379", "37388"))):
            with self.subTest(date=date):
                self.assertEqual(tuple(days[date][code]["close"] for code, _ in derive.PRODUCTS), closes)
                self.assertEqual({days[date][code]["closeContractMonth"] for code, _ in derive.PRODUCTS}, {"202701"})

    def test_reference_day(self):
        days = derive.build(REPO)[0]["days"]
        day = next(d for d in days if d["date"] == "2026-12-23")
        expected = {"MTX": (26473, 5246, 8342, 21227, 18131, "11.69"),
                    "TMF": (82458, 7882, 33956, 74576, 48502, "31.62")}
        for code, (total, long, short, retail_long, retail_short, ratio) in expected.items():
            product = day[code]
            values = [int(product[k]) for k in derive.PRODUCT_KEYS[:3]]
            self.assertEqual(values, [total, long, short])
            self.assertEqual((values[0] - values[1], values[0] - values[2]), (retail_long, retail_short))
            percent = derive.Decimal((retail_long - retail_short) * 100) / total
            self.assertEqual(str(percent.quantize(derive.Decimal("0.01"))), ratio)


if __name__ == "__main__":
    unittest.main()
