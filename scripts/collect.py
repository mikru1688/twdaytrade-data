#!/usr/bin/env python3
"""Collect daily after-hours open data (raw JSON) for TWDayTrade.

Only public open-data endpoints. Each source is saved as gzip-compressed compact JSON:
data/raw/<source>/<YYYY-MM-DD>.json.gz (data date when available, else Taipei fetch date).
A file is written only when the content differs from the latest saved file of that source.
Gzip output is deterministic (mtime 0, no file name) so identical content gives identical bytes.
Company-profile sources change rarely and are fetched weekly (Mondays) or when missing.

Writes a run status to $STATUS_PATH (default: status.json) and exits:
  0 = OK, PENDING (data not published yet), HOLIDAY, SUSPECTED_CLOSED (unannounced closure, e.g. typhoon)
  1 = FAILED (fetch errors; a rerun may help)
  2 = INVALID (data anomaly; a rerun will not help)
"""
import csv
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

TPE = timezone(timedelta(hours=8))
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "raw")
UA = "twdaytrade-data-collector/1.1 (+https://github.com/mikru1688/twdaytrade-data)"
GAP_SECONDS = 5
BACKOFF = (10, 20, 40)
MIN_ROW_RATIO = 0.7  # rows below 70% of the previous file => INVALID
# Ranking lists (e.g. 三大法人買賣超排行): row count varies with the day, so skip the ratio check.
NO_ROW_RATIO = {"tpex_3insti_trading", "taifex_daily_options"}  # option series rows drop sharply after expiries
HOLIDAY_URL = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
# Daily market totals for the current month: lists the days the market actually traded.
TRADED_URL = "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"
SUSPECT_CLOSED_HOUR = 20  # from 20:00 Taipei, "nothing published today" means the market likely did not open

# kind "daily": data date must match the expected trading day;
# "next_morning": daily data the source publishes only early the next morning (~05:20 Taipei),
#   so it is expected to match the previous trading day, not today;
# "tracker": fetched every run, no date expectation; "profile": weekly reference data.
# TAIFEX lists two addresses per dataset on data.gov.tw. The CSV has a trading day the same evening, but answered
# programs with HTTP 403 from 2026-12-25 to about 2026-12-31. The OpenAPI has it only the next morning.
# TaifexReader asks the CSV first and falls back to the OpenAPI, which is the address in SOURCES.
TAIFEX_API = "https://openapi.taifex.com.tw/v1/"
TAIFEX_CSV = "https://www.taifex.com.tw/data_gov/taifex_open_data.asp?data_name="
CSV_ATTEMPTS = 2

