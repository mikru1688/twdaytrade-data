#!/usr/bin/env python3
"""Send one push per TAIFEX trading day to the app's FCM topics, in the morning after the data was saved.

Commands (see .github/workflows/push.yml):
  prepare  decide, wait until 07:30 Taipei if needed, and store what is about to happen on main
  deliver  call FCM for the topics that `prepare` stored as "sending", then store the outcome
  check    ask FCM to validate a message without delivering it (permission check; stores nothing)

$PUSH_MODE: "record" stores the moment a push would be sent and never calls FCM; "send" sends; anything else does nothing.

The state is pushed to main before FCM is called. When the outcome is unknown (timeout, or this job stopped halfway)
the day stays "sending" and is not sent again: a missed push is preferred to a repeated one.
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

TPE = timezone(timedelta(hours=8))
REPO_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
STATE_FILE = "state/after_hours_push.json"
RAW_URL = "https://raw.githubusercontent.com/mikru1688/twdaytrade-data/main/"
FCM_URL = "https://fcm.googleapis.com/v1/projects/twdaytrade-41a99/messages:send"
STATUS_ISSUE_TITLE = "Collector status"

# The TAIFEX folders the app reads. taifex_large_traders_futures is collected but not used by the app.
FOLDERS = (
    "taifex_put_call_ratio",
    "taifex_institutional_futures",
    "taifex_daily_futures",
    "taifex_institutional_options",
    "taifex_daily_options",
)
DERIVED_FILE = "data/derived/retail_long_short.json.gz"
TOPICS = ("after_hours_ready_dev",)

OPEN = (7, 30)  # first minute a push may be sent (Taipei)
CLOSE_HOUR = 23  # no push from 23:00
WAIT_FROM = (2, 0)  # earlier than this a 6-hour job cannot reach 07:30 and still check the files; a later run does it
LATE_HOUR = 12
PARTIAL_HOUR = 9
SETTLE_SECONDS = 300  # raw.githubusercontent.com caches for 5 minutes (cache-control: max-age=300)
URL_RETRY_SECONDS = 60
URL_ATTEMPTS = 10
LIFETIME = timedelta(hours=4)
MAX_RETRIES = 2
MAX_RETRY_WAIT = 600

ALERT_TEXT = {
    "failed": "推播發送失敗，下一次執行會補發",
    "unknown": "推播結果不明，不重發",
    "partial": "期交所只有一部分檔案有新資料日，還沒推播",
    "late": "推播晚於 12:00",
    "skipped": "有資料日沒有推播就被較新的取代",
    "raw": "資料已存檔，但檔案網址還讀不到，這次不推播",
}


# --- Decisions (pure) ---------------------------------------------------------------------------


def common_day(days_by_folder):
    """Newest day that every folder has, or None."""
    common = set.intersection(*(set(days_by_folder.get(name, ())) for name in FOLDERS))
    return max(common) if common else None


def decide(now, day, entry):
    """What to do for one topic. `entry` is its stored state in the current mode, or None.

    Returns "none", "baseline", "wait" (until 07:30) or "go".
    """
    if day is None or day >= now.date():
        return "none"
    if entry is None:
        return "baseline"
    last = date.fromisoformat(entry["day"])
    if day < last or (day == last and entry["status"] != "failed"):
        return "none"
    clock = (now.hour, now.minute)
    if now.hour >= CLOSE_HOUR or clock < WAIT_FROM:
        return "none"
    return "wait" if clock < OPEN else "go"


def skipped_days(day, entry, days_by_folder):
    """Complete days between the last handled one and the one about to be sent: they never got a push."""
    last = date.fromisoformat(entry["day"])
    common = set.intersection(*(set(days_by_folder[name]) for name in FOLDERS))
    first_missed = last if entry["status"] == "failed" else last + timedelta(days=1)
    return sorted(d for d in common if first_missed <= d < day)


def in_window(now):
    return OPEN <= (now.hour, now.minute) and now.hour < CLOSE_HOUR


def partial_day(now, days_by_folder):
    """A day older than today that only some folders have after 09:00, or None."""
    newest = max((d for name in FOLDERS for d in days_by_folder.get(name, ())), default=None)
    if newest is None or now.hour < PARTIAL_HOUR or newest >= now.date():
        return None
    return newest if newest != common_day(days_by_folder) else None


def expiration(now):
    """Four hours after sending, but never past 23:00 the same day."""
    close = now.replace(hour=CLOSE_HOUR, minute=0, second=0, microsecond=0)
    return int(min(now + LIFETIME, close).timestamp())


def message(topic, now):
    return {
        "topic": topic,
        "apns": {
            "headers": {
                "apns-push-type": "alert",
                "apns-priority": "10",
                "apns-collapse-id": "after-hours",
                "apns-expiration": str(expiration(now)),
            },
            "payload": {
                "aps": {
                    "alert": {"title-loc-key": "push.afterHours.title", "loc-key": "push.afterHours.body"},
                    "sound": "default",
                    "thread-id": "after-hours",
                },
                "route": "afterHours",
            },
        },
    }


# --- FCM ----------------------------------------------------------------------------------------


def post(body, token):
    request = urllib.request.Request(
        FCM_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.status


def error_status(error):
    """FCM's error name only (e.g. PERMISSION_DENIED): the log and the issue are public."""
    try:
        name = str(json.loads(error.read())["error"]["status"])
    except Exception:  # noqa: BLE001
        return ""
    return name if re.fullmatch(r"[A-Z_]{1,40}", name) else ""


