#!/usr/bin/env python3
"""Ask once whether the TAIFEX CSV address listed on data.gov.tw answers programs again.

Since 2026-12-25 it answers HTTP 403 with a browser check, so the collector reads the TAIFEX OpenAPI instead.
This is one plain request for the smallest dataset, under the collector's own User-Agent. It does not retry and
does not try to pass the check. It stores nothing and never changes the source the collector reads.

Writes `result` to $GITHUB_OUTPUT, and comment.md when the address works:
  back    = the known CSV came back
  blocked = HTTP 403
  unclear = anything else (timeout, other status, other content)
"""
import csv
import io
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect  # noqa: E402

DATASET = "PutCallRatio"  # data.gov.tw 11322
URL = "https://www.taifex.com.tw/data_gov/taifex_open_data.asp?data_name=" + DATASET
COLUMNS = [column for _, column in collect.TAIFEX_FIELDS[DATASET]]
MARKER = "<!-- taifex-csv-back -->"  # check-taifex-csv.yml looks for it, so that the comment is posted only once


def newest_day(text):
    """Newest data date in the CSV, or None when the text is not the CSV the collector used to read."""
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows or [c.strip() for c in rows[0]] != COLUMNS:
        return None
    days = [collect.roc_to_date(r[0]) for r in rows[1:] if len(r) == len(COLUMNS)]
    return max((d for d in days if d), default=None)


def check(opener=urllib.request.urlopen):
    """Return (result, data date or None, detail for the log)."""
    request = urllib.request.Request(URL, headers={"User-Agent": collect.UA})
    try:
        with opener(request, timeout=60) as resp:
            text = resp.read().decode("utf-8-sig")
    except urllib.error.HTTPError as exc:
        exc.close()
        return ("blocked" if exc.code == 403 else "unclear"), None, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return "unclear", None, f"{type(exc).__name__}: {str(exc)[:200]}"
    day = newest_day(text)
    if day is None:
        return "unclear", None, "the answer is not the expected CSV"
    return "back", day, f"newest data date {day}"


def comment(day, now, run_url):
    return "\n".join([
        MARKER,
        "### 🔓 期交所 CSV 網址恢復了",
        "",
        f"- 檢查時間：{now:%Y-%m-%d %H:%M}（台北）",
        f"- 檔案最新資料日：{day}",
        f"- 只試了 `{DATASET}` 一個資料集，其他資料集尚未確認",
        "- collector 仍讀 OpenAPI，沒有自動切換",
        f"- [run]({run_url})",
        "",
    ])


def main():
    result, day, detail = check()
    print(f"RESULT {result}: {detail}")
    if result == "unclear":
        print(f"::warning::TAIFEX CSV check unclear: {detail}")
    if result == "back":
        with open("comment.md", "w", encoding="utf-8") as fh:
            fh.write(comment(day, datetime.now(collect.TPE), os.environ.get("RUN_URL", "")))
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"result={result}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