SOURCES = {
    "tpex_3insti_daily_trading": ("daily", "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"),
    "tpex_3insti_trading": ("daily", "https://www.tpex.org.tw/openapi/v1/tpex_3insti_trading"),
    # TWSE OpenAPI updates this around 05:20 Taipei the next morning (Last-Modified).
    "twse_STOCK_DAY_ALL": ("next_morning", "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"),
    "tpex_mainboard_quotes": ("daily", "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes"),
    "twse_t187ap03_L": ("profile", "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"),
    "tpex_mopsfin_t187ap03_O": ("profile", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"),
    # 集中市場漲跌證券數統計表: content stuck at 1150605 as of 2026-11-24; tracked to see whether it resumes.
    "twse_twtazu_od": ("tracker", "https://openapi.twse.com.tw/v1/opendata/twtazu_od"),
    # TAIFEX via data.gov.tw (政府資料開放授權條款): stored with the CSV column names, whichever address was read.
    "taifex_put_call_ratio": ("daily", TAIFEX_API + "PutCallRatio"),  # 11322 臺指選擇權Put/Call比
    "taifex_institutional_futures": ("daily", TAIFEX_API + "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"),  # 11596
    "taifex_large_traders_futures": ("daily", TAIFEX_API + "OpenInterestOfLargeTradersFutures"),  # 11337
    "taifex_daily_futures": ("daily", TAIFEX_API + "DailyMarketReportFut"),  # 11319 期貨每日交易行情（含交易時段）
    "taifex_institutional_options": ("daily", TAIFEX_API + "MarketDataOfMajorInstitutionalTradersDetailsOfCallsAndPutsBytheDate"),  # 11600 三大法人-選擇權買賣權分計
    "taifex_daily_options": ("daily", TAIFEX_API + "DailyMarketReportOpt"),  # 11320 選擇權每日交易行情（含交易時段）
}

# OpenAPI field name -> CSV column name, in the order both addresses use.
# Files keep the CSV column names so that readers of data/raw see no change.
TAIFEX_FIELDS = {
    "PutCallRatio": (
        ("Date", "日期"),
        ("PutVolume", "賣權成交量"),
        ("CallVolume", "買權成交量"),
        ("PutCallVolumeRatio%", "買賣權成交量比率%"),
        ("PutOI", "賣權未平倉量"),
        ("CallOI", "買權未平倉量"),
        ("PutCallOIRatio%", "買賣權未平倉量比率%"),
    ),
    "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate": (
        ("Date", "日期"),
        ("ContractCode", "商品名稱"),
        ("Item", "身份別"),
        ("TradingVolume(Long)", "多方交易口數"),
        ("TradingValue(Long)(Thousands)", "多方交易契約金額(千元)"),
        ("TradingVolume(Short)", "空方交易口數"),
        ("TradingValue(Short)(Thousands)", "空方交易契約金額(千元)"),
        ("TradingVolume(Net)", "多空交易口數淨額"),
        ("TradingValue(Net)(Thousands)", "多空交易契約金額淨額(千元)"),
        ("OpenInterest(Long)", "多方未平倉口數"),
        ("ContractValueofOpenInterest(Long)(Thousands)", "多方未平倉契約金額(千元)"),
        ("OpenInterest(Short)", "空方未平倉口數"),
        ("ContractValueofOpenInterest(Short)(Thousands)", "空方未平倉契約金額(千元)"),
        ("OpenInterest(Net)", "多空未平倉口數淨額"),
        ("ContractValueofOpenInterest(Net)(Thousands)", "多空未平倉契約金額淨額(千元)"),
    ),
    "OpenInterestOfLargeTradersFutures": (
        ("Date", "日期"),
        ("Contract", "契約"),
        ("ContractName", "商品名稱(契約名稱)"),
        ("SettlementMonth", "到期月份(週別)"),
        ("TypeOfTraders", "交易人類別"),
        ("Top5Buy", "前五大交易人買方數量"),
        ("Top5Sell", "前五大交易人賣方數量"),
        ("Top10Buy", "前十大交易人買方數量"),
        ("Top10Sell", "前十大交易人賣方數量"),
        ("OIOfMarket", "全市場未沖銷部位數"),
    ),
    "DailyMarketReportFut": (
        ("Date", "日期"),
        ("Contract", "契約代號"),
        ("ContractMonth(Week)", "到期月份(週別)"),
        ("Open", "開盤價"),
        ("High", "最高價"),
        ("Low", "最低價"),
        ("Last", "最後成交價"),
        ("Change", "漲跌價"),
        ("%", "漲跌%"),
        ("Volume", "合計成交量"),
        ("SettlementPrice", "結算價"),
        ("OpenInterest", "未沖銷契約數"),
        ("BestBid", "最後最佳買價"),
        ("BestAsk", "最後最佳賣價"),
        ("HistoricalHigh", "歷史最高價"),
        ("HistoricalLow", "歷史最低價"),
        ("TradingHalt", "是否因訊息面暫停交易"),
        ("TradingSession", "交易時段"),
        ("Volume(ExecutionsAmongSpreadOrderAndSingleOrderOnly)", "價差對單式委託成交量"),
    ),
    "MarketDataOfMajorInstitutionalTradersDetailsOfCallsAndPutsBytheDate": (
        ("Date", "日期"),
        ("ContractCode", "商品名稱"),
        ("CallPut", "買賣權別"),
        ("Item", "身份別"),
        ("TradingVolume(Long)", "買方交易口數"),
        ("TradingValue(Long)(Thousands)", "買方交易契約金額(千元)"),
        ("TradingVolume(Short)", "賣方交易口數"),
        ("TradingValue(Short)(Thousands)", "賣方交易契約金額(千元)"),
        ("TradingVolume(Net)", "交易口數買賣淨額"),
        ("TradingValue(Net)(Thousands)", "交易契約金額買賣淨額(千元)"),
        ("OpenInterest(Long)", "買方未平倉口數"),
        ("ContractValueofOpenInterest(Long)(Thousands)", "買方未平倉契約金額(千元)"),
        ("OpenInterest(Short)", "賣方未平倉口數"),
        ("ContractValueofOpenInterest(Short)(Thousands)", "賣方未平倉契約金額(千元)"),
        ("OpenInterest(Net)", "未平倉口數買賣淨額"),
        ("ContractValueofOpenInterest(Net)(Thousands)", "未平倉契約金額買賣淨額(千元)"),
    ),
    "DailyMarketReportOpt": (
        ("Date", "日期"),
        ("Contract", "契約"),
        ("ContractMonth(Week)", "到期月份(週別)"),
        ("StrikePrice", "履約價"),
        ("CallPut", "買賣權"),
        ("Open", "開盤價"),
        ("High", "最高價"),
        ("Low", "最低價"),
        ("Close", "最後成交價"),
        ("Volume", "成交量"),
        ("SettlementPrice", "結算價"),
        ("OpenInterest", "未沖銷契約量"),
        ("BestBid", "最後最佳買價"),
        ("BestAsk", "最後最佳賣價"),
        ("HistoricalHigh", "歷史最高價"),
        ("HistoricalLow", "歷史最低價"),
        ("TradingHalt", "是否因訊息面暫停交易"),
        ("TradingSession", "交易時段"),
    ),
}

ROC_DATE = re.compile(r"^(\d{3})(\d{2})(\d{2})$")
AD_DATE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def roc_to_date(value):
    text = str(value).strip()
    m = AD_DATE.match(text)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = ROC_DATE.match(text)
    if not m:
        return None
    return date(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)))


