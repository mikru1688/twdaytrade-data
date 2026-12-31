#!/usr/bin/env python3
"""Wait for TAIFEX OpenAPI to publish the expected trading day, then ask for one more collection.

Normally the evening collection already has the day from the TAIFEX CSV and there is nothing to wait for. When the CSV
refuses programs, only the OpenAPI is left, which switches to a new trading day early the next morning (Taipei).
The late-evening run waits for that moment (asking the OpenAPI only) instead of leaving it to the 07:13 schedule, which GitHub often starts hours late.

Read-only: stores nothing. Every POLL_SECONDS it asks for the pending sources in order and stops at the first one
that still shows an older day, so a normal check is a single small request.

Writes `result` to $GITHUB_OUTPUT:
  collect  = every pending source has the expected day, or only some have it at the 09:00 deadline
  continue = this job's time budget ran out before the deadline; the next job goes on waiting
  stop     = nothing to wait for, or nothing published by the deadline
"""
import os
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect  # noqa: E402

POLL_SECONDS = 15 * 60
DEADLINE_HOUR = 9  # Taipei
EVENING_HOUR = 20  # a run starting between 09:00 and 20:00 is a delayed one; the next evening run waits instead
BUDGET_SECONDS = 350 * 60  # a GitHub-hosted job is stopped after 6 hours


def deadline_for(now):
    """Next 09:00 Taipei for a run that starts in the evening or before 09:00; otherwise None."""
    nine = now.replace(hour=DEADLINE_HOUR, minute=0, second=0, microsecond=0)
    if now < nine:
        return nine
    if now.hour >= EVENING_HOUR:
        return nine + timedelta(days=1)
    return None


def pending_sources(expected):
    """TAIFEX sources whose newest stored file is older than the expected day (the small put/call ratio comes first)."""
    names = [n for n, (_, url) in collect.SOURCES.items() if url.startswith(collect.TAIFEX_API)]
    out = []
    for name in names:
        stored = collect.stored_date(os.path.join(collect.ROOT, name))
        if stored is None or stored < expected:
            out.append(name)
    return out


def published(name, expected):
    try:
        rows, _ = collect.fetch_json(collect.SOURCES[name][1])
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] {name}: {str(exc)[:200]}", flush=True)
        return False
    day = collect.data_date(rows)
    print(f"{datetime.now(collect.TPE):%H:%M:%S} {name}: date={day}", flush=True)
    return day is not None and day >= expected


def wait(now_fn=None, sleep=time.sleep):
    now_fn = now_fn or (lambda: datetime.now(collect.TPE))
    start = now_fn()
    deadline = deadline_for(start)
    if deadline is None:
        print("Outside the waiting window (20:00-09:00 Taipei)")
        return "stop"
    closed, _ = collect.non_trading_days()
    sleep(collect.GAP_SECONDS)
    traded = collect.traded_days()
    expected = collect.expected_trading_day(start, closed, traded)
    pending = pending_sources(expected)
    print(f"expected {expected}; pending {pending}; deadline {deadline:%F %H:%M}", flush=True)
    if not pending:
        return "stop"
    budget_end = start + timedelta(seconds=BUDGET_SECONDS)
    ready = 0
    while True:
        # Sources seen with the expected day are not asked again.
        while ready < len(pending):
            sleep(collect.GAP_SECONDS)
            if not published(pending[ready], expected):
                break
            ready += 1
        if ready == len(pending):
            return "collect"
        next_check = now_fn() + timedelta(seconds=POLL_SECONDS)
        if next_check > deadline:
            return "collect" if ready else "stop"
        if next_check > budget_end:
            return "continue"
        sleep(POLL_SECONDS)


def main():
    result = wait()
    print(f"RESULT {result}")
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"result={result}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