def retry_wait(error, attempt):
    """Seconds before the next attempt. 429: at least a minute. Retry-After wins when it is longer."""
    wait = (60 if error.code == 429 else 10) * 2**attempt
    header = (error.headers or {}).get("Retry-After", "")
    return max(wait, int(header)) if header.isdigit() else wait


def send(topic, token, io):
    """Returns (outcome, detail): "sent", "failed" (certainly not delivered) or "unknown"."""
    attempt = 0
    while True:
        now = io.now()
        if not in_window(now):
            return "failed", "outside 07:30-23:00"
        try:
            io.post({"message": message(topic, now)}, token)
            return "sent", ""
        except urllib.error.HTTPError as error:
            detail = f"HTTP {error.code} {error_status(error)}".strip()
            if error.code in (429, 500, 503):
                wait = retry_wait(error, attempt)
                if attempt < MAX_RETRIES and wait <= MAX_RETRY_WAIT:
                    attempt += 1
                    io.sleep(wait)
                    continue
                return "failed", detail
            # Other 5xx come from something between us and FCM: the message may have been accepted.
            return ("unknown" if error.code >= 500 else "failed"), detail
        except urllib.error.URLError as error:
            # DNS failure or refused connection: nothing was sent.
            unsent = isinstance(error.reason, (ConnectionRefusedError, socket.gaierror))
            return ("failed" if unsent else "unknown"), type(error.reason).__name__
        except Exception as error:  # noqa: BLE001
            return "unknown", type(error).__name__


# --- Side effects -------------------------------------------------------------------------------