def fetch_json(url):
    last = None
    for attempt, wait in enumerate(BACKOFF, start=1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode("utf-8-sig").lstrip("\ufeff")
                rows = json.loads(text)
                if url.startswith(TAIFEX_API):
                    rows = rename_taifex(url[len(TAIFEX_API):], rows)
                return rows, attempt
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < len(BACKOFF):
                time.sleep(wait)
    raise RuntimeError(f"{type(last).__name__}: {last}")


def rename_taifex(name, rows):
    """Rename OpenAPI fields to the CSV column names; refuse any row whose fields differ from the known list."""
    fields = TAIFEX_FIELDS[name]
    expected = [api for api, _ in fields]
    if not isinstance(rows, list) or not rows:
        raise ValueError("TAIFEX OpenAPI: empty or non-list response")
    out = []
    for row in rows:
        if not isinstance(row, dict) or list(row) != expected:
            raise ValueError(f"TAIFEX OpenAPI {name}: unexpected fields")
        if not all(isinstance(v, str) for v in row.values()):
            raise ValueError(f"TAIFEX OpenAPI {name}: non-string value")
        out.append({column: row[api].strip() for api, column in fields})
    return out


def parse_taifex_csv(name, text):
    """CSV text -> the same rows as rename_taifex; refuse anything but the known columns (e.g. an HTML page)."""
    columns = [column for _, column in TAIFEX_FIELDS[name]]
    lines = [line for line in csv.reader(io.StringIO(text.lstrip("\ufeff"), newline="")) if line]
    if len(lines) < 2 or [c.strip() for c in lines[0]] != columns:
        raise ValueError("not the known columns")
    if any(len(line) != len(columns) for line in lines):
        raise ValueError("ragged rows")
    return [dict(zip(columns, (v.strip() for v in line))) for line in lines[1:]]


class TaifexReader:
    """Reads TAIFEX datasets for one run: the CSV first, the OpenAPI when the CSV fails or is behind."""

    def __init__(self):
        self.csv_down = None  # why the CSV address is not asked again in this run

    def read_csv(self, name):
        if self.csv_down:
            raise RuntimeError(self.csv_down)
        for attempt in range(1, CSV_ATTEMPTS + 1):
            try:
                req = urllib.request.Request(TAIFEX_CSV + name, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = resp.read()
                break
            except Exception as exc:  # noqa: BLE001
                refused = isinstance(exc, urllib.error.HTTPError) and exc.code == 403
                # A refusal is an answer: neither repeat the request nor ask for the other datasets.
                if refused or attempt == CSV_ATTEMPTS:
                    self.csv_down = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
                    raise RuntimeError(self.csv_down) from exc
                time.sleep(BACKOFF[0])
        return parse_taifex_csv(name, body.decode("utf-8-sig")), attempt

    def fetch(self, url, expected):
        """Return (rows, attempts, note). Raises RuntimeError when neither address gives rows."""
        rows = None
        try:
            rows, attempts = self.read_csv(url[len(TAIFEX_API):])
            day = data_date(rows)
            if day and day >= expected:
                return rows, attempts, "CSV"
            problem = f"CSV has {day}"
        except Exception as exc:  # noqa: BLE001
            rows, problem = None, f"CSV: {str(exc)[:80]}"
        try:
            api_rows, api_attempts = fetch_json(url)
        except Exception as exc:  # noqa: BLE001
            if rows is None:
                raise RuntimeError(f"{exc}; {problem}") from exc
            return rows, attempts, f"CSV; OpenAPI: {str(exc)[:80]}"
        api_day = data_date(api_rows)
        if rows is not None and day and (api_day is None or api_day <= day):
            return rows, attempts, "CSV"
        return api_rows, api_attempts, f"OpenAPI ({problem})"


def data_date(rows):
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None
    for key in ("Date", "date", "資料日期", "出表日期", "日期"):
        if key in rows[0]:
            return roc_to_date(rows[0][key])
    return None


def latest_file(folder):
    if not os.path.isdir(folder):
        return None
    files = sorted(f for f in os.listdir(folder) if f.endswith(".json.gz"))
    return os.path.join(folder, files[-1]) if files else None


def stored_date(folder):
    """Data date of the newest saved file (files are named <YYYY-MM-DD>.json.gz)."""
    path = latest_file(folder)
    if not path:
        return None
    try:
        return date.fromisoformat(os.path.basename(path)[: -len(".json.gz")])
    except ValueError:
        return None


def gzip_bytes(raw):
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0, compresslevel=9) as gz:
        gz.write(raw)
    return buf.getvalue()


def profile_due(folder, now):
    """Weekly on Mondays, or whenever nothing has been saved yet."""
    return now.weekday() == 0 or latest_file(folder) is None or os.environ.get("FORCE_PROFILES") == "1"


def non_trading_days():
    """Dates the TWSE market is closed (weekends handled separately)."""
    try:
        rows, _ = fetch_json(HOLIDAY_URL)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] holiday schedule unavailable: {exc}")
        return set(), False
    closed = set()
    for row in rows:
        d = roc_to_date(row.get("Date", ""))
        text = f"{row.get('Name', '')}{row.get('Description', '')}"
        if d and "開始交易" not in text and "最後交易" not in text:
            closed.add(d)
    return closed, True


