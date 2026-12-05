"""tests/test_nightly_update.py — stable flowers update themselves at night."""

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import nightly_update as nu

ROOT = Path(__file__).resolve().parent.parent
MADRID = ZoneInfo("Europe/Madrid")
ROLLOUT = {"version": "2.4.0", "start": "2026-12-07", "days": 7, "paused": False}


def unit_on_day(day: int, hour: int = None) -> str:
    """A unit id whose rollout day (hash % 7) is `day` and, if given, whose
    night hour is `hour`."""
    for i in range(10000):
        uid = f"UNIT{i:06d}"
        h = nu.unit_hash(uid)
        if h % 7 == day and (hour is None or nu.NIGHT_HOURS[h % 4] == hour):
            return uid
    raise AssertionError("no such unit")


def at(y, m, d, hh, mm=0):
    return dt.datetime(y, m, d, hh, mm, tzinfo=MADRID)


def decide(now, uid, installed="2.3.44", main="2.4.0", rollout=ROLLOUT, rolled_back=(), due=None):
    return nu.decide(now, installed, main, rollout, uid, set(rolled_back), due)


def test_versions_compare_as_numbers():
    assert nu.newer("2.3.16", "2.3.9") and not nu.newer("2.3.9", "2.3.16") and not nu.newer("2.4.0", "2.4.0")


def test_up_to_date_does_nothing():
    assert decide(at(2026, 12, 20, 2), unit_on_day(0), installed="2.4.0")[0] is False


def test_waits_until_rollout_json_names_mains_version():
    upd, why, _ = decide(at(2026, 12, 20, 2), unit_on_day(0), rollout={**ROLLOUT, "version": "2.3.44"})
    assert not upd and "waiting" in why


def test_paused_stops_it():
    upd, why, _ = decide(at(2026, 12, 20, 4), unit_on_day(0, 1), rollout={**ROLLOUT, "paused": True})
    assert not upd and "paused" in why


def test_a_version_rolled_back_here_is_never_retried():
    assert decide(at(2026, 12, 20, 4), unit_on_day(0, 1), rolled_back=["2.4.0"])[0] is False


def test_each_flower_waits_for_its_rollout_day():
    uid = unit_on_day(3, 1)                              # joins on 12-10
    assert decide(at(2026, 12, 9, 2), uid)[0] is False
    assert decide(at(2026, 12, 10, 2), uid)[0] is True


def test_the_flowers_spread_over_the_seven_days_and_four_hours():
    ids = [f"U{i}" for i in range(700)]
    days = [nu.unit_hash(u) % 7 for u in ids]
    hours = [nu.NIGHT_HOURS[nu.unit_hash(u) % 4] for u in ids]
    assert all(60 <= days.count(d) <= 140 for d in range(7))
    assert all(120 <= hours.count(h) <= 230 for h in nu.NIGHT_HOURS)


def test_only_at_night_from_its_own_hour():
    uid = unit_on_day(0, 3)
    assert decide(at(2026, 12, 7, 2, 30), uid)[0] is False      # before its hour
    assert decide(at(2026, 12, 7, 3, 10), uid)[0] is True
    assert decide(at(2026, 12, 7, 4, 50), uid)[0] is True       # missed 03:00: later the same night
    assert decide(at(2026, 12, 7, 5, 0), uid)[0] is False
    assert decide(at(2026, 12, 7, 14, 0), uid)[0] is False


def test_due_date_is_remembered_from_the_first_due_check():
    upd, _, due = decide(at(2026, 12, 7, 12), unit_on_day(0, 1))
    assert not upd and due == dt.date(2026, 12, 7)


def test_power_cut_at_night_overdue_flower_updates_outside_school_hours():
    uid = unit_on_day(0, 1)
    due = dt.date(2026, 12, 7)
    assert decide(at(2026, 12, 13, 18), uid, due=due)[0] is False       # 6 days: wait for night
    assert decide(at(2026, 12, 14, 10), uid, due=due)[0] is False       # 7 days, Monday 10:00: school
    assert decide(at(2026, 12, 14, 17, 5), uid, due=due)[0] is True     # Monday after school
    assert decide(at(2026, 12, 19, 11), uid, due=due)[0] is True        # Saturday


