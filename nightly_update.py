#!/usr/bin/env python3
"""nightly_update.py — stable flowers update themselves from GitHub, at night.

Martin, 2026-12-05: stable flowers used to update only when Oded's server
raised min_version, and that server is gone. Without this a flower would stay
on its version for ever, image flowers included (they are all unregistered).
Dev-channel flowers keep their hourly check (schoolair-dev-update).

schoolair-nightly-update.timer runs this every hour. It updates (runs
schoolair-update, which installs the main branch) only when ALL of:

  1. the channel is stable (/etc/schoolair-channel missing or "stable");
  2. main's VERSION is newer than the installed one, and equals the version
     in main's rollout.json, which is not "paused";
  3. this flower's rollout day has come: rollout.json's "start" date plus
     hash(unit id) % "days". A bad release then reaches 1/7 of the flowers
     the first night, not all of them, and "paused": true stops it at once;
  4. it is night for the flower: 01:00-05:00 in its time zone, in its own
     hour (1 + hash % 4), or a later hour of the same night if that one was
     missed. The timer's random delay spreads the minute;
  5. that version was never rolled back on this flower;
  6. the wilting flower is not moving.

Schools that cut the power at night: once a flower has been due for
OVERDUE_DAYS without updating, it updates at any hour outside school hours
(weekends, or weekdays before 07:00 / from 17:00), which includes the first
check after it is switched on.

Time zone: /etc/schoolair-timezone (an IANA name such as Australia/Sydney,
to be written by registration), else Europe/Madrid (Martin's default,
2026-12-05: every flower so far is in Spain).

Run as root by schoolair-nightly-update.service. `--dry-run` prints the
decision without updating.
"""

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import device_identity  # noqa: E402

RAW_MAIN = os.environ.get("SCHOOLAIR_MAIN_RAW",
                          "https://raw.githubusercontent.com/SchoolAir/schoolair-endnode/main")
CHANNEL_FILE = os.environ.get("SCHOOLAIR_CHANNEL_FILE", "/etc/schoolair-channel")
TIMEZONE_FILE = os.environ.get("SCHOOLAIR_TIMEZONE_FILE", "/etc/schoolair-timezone")
INSTALLED_INGEST = os.environ.get("SCHOOLAIR_INSTALLED_INGEST", "/home/admin/schoolair/jobs/ingest.py")
ROLLED_BACK_FILE = os.environ.get("SCHOOLAIR_ROLLED_BACK_FILE", "/var/lib/schoolair/dev-update-rolled-back")
DUE_FILE = os.environ.get("SCHOOLAIR_DUE_FILE", "/var/lib/schoolair/update-due.json")
MOVING_FLAG = os.environ.get("SCHOOLAIR_MOVING_FLAG", "/run/schoolair-flower/moving")
UPDATE_CMD = os.environ.get("SCHOOLAIR_UPDATE_CMD", "/usr/local/bin/schoolair-update")

DEFAULT_TIMEZONE = "Europe/Madrid"
NIGHT_HOURS = (1, 2, 3, 4)         # 01:00-04:59 local
OVERDUE_DAYS = 7
SCHOOL_HOURS = (7, 17)             # weekdays, local: [07:00, 17:00)


def version_key(v: str):
    return tuple(int(n) for n in re.findall(r"\d+", v))


def newer(a: str, b: str) -> bool:
    """Is version a newer than b (2.3.16 > 2.3.9)?"""
    return version_key(a) > version_key(b)


def unit_hash(unit_id: str) -> int:
    """A stable number per flower, the same on every run."""
    return int.from_bytes(hashlib.sha256(unit_id.encode()).digest()[:4], "big")


def read_version(source: str) -> str:
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', source, re.M)
    return m.group(1) if m else ""


def timezone() -> ZoneInfo:
    try:
        with open(TIMEZONE_FILE) as f:
            return ZoneInfo(f.read().strip())
    except Exception:          # missing, empty or unknown name
        return ZoneInfo(DEFAULT_TIMEZONE)


