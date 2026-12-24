#!/usr/bin/env python3
"""Build data/derived/retail_long_short.json.gz from the saved daily files (offline).

One row per trading day with, for MTX and TMF: total open interest (regular session, all
expiries), institutional long and short open interest, and the near-month last price.
Ratios are not stored; consumers compute them. Every value is a JSON string or null.
The whole history is rebuilt from data/raw/ on every run, so a missed run heals itself.

Usage:
  derive_retail_long_short.py          rebuild and write the file (only when content changes)
  derive_retail_long_short.py --check  rebuild and compare with the existing file; writes nothing

Exit: 0 = OK, 1 = --check found a difference, 2 = INVALID input (the existing file is kept).
When the file at $STATUS_PATH exists, a status row for this source is added to it.
"""
import gzip
import io
import json
import os
import re
import sys
from decimal import Decimal

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
OUTPUT = os.path.join("data", "derived", "retail_long_short.json.gz")
FUTURES = "taifex_daily_futures"  # 11319
INSTITUTIONAL = "taifex_institutional_futures"  # 11596
CALENDAR = "taifex_put_call_ratio"  # 11322: each file lists about a month of trading days
SOURCE_NAME = "derived_retail_long_short"
SCHEMA_VERSION = 1

PRODUCTS = (("MTX", "小型臺指期貨"), ("TMF", "微型臺指期貨"))  # 11319 code, 11596 name
INVESTORS = ("自營商", "投信", "外資及陸資")
REGULAR_SESSION = "一般"
PRODUCT_KEYS = ("openInterest", "institutionalLong", "institutionalShort", "close", "closeContractMonth")


def _attribution(dataset, title):
    return {
        "dataset": dataset,
        "title": title,
        "provider": "金融監督管理委員會證券期貨局",
        "year": "2015",
        "license": "政府資料開放授權條款-第1版",
        "licenseUrl": "https://data.gov.tw/license",
        "datasetUrl": "https://data.gov.tw/dataset/" + dataset,
    }


ATTRIBUTION = [
    _attribution("11319", "期貨每日交易行情"),
    _attribution("11596", "期貨市場三大法人-區分各期貨契約-依日期"),
]

FILE_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})\.json\.gz", re.ASCII)
EXPIRY = re.compile(r"\d{4}(0[1-9]|1[0-2])([WF][1-5])?", re.ASCII)
COUNT = re.compile(r"\d+|\d{1,3}(,\d{3})+", re.ASCII)
SIGNED = re.compile(r"-?(\d+|\d{1,3}(,\d{3})+)", re.ASCII)
PRICE = re.compile(r"(\d+|\d{1,3}(,\d{3})+)(\.\d+)?", re.ASCII)
COMPACT_DATE = re.compile(r"\d{8}", re.ASCII)
NO_VALUE = ("", "-", "NULL")


class InvalidData(Exception):
    pass


def field(row, key):
    value = row.get(key) if isinstance(row, dict) else None
    if not isinstance(value, str):
        raise InvalidData(f"missing or non-text column {key}")
    return value.strip()


def integer(pattern, text):
    return int(text.replace(",", "")) if pattern.fullmatch(text) else None


def daily_files(root, source):
    """{YYYY-MM-DD: path} of one raw source."""
    folder = os.path.join(root, "data", "raw", source)
    if not os.path.isdir(folder):
        return {}
    matches = ((FILE_NAME.fullmatch(name), name) for name in os.listdir(folder))
    return {m.group(1): os.path.join(folder, name) for m, name in matches if m}


def read_rows(path):
    with gzip.open(path, "rb") as fh:
        rows = json.loads(fh.read().decode("utf-8"))
    if not isinstance(rows, list) or not rows:
        raise InvalidData(f"{os.path.basename(path)}: empty or not a list")
    return rows


def read_day(path, day):
    """Rows of a single-day file; every row must carry the date in the file name."""
    rows = read_rows(path)
    if any(field(r, "日期") != day.replace("-", "") for r in rows):
        raise InvalidData(f"{os.path.basename(os.path.dirname(path))}/{day}: date column does not match the file name")
    return rows


def calendar_days(root):
    days = set()
    for path in daily_files(root, CALENDAR).values():
        for row in read_rows(path):
            text = field(row, "日期")
            if not COMPACT_DATE.fullmatch(text):
                raise InvalidData(f"{CALENDAR}: unreadable date {text!r}")
            days.add(f"{text[:4]}-{text[4:6]}-{text[6:]}")
    return days