def traded_days():
    """Days the TWSE market actually traded (current month) from FMTQIK."""
    try:
        rows, _ = fetch_json(TRADED_URL)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] FMTQIK unavailable: {exc}")
        return set()
    return {d for d in (roc_to_date(r.get("Date", "")) for r in rows if isinstance(r, dict)) if d}


def is_trading_day(d, closed, traded):
    """Scheduled trading day, minus days FMTQIK proves were skipped.

    A weekday is treated as an unannounced closure (e.g. typhoon) only when FMTQIK
    covers its month and already lists a later trading day, so publication lag is not misread.
    """
    if d.weekday() >= 5 or d in closed:
        return False
    if traded:
        latest = max(traded)
        if d.replace(day=1) == latest.replace(day=1) and d < latest and d not in traded:
            return False
    return True


def previous_trading_day(day, closed, traded):
    d = day - timedelta(days=1)
    while not is_trading_day(d, closed, traded):
        d -= timedelta(days=1)
    return d


def expected_trading_day(now, closed, traded):
    """After 14:00 Taipei: today if scheduled. Otherwise: the previous trading day."""
    today = now.date()
    if now.hour >= 14 and is_trading_day(today, closed, traded):
        return today
    return previous_trading_day(today, closed, traded)


def main():
    now = datetime.now(TPE)
    closed, calendar_ok = non_trading_days()
    time.sleep(GAP_SECONDS)
    traded = traded_days()
    time.sleep(GAP_SECONDS)
    today = now.date()
    expected = expected_trading_day(now, closed, traded)
    expected_next_morning = previous_trading_day(today, closed, traded)
    holiday_today = now.hour >= 14 and not is_trading_day(today, closed, traded)

    results = []
    taifex = TaifexReader()
    for i, (name, (kind, url)) in enumerate(SOURCES.items()):
        if i:
            time.sleep(GAP_SECONDS)
        item = {"source": name, "kind": kind, "status": "", "dataDate": None, "rows": None, "saved": False, "attempts": 0, "note": ""}
        results.append(item)
        folder = os.path.join(ROOT, name)
        if kind == "profile" and not profile_due(folder, now):
            item.update(status="SKIPPED", note="weekly (Mondays)")
            continue
        source_expected = expected_next_morning if kind == "next_morning" else expected
        is_taifex = url.startswith(TAIFEX_API)
        via = ""
        try:
            if is_taifex:
                rows, attempts, via = taifex.fetch(url, source_expected)
            else:
                rows, attempts = fetch_json(url)
            item["attempts"] = attempts
        except Exception as exc:  # noqa: BLE001
            error = str(exc)[:200]
            stored = stored_date(folder)
            if kind in ("daily", "next_morning") and stored and stored >= source_expected:
                # Upstream outage after the expected day was already saved: nothing is missing yet.
                item.update(status="STALE", attempts=len(BACKOFF), dataDate=stored.isoformat(), note=f"fetch failed; stored data already covers expected day: {error}")
            else:
                item.update(status="FAILED", attempts=len(BACKOFF), note=error)
            continue
        if not isinstance(rows, list) or not rows:
            item.update(status="INVALID", rows=0, note="empty or not a list")
            continue
        item["rows"] = len(rows)
        d = data_date(rows)
        item["dataDate"] = d.isoformat() if d else None
        stored = stored_date(folder)
        if is_taifex and d and stored and d < stored:
            # The OpenAPI is a day behind what the CSV already gave: keep the newer file.
            item.update(status="OK" if stored >= source_expected else "PENDING", dataDate=stored.isoformat(),
                        note=f"kept; source has {d}; {via}")
            continue
        prev = latest_file(folder)
        canonical = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if prev:
            with gzip.open(prev, "rb") as fh:
                prev_bytes = fh.read()
            prev_rows = len(json.loads(prev_bytes))
            if name not in NO_ROW_RATIO and prev_rows and len(rows) < prev_rows * MIN_ROW_RATIO:
                item.update(status="INVALID", note=f"rows {len(rows)} < 70% of previous {prev_rows}")
                continue
            if prev_bytes == canonical:
                item["note"] = "unchanged"
        if item["note"] != "unchanged":
            day = item["dataDate"] or now.strftime("%Y-%m-%d")
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, f"{day}.json.gz"), "wb") as fh:
                fh.write(gzip_bytes(canonical))
            item["saved"] = True
        if kind in ("daily", "next_morning") and d and d < source_expected:
            item["status"] = "PENDING"
        else:
            item["status"] = "OK"
        if via:
            item["note"] = "; ".join(t for t in (item["note"], via) if t)

    statuses = {r["status"] for r in results}
    daily = [r for r in results if r["kind"] == "daily" and r["status"] in ("OK", "PENDING", "STALE")]
    nothing_today = bool(daily) and all(r["status"] == "PENDING" for r in daily)
    # Every daily source still shows an older day and FMTQIK has no entry for the expected day:
    # an unannounced closure (e.g. typhoon), not a failure. Same evening from 20:00, or the next morning.
    suspected_closed = (
        nothing_today
        and expected not in traded
        and (expected < today or now.hour >= SUSPECT_CLOSED_HOUR)
    )
    if "INVALID" in statuses:
        overall = "INVALID"
    elif "FAILED" in statuses:
        overall = "FAILED"
    elif holiday_today:
        overall = "HOLIDAY"
    elif suspected_closed:
        overall = "SUSPECTED_CLOSED"
    elif "PENDING" in statuses:
        overall = "PENDING"
    else:
        overall = "OK"

    status = {
        "overall": overall,
        "runAt": now.isoformat(timespec="seconds"),
        "expectedTradingDay": expected.isoformat(),
        "calendar": "ok" if calendar_ok else "unavailable",
        "tradedDaysThisMonth": len(traded),
        "todayTraded": today in traded,
        "sources": results,
    }
    with open(os.environ.get("STATUS_PATH", "status.json"), "w", encoding="utf-8") as fh:
        json.dump(status, fh, ensure_ascii=False, indent=2)
    for r in results:
        print(f"[{r['status']}] {r['source']}: date={r['dataDate']} rows={r['rows']} saved={r['saved']} {r['note']}")
    print(f"OVERALL {overall} (expected {expected.isoformat()})")
    return {"INVALID": 2, "FAILED": 1}.get(overall, 0)


if __name__ == "__main__":
    sys.exit(main())