def school_hours(now: dt.datetime) -> bool:
    return now.weekday() < 5 and SCHOOL_HOURS[0] <= now.hour < SCHOOL_HOURS[1]


def decide(now: dt.datetime, installed: str, main_version: str, rollout: dict,
           unit_id: str, rolled_back: set, due_since: "dt.date | None"):
    """(update?, reason, due_from). now is the flower's local time; due_from is
    the date this version first became due here (to remember), or None."""
    if not installed or not main_version:
        return False, f"could not read versions (installed {installed!r}, main {main_version!r})", None
    if not newer(main_version, installed):
        return False, f"main is {main_version}, installed {installed}: up to date", None
    if rollout.get("version") != main_version:
        return False, f"rollout.json is for {rollout.get('version')!r}, main is {main_version}: waiting", None
    if rollout.get("paused"):
        return False, f"rollout of {main_version} is paused", None
    if main_version in rolled_back:
        return False, f"{main_version} was rolled back on this flower: not retrying", None
    try:
        start = dt.date.fromisoformat(str(rollout["start"])[:10])
        days = max(1, int(rollout.get("days", 7)))
    except (KeyError, ValueError, TypeError):
        return False, "rollout.json has no valid start/days", None
    h = unit_hash(unit_id)
    my_day = start + dt.timedelta(days=h % days)
    today = now.date()
    if today < my_day:
        return False, f"{main_version}: this flower's rollout day is {my_day}", None
    due_from = due_since or today
    if (today - due_from).days >= OVERDUE_DAYS and not school_hours(now):
        return True, f"{main_version} due since {due_from}: updating now, outside school hours", due_from
    my_hour = NIGHT_HOURS[h % len(NIGHT_HOURS)]
    if now.hour in NIGHT_HOURS and now.hour >= my_hour:
        return True, f"{main_version}: night update ({now:%H:%M}, this flower's hour {my_hour:02d}:00)", due_from
    return False, f"{main_version} due: waiting for {my_hour:02d}:00 local", due_from


def _fetch(path: str) -> str:
    with urllib.request.urlopen(f"{RAW_MAIN}/{path}?t={int(time.time())}", timeout=20) as r:
        return r.read().decode()


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _due_since(version: str):
    try:
        d = json.loads(_read(DUE_FILE))
        if d.get("version") == version:
            return dt.date.fromisoformat(d["since"])
    except (ValueError, KeyError, TypeError):
        pass
    return None


def _remember_due(version: str, since: dt.date) -> None:
    try:
        os.makedirs(os.path.dirname(DUE_FILE), exist_ok=True)
        with open(DUE_FILE, "w") as f:
            json.dump({"version": version, "since": since.isoformat()}, f)
    except OSError as e:
        print(f"could not write {DUE_FILE}: {e}")


def main(argv) -> int:
    dry = "--dry-run" in argv
    channel = _read(CHANNEL_FILE).strip() or "stable"
    if channel != "stable":
        print(f"channel is {channel}: nightly update is for stable flowers only")
        return 0
    try:
        main_version = read_version(_fetch("jobs/ingest.py"))
        rollout = json.loads(_fetch("rollout.json"))
    except Exception as e:      # offline, GitHub down, bad JSON: try again next hour
        print(f"could not read main from GitHub ({e}): trying again next hour")
        return 0
    installed = read_version(_read(INSTALLED_INGEST))
    rolled_back = set(_read(ROLLED_BACK_FILE).split())
    unit_id = device_identity.unit_id() or "unknown"
    tz = timezone()
    now = dt.datetime.now(tz)
    update, reason, due_from = decide(now, installed, main_version, rollout, unit_id,
                                      rolled_back, _due_since(main_version))
    print(f"[{tz.key} {now:%Y-%m-%d %H:%M}] {reason}")
    if due_from and not dry:
        _remember_due(main_version, due_from)
    if not update or dry:
        return 0
    for _ in range(150):
        if not os.path.exists(MOVING_FLAG):
            break
        time.sleep(1)
    else:
        print("flower still moving after 150 s: trying again next hour")
        return 0
    os.execv(UPDATE_CMD, [UPDATE_CMD])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