def require_products(futures_rows, institutional_rows):
    """A daily file without any row of a product means the source renamed something."""
    for code, name in PRODUCTS:
        for day, rows in futures_rows.items():
            if not any(field(r, "契約代號") == code and field(r, "交易時段") == REGULAR_SESSION for r in rows):
                raise InvalidData(f"{FUTURES}/{day}: no {REGULAR_SESSION} row for {code}")
        for day, rows in institutional_rows.items():
            if not any(field(r, "商品名稱") == name for r in rows):
                raise InvalidData(f"{INSTITUTIONAL}/{day}: no row for {name}")


def futures_values(rows, code, day):
    """(open interest or None, close or None, contract month or None, has weekly rows)."""
    total = None
    near = None  # (YYYYMM, last price)
    weekly = False
    for row in rows:
        if field(row, "契約代號") != code or field(row, "交易時段") != REGULAR_SESSION:
            continue
        expiry = field(row, "到期月份(週別)")
        if "/" in expiry:  # calendar spread
            continue
        if not EXPIRY.fullmatch(expiry):
            raise InvalidData(f"{day} {code}: unknown expiry {expiry!r}")
        if len(expiry) == 8:
            weekly = True
        elif near is None or expiry < near[0]:
            near = (expiry, field(row, "最後成交價"))
        text = field(row, "未沖銷契約數")
        if text in NO_VALUE:
            continue
        lots = integer(COUNT, text)
        if lots is None:
            raise InvalidData(f"{day} {code} {expiry}: unreadable open interest {text!r}")
        total = lots if total is None else total + lots
    close = month = None
    if near and PRICE.fullmatch(near[1]) and Decimal(near[1].replace(",", "")) > 0:
        month, close = near
    return total, close, month, weekly


def institutional_values(rows, name, day):
    """(long, short) summed over the three investors, or None when any of them is incomplete."""
    found = {}
    for row in rows:
        if field(row, "商品名稱") != name:
            continue
        investor = field(row, "身份別")
        if investor not in INVESTORS or investor in found:
            continue
        net = integer(SIGNED, field(row, "多空未平倉口數淨額"))
        if net is None:
            continue
        long = integer(COUNT, field(row, "多方未平倉口數"))
        short = integer(COUNT, field(row, "空方未平倉口數"))
        if long is not None and short is not None and long - short != net:
            raise InvalidData(f"{day} {name} {investor}: long - short != net")
        found[investor] = (long, short)
    if len(found) != len(INVESTORS) or any(v is None for pair in found.values() for v in pair):
        return None
    return sum(p[0] for p in found.values()), sum(p[1] for p in found.values())


def build(root):
    """Return (document, warnings). Raises InvalidData."""
    futures = daily_files(root, FUTURES)
    institutional = daily_files(root, INSTITUTIONAL)
    paired = set(futures) & set(institutional)
    if not paired:
        raise InvalidData("no day has both the daily futures and the institutional file")
    first, last = min(paired), max(paired)
    # Check every saved file, including days that end up outside the range.
    futures_rows = {d: read_day(p, d) for d, p in sorted(futures.items())}
    institutional_rows = {d: read_day(p, d) for d, p in sorted(institutional.items())}
    require_products(futures_rows, institutional_rows)

    days, warnings = [], []
    for day in sorted(d for d in calendar_days(root) | paired if first <= d <= last):
        entry = {"date": day}
        if day not in paired:
            warnings.append(f"{day} missing daily file")
        for code, name in PRODUCTS:
            entry[code] = None
            if day not in paired:
                continue
            total, close, month, weekly = futures_values(futures_rows[day], code, day)
            figures = institutional_values(institutional_rows[day], name, day)
            if weekly and code == "TMF":
                warnings.append(f"{day} TMF has weekly contracts (included)")
            if total is None or figures is None:
                warnings.append(f"{day} {code} incomplete")
                continue
            values = (str(total), str(figures[0]), str(figures[1]), close, month)
            entry[code] = dict(zip(PRODUCT_KEYS, values))
        days.append(entry)
    return {"schemaVersion": SCHEMA_VERSION, "attribution": ATTRIBUTION, "days": days}, warnings


def check_structure(document):
    """Schema version 1 rules. Returns a problem description, or None."""
    if not isinstance(document, dict) or list(document) != ["schemaVersion", "attribution", "days"]:
        return "top-level keys"
    if document["schemaVersion"] != SCHEMA_VERSION:
        return "schemaVersion"
    if document["attribution"] != ATTRIBUTION:
        return "attribution"
    previous = ""
    for entry in document["days"]:
        if list(entry) != ["date"] + [code for code, _ in PRODUCTS]:
            return f"day keys after {previous!r}"
        day = entry["date"]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day, re.ASCII) or day <= previous:
            return f"date order or format at {day!r}"
        previous = day
        for code, _ in PRODUCTS:
            product = entry[code]
            if product is None:
                continue
            if list(product) != list(PRODUCT_KEYS):
                return f"{day} {code} keys"
            if any(v is not None and not isinstance(v, str) for v in product.values()):
                return f"{day} {code} non-string value"
    return None