class IO:
    """Clock, repository, network and issue access; replaced in tests."""

    def now(self):
        return datetime.now(TPE)

    def sleep(self, seconds):
        time.sleep(seconds)

    def post(self, body, token):
        return post(body, token)

    def git(self, *args, check=True):
        return subprocess.run(["git", "-C", REPO_ROOT, *args], check=check, capture_output=True, text=True)

    def sync(self):
        """Replace the checkout with the current main."""
        if os.environ.get("GITHUB_ACTIONS") != "true":
            raise RuntimeError("runs on GitHub Actions only: it resets the checkout")
        for attempt in range(3):
            if self.git("fetch", "--quiet", "origin", "main", check=False).returncode == 0:
                break
            self.sleep(20)
        else:
            raise RuntimeError("could not fetch main")
        self.git("reset", "--quiet", "--hard", "FETCH_HEAD")

    def days(self):
        out = {}
        for name in FOLDERS:
            folder = os.path.join(REPO_ROOT, "data", "raw", name)
            files = os.listdir(folder) if os.path.isdir(folder) else []
            matches = (re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json\.gz", f) for f in files)
            out[name] = [date.fromisoformat(m.group(1)) for m in matches if m]
        return out

    def saved_at(self, paths):
        """Time of the newest commit that touched these files."""
        text = self.git("log", "-1", "--format=%ct", "--", *paths).stdout.strip()
        return datetime.fromtimestamp(int(text), TPE)

    def reachable(self, path):
        try:
            request = urllib.request.Request(RAW_URL + path, method="HEAD")
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status == 200
        except Exception:  # noqa: BLE001
            return False

    def load(self):
        try:
            with open(os.path.join(REPO_ROOT, STATE_FILE), encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {}

    def store(self, state, text):
        """Commit the state to main. Only push.yml writes this file and it never runs twice at once,
        so after a rejected push the same content goes on top of the new main."""
        for attempt in range(4):
            if attempt:
                self.sleep(attempt * 10)
                try:
                    self.sync()
                except (RuntimeError, subprocess.CalledProcessError):
                    continue
            path = os.path.join(REPO_ROOT, STATE_FILE)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.write("\n")
            self.git("add", STATE_FILE)
            if self.git("diff", "--cached", "--quiet", check=False).returncode == 0:
                return True
            self.git("commit", "--quiet", "-m", text)
            if self.git("push", "--quiet", "origin", "HEAD:main", check=False).returncode == 0:
                return True
        return False

    def comment(self, text):
        found = subprocess.run(
            ["gh", "issue", "list", "--state", "open", "--search", f'"{STATUS_ISSUE_TITLE}" in:title',
             "--json", "number,title,author", "--jq",
             # Anyone can open an issue with this title in a public repository.
             f'.[] | select(.title == "{STATUS_ISSUE_TITLE}" and .author.login == "app/github-actions") | .number'],
            capture_output=True, text=True, check=False)
        number = found.stdout.split()[0] if found.stdout.split() else None
        if not number:
            return False
        done = subprocess.run(["gh", "issue", "comment", number, "--body", text], capture_output=True, text=True, check=False)
        return done.returncode == 0

    def output(self, name, value):
        path = os.environ.get("GITHUB_OUTPUT")
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"{name}={value}\n")


# --- Commands -----------------------------------------------------------------------------------


def alert(io, state, mode, kind, day, topic="", detail=""):
    """Comment on the status issue once per day, kind, mode and topic. Returns True when the state changed."""
    key = "/".join(part for part in (mode, kind, topic) if part)
    alerts = state.setdefault("alerts", {})
    if alerts.get(key) == day.isoformat():
        return False
    lines = [f"### 🔔 {ALERT_TEXT[kind]}｜資料日 {day}", "", f"- 模式：{'只記錄' if mode == 'record' else '發送'}；時刻：{io.now():%F %H:%M}"]
    lines += [f"- topic：`{topic}`"] if topic else []
    lines += [f"- 原因：{detail}"] if detail else []
    lines += [f"- [run]({os.environ['RUN_URL']})"] if os.environ.get("RUN_URL") else []
    print(f"[ALERT] {key} {day} {detail}", flush=True)
    if not io.comment("\n".join(lines)):
        print("[WARN] could not comment on the status issue", flush=True)
        return False
    alerts[key] = day.isoformat()
    return True


def entry_for(state, topic, mode):
    """Stored state. Before anything was sent, the last recorded day counts as handled:
    switching to "send" repeats no old day and misses no new one."""
    modes = state.get("topics", {}).get(topic, {})
    return modes.get(mode) or (modes.get("record") if mode == "send" else None)


def set_entry(io, state, topic, mode, day, status):
    entry = {"day": day.isoformat(), "status": status, "at": io.now().isoformat(timespec="seconds")}
    state.setdefault("topics", {}).setdefault(topic, {})[mode] = entry


def files_for(day):
    return [f"data/raw/{name}/{day}.json.gz" for name in FOLDERS] + [DERIVED_FILE]


def prepare(mode, io, topics=TOPICS):
    """Returns the (day, topics) that `deliver` must send, or None."""
    if mode not in ("record", "send"):
        print(f"PUSH_MODE is {mode!r}: nothing to do")
        return None
    url_attempts = 0
    while True:
        # Everything is judged again from main after each wait.
        io.sync()
        now, days, state = io.now(), io.days(), io.load()
        day = common_day(days)
        decisions = {t: decide(now, day, entry_for(state, t, mode)) for t in topics}
        print(f"{now:%F %H:%M:%S} mode={mode} day={day} {decisions}", flush=True)
        go = [t for t in topics if decisions[t] == "go"]
        if "wait" in decisions.values():
            opening = now.replace(hour=OPEN[0], minute=OPEN[1], second=0, microsecond=0)
            io.sleep(max(1, (opening - now).total_seconds()))
            continue
        changed = False
        if go:
            settled = io.saved_at(files_for(day)) + timedelta(seconds=SETTLE_SECONDS)
            if settled > now:
                io.sleep(max(1, (settled - now).total_seconds()))
                continue
            if not all(io.reachable(path) for path in files_for(day)):
                url_attempts += 1
                if url_attempts < URL_ATTEMPTS:
                    io.sleep(URL_RETRY_SECONDS)
                    continue
                changed |= alert(io, state, mode, "raw", day)
                go = []
        break

    for topic in topics:
        entry = entry_for(state, topic, mode)
        if entry and entry["status"] == "sending":
            changed |= alert(io, state, mode, "unknown", date.fromisoformat(entry["day"]), topic)
        if decisions[topic] == "baseline":
            set_entry(io, state, topic, mode, day, "baseline")
            changed = True
    partial = partial_day(now, days)
    if partial:
        changed |= alert(io, state, mode, "partial", partial)
    for topic in go:
        skipped = skipped_days(day, entry_for(state, topic, mode), days)
        if skipped:
            alert(io, state, mode, "skipped", day, topic, "、".join(map(str, skipped)))
        set_entry(io, state, topic, mode, day, "sending" if mode == "send" else "recorded")
        changed = True
    if go and mode == "record" and now.hour >= LATE_HOUR:
        alert(io, state, mode, "late", day)
    if not changed:
        return None
    verb = {"send": "sending", "record": "recorded"}[mode] if go else "state"
    stored = io.store(state, f"push: {verb} {day}")
    if not stored:
        # Not stored means not sent: the next run tries again.
        raise RuntimeError("could not store the state on main; nothing was sent")
    return (day, go) if go and mode == "send" else None


def deliver(day, topics, token, io):
    """Send the topics stored as "sending". Returns True when every topic was sent."""
    state = io.load()
    outcomes = {}
    for topic in topics:
        entry = entry_for(state, topic, "send")
        if not entry or entry["status"] != "sending" or entry["day"] != day.isoformat():
            raise RuntimeError(f"{topic} is not stored as sending {day}")
    for topic in topics:
        outcome, detail = send(topic, token, io) if token else ("failed", "no access token")
        outcomes[topic] = outcome
        print(f"{topic} {day}: {outcome} {detail}", flush=True)
        if outcome != "unknown":
            set_entry(io, state, topic, "send", day, outcome)
        if outcome != "sent":
            alert(io, state, "send", outcome, day, topic, detail)
        elif io.now().hour >= LATE_HOUR:
            alert(io, state, "send", "late", day, topic)
    if not io.store(state, f"push: {'/'.join(sorted(set(outcomes.values())))} {day}"):
        # Stays "sending" on main: the next run reports it and does not send again.
        raise RuntimeError("could not store the outcome on main")
    return all(outcome == "sent" for outcome in outcomes.values())


def check(token, io, topics=TOPICS):
    """validate_only: FCM checks the request and the permission but delivers nothing."""
    ok = True
    for topic in topics:
        try:
            status = io.post({"validate_only": True, "message": message(topic, io.now())}, token)
            print(f"{topic}: HTTP {status} (validated, not delivered)")
        except urllib.error.HTTPError as error:
            ok = False
            print(f"{topic}: HTTP {error.code} {error_status(error)}")
    return ok


def report_crash(io, command, error):
    """An unexpected stop (main unreachable, state not stored). Not remembered: storing is what failed."""
    lines = [f"### 🔔 推播檢查中斷（{command}）", "", f"- 時刻：{io.now():%F %H:%M}；原因：{type(error).__name__}"]
    lines += ["- 還沒發送的資料日由下一次執行處理"] if command == "prepare" else ["- 已送出的不會重發；結果由下一次執行回報"]
    lines += [f"- [run]({os.environ['RUN_URL']})"] if os.environ.get("RUN_URL") else []
    io.comment("\n".join(lines))


def main(argv, io=None):
    io = io or IO()
    command = argv[1] if len(argv) == 2 else ""
    if command not in ("prepare", "deliver", "check"):
        print(__doc__)
        return 2
    try:
        return run_command(command, io)
    except Exception as error:
        if command != "check":
            report_crash(io, command, error)
        raise


def run_command(command, io):
    token = os.environ.get("ACCESS_TOKEN", "")
    if command == "prepare":
        pending = prepare(os.environ.get("PUSH_MODE", ""), io)
        io.output("send", "true" if pending else "false")
        if pending:
            io.output("day", pending[0].isoformat())
            io.output("topics", ",".join(pending[1]))
        return 0
    if command == "deliver":
        return 0 if deliver(date.fromisoformat(os.environ["DAY"]), os.environ["TOPICS"].split(","), token, io) else 1
    return 0 if check(token, io) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