def test_time_zone_default_is_madrid(tmp_path, monkeypatch):
    monkeypatch.setattr(nu, "TIMEZONE_FILE", str(tmp_path / "none"))
    assert nu.timezone().key == "Europe/Madrid"
    tzf = tmp_path / "schoolair-timezone"
    tzf.write_text("Australia/Sydney\n")
    monkeypatch.setattr(nu, "TIMEZONE_FILE", str(tzf))
    assert nu.timezone().key == "Australia/Sydney"
    tzf.write_text("Not/AZone")
    assert nu.timezone().key == "Europe/Madrid"


def test_rollout_json_names_this_version():
    """Every release ships its own rollout.json: a release that forgot it would
    wait for ever (main's VERSION never equals the file's)."""
    rollout = json.loads((ROOT / "rollout.json").read_text())
    version = nu.read_version((ROOT / "jobs/ingest.py").read_text())
    assert rollout["version"] == version
    assert rollout["days"] == 7 and rollout["paused"] is False
    dt.date.fromisoformat(rollout["start"])


@pytest.fixture
def fake_main(tmp_path):
    """A stand-in for GitHub's raw main branch, as file:// URLs."""
    main = tmp_path / "main"
    (main / "jobs").mkdir(parents=True)
    (main / "jobs/ingest.py").write_text('VERSION = "9.9.9"\n')
    (main / "rollout.json").write_text(json.dumps({"version": "9.9.9", "start": "2000-01-01", "days": 1, "paused": False}))
    installed = tmp_path / "installed_ingest.py"
    installed.write_text('VERSION = "1.0.0"\n')
    marker = tmp_path / "updated"
    update = tmp_path / "fake-update"
    update.write_text(f"#!/bin/sh\ntouch {marker}\n")
    update.chmod(0o755)
    env = {**os.environ,
           "SCHOOLAIR_MAIN_RAW": main.as_uri(),
           "SCHOOLAIR_CHANNEL_FILE": str(tmp_path / "channel"),
           "SCHOOLAIR_TIMEZONE_FILE": str(tmp_path / "tz"),
           "SCHOOLAIR_INSTALLED_INGEST": str(installed),
           "SCHOOLAIR_ROLLED_BACK_FILE": str(tmp_path / "rolled-back"),
           "SCHOOLAIR_DUE_FILE": str(tmp_path / "due.json"),
           "SCHOOLAIR_MOVING_FLAG": str(tmp_path / "moving"),
           "SCHOOLAIR_UPDATE_CMD": str(update)}
    run = lambda *a: subprocess.run([sys.executable, str(ROOT / "nightly_update.py"), *a],
                                    env=env, capture_output=True, text=True, timeout=30)
    return tmp_path, run, marker


def test_end_to_end_dry_run_reads_main_and_explains(fake_main):
    tmp, run, marker = fake_main
    r = run("--dry-run")
    assert r.returncode == 0, r.stderr
    assert "9.9.9" in r.stdout and "Europe/Madrid" in r.stdout
    assert not marker.exists()


def test_end_to_end_dev_channel_is_left_alone(fake_main):
    tmp, run, marker = fake_main
    (tmp / "channel").write_text("dev\n")
    r = run()
    assert "stable flowers only" in r.stdout and not marker.exists()


def test_end_to_end_overdue_flower_updates(fake_main):
    """Due since long ago and (in Pacific/Kiritimati, UTC+14, or Madrid) at least
    one of the two zones is outside school hours or at night: pick the zone
    whose local time makes it due right now."""
    tmp, run, marker = fake_main
    (tmp / "due.json").write_text(json.dumps({"version": "9.9.9", "since": "2000-01-01"}))
    for zone in ("Europe/Madrid", "Pacific/Kiritimati", "America/Los_Angeles"):
        now = dt.datetime.now(ZoneInfo(zone))
        if not nu.school_hours(now):
            (tmp / "tz").write_text(zone)
            break
    r = run()
    assert r.returncode == 0, r.stderr
    assert marker.exists(), r.stdout


def test_end_to_end_offline_is_quiet(fake_main, tmp_path):
    tmp, run, marker = fake_main
    (tmp / "main/rollout.json").unlink()
    r = run()
    assert r.returncode == 0 and "trying again next hour" in r.stdout and not marker.exists()


def test_setup_installs_and_enables_the_timer():
    setup = (ROOT / "schoolair_setup.sh").read_text()
    assert "schoolair-nightly-update.service schoolair-nightly-update.timer" in setup
    assert "systemctl enable schoolair-nightly-update.timer" in setup
    timer = (ROOT / "deploy/schoolair-nightly-update.timer").read_text()
    assert "OnUnitActiveSec=1h" in timer
    assert "nightly_update.py" in (ROOT / "deploy/schoolair-nightly-update.service").read_text()