def encode(document):
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def gzip_bytes(raw):
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0, compresslevel=9) as gz:
        gz.write(raw)
    return buf.getvalue()


def read_existing(path):
    """(file bytes, decompressed bytes); (None, None) when missing, (bytes, None) when corrupt."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        return None, None
    try:
        return data, gzip.decompress(data)
    except Exception:  # noqa: BLE001
        return data, None


def first_difference(old, new):
    """Describe the first date and field where two documents differ."""
    for key in ("schemaVersion", "attribution"):
        if old.get(key) != new.get(key):
            return key
    old_days = {d["date"]: d for d in old.get("days", [])}
    new_days = {d["date"]: d for d in new["days"]}
    for day in sorted(set(old_days) | set(new_days)):
        if day not in old_days:
            return f"{day}: missing from the file"
        if day not in new_days:
            return f"{day}: not produced by the daily files"
        for code, _ in PRODUCTS:
            a, b = old_days[day].get(code), new_days[day][code]
            if a == b:
                continue
            if a is None or b is None:
                return f"{day} {code}: file={a} rebuilt={b}"
            key = next((k for k in PRODUCT_KEYS if a.get(k) != b.get(k)), "keys")
            return f"{day} {code}.{key}: file={a.get(key)} rebuilt={b.get(key)}"
    return "encoding or order"


def check(root, document):
    data, raw = read_existing(os.path.join(root, OUTPUT))
    if data is None:
        print(f"DIFFERENT: {OUTPUT} is missing")
        return 1
    if raw is None:
        print(f"DIFFERENT: {OUTPUT} is not readable gzip")
        return 1
    try:
        old = json.loads(raw.decode("utf-8"))
        problem = check_structure(old)
        difference = None if raw == encode(document) else first_difference(old, document)
    except Exception as exc:  # noqa: BLE001
        print(f"DIFFERENT: {OUTPUT} is not a valid document ({type(exc).__name__})")
        return 1
    if problem or difference:
        print(f"DIFFERENT: {difference or 'structure: ' + problem}")
        return 1
    if data[3:8] != bytes(5):  # no gzip flags (file name) and mtime 0
        print("DIFFERENT: gzip header carries a file name or a time")
        return 1
    # Different zlib builds may compress the same content into different bytes.
    note = "" if data == gzip_bytes(raw) else " (same content, compressed by another zlib build)"
    print(f"SAME: {len(document['days'])} days{note}")
    return 0


def write(root, document):
    """Write the file when its content changes. Returns True when written."""
    path = os.path.join(root, OUTPUT)
    raw = encode(document)
    if read_existing(path)[1] == raw:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    try:
        with open(temporary, "wb") as fh:
            fh.write(gzip_bytes(raw))
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    return True


def report_status(status, data_date=None, rows=0, saved=False, note=""):
    """Add this source to the collector's status file, if there is one."""
    path = os.environ.get("STATUS_PATH")
    if not path or not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        state = json.load(fh)
    sources = [s for s in state.get("sources", []) if s.get("source") != SOURCE_NAME]
    sources.append({
        "source": SOURCE_NAME, "kind": "derived", "status": status, "dataDate": data_date,
        "rows": rows, "saved": saved, "attempts": 0,
        "note": " ".join(note.replace("|", "/").split())[:200],  # shown in a Markdown table
    })
    state["sources"] = sources
    if status == "INVALID":
        state["overall"] = "INVALID"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)


def main(argv=None, root=ROOT):
    args = sys.argv[1:] if argv is None else argv
    if args not in ([], ["--check"]):
        print("usage: derive_retail_long_short.py [--check]", file=sys.stderr)
        return 2
    try:
        document, warnings = build(root)
        problem = check_structure(document)
        if problem:
            raise InvalidData(f"structure: {problem}")
        if args:
            return check(root, document)
        saved = write(root, document)
    except Exception as exc:  # noqa: BLE001
        message = str(exc) if isinstance(exc, InvalidData) else f"{type(exc).__name__}: {exc}"
        print(f"[INVALID] {SOURCE_NAME}: {message}")
        if not args:
            report_status("INVALID", note=message)
        return 2
    days = document["days"]
    note = "; ".join(warnings)
    report_status("OK", days[-1]["date"], len(days), saved, note)
    print(f"[OK] {SOURCE_NAME}: date={days[-1]['date']} rows={len(days)} saved={saved} {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
