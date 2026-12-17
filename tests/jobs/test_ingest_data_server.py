"""tests/jobs/test_ingest_data_server.py

A flower registered with a device id + token (creds 2, data_server.py): its
readings go to data.schoolair.org, its instructions come from unit-check-in.
A flower registered the old way (NEW_AUTH_TOKEN) is unchanged.
"""

import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import jobs.ingest as ingest

DEV = "0b7c4f0e-1d2a-4c3b-9e8f-123456789abc"
READING = {"recorded_at": "2026-12-07T10:00:00+00:00", "data": {"sen6x": {"co2": 612, "nox": 1}}}


@pytest.fixture(autouse=True)
def unlocked():
    ingest._identity_locked = False
    yield
    ingest._identity_locked = False


@pytest.fixture
def creds(monkeypatch, tmp_path):
    monkeypatch.setenv("DEVICE_ID", DEV)
    monkeypatch.setenv("AUTH_TOKEN", "series-token")
    monkeypatch.setenv("NEW_AUTH_TOKEN", "")
    monkeypatch.setattr(ingest, "CHECK_IN_STATE_FILE", str(tmp_path / "check-in.json"))
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"asset_name": "Room 12"}))
    monkeypatch.setattr(ingest, "STATUS_FILE", str(status))
    monkeypatch.setattr(ingest.device_identity, "unit_id", lambda: "26A14ABCDE")
    return tmp_path


def _client(status: int, reply=None, headers=None):
    resp = MagicMock(status_code=status, is_success=200 <= status < 300, headers=headers or {})
    resp.json.return_value = reply if reply is not None else {}
    client = AsyncMock()
    client.post = AsyncMock(return_value=resp)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


def test_modes(monkeypatch):
    monkeypatch.setenv("NEW_AUTH_TOKEN", "old")
    monkeypatch.setenv("AUTH_TOKEN", "invite")
    monkeypatch.delenv("DEVICE_ID", raising=False)
    assert not ingest._data_mode() and ingest._upload_token() == "old"
    monkeypatch.setenv("DEVICE_ID", "not-a-uuid")
    assert not ingest._data_mode()
    monkeypatch.setenv("DEVICE_ID", DEV)
    assert ingest._data_mode() and ingest._upload_token() == "invite"


async def test_readings_go_to_the_data_server(creds):
    client = _client(200, {"accepted": 1, "credit_bytes": 4000, "recommended_delay_seconds": 2,
                           "firmware": {"version": "9.9.9"}, "min_version": "9.9.9"})
    with patch("httpx.AsyncClient", return_value=client):
        reply = await ingest._try_post([READING], 0)
    url = client.post.call_args.args[0]
    kw = client.post.call_args.kwargs
    assert url == f"https://data.schoolair.org/apiV0/measurements/{DEV}"
    assert kw["headers"]["Authorization"] == "Bearer series-token"
    assert kw["json"]["readings"] == [{"recorded_at": READING["recorded_at"], "co2": 612, "no2": 1}]
    assert kw["json"]["status"]["firmware"] == ingest.VERSION and kw["json"]["status"]["setup_name"] == "Room 12"
    # Only the pacing comes back: a firmware announcement must never start an update.
    assert reply == {"credit_bytes": 4000, "recommended_delay_seconds": 2}


@pytest.mark.parametrize("status", [401, 403, 429, 500])
async def test_a_refused_upload_keeps_the_reading(creds, status):
    with patch("httpx.AsyncClient", return_value=_client(status, headers={"Retry-After": "60"})):
        assert await ingest._try_post([READING], 0) is None


async def test_an_old_style_flower_still_uses_its_server(monkeypatch):
    monkeypatch.delenv("DEVICE_ID", raising=False)
    monkeypatch.setenv("NEW_AUTH_TOKEN", "old")
    monkeypatch.setattr(ingest, "_PRIMARY_INGEST_URL", "http://server/aqc/v1/ingest")
    client = _client(200, {"credit_bytes": 0})
    client.post.return_value.raise_for_status = MagicMock()
    with patch("httpx.AsyncClient", return_value=client):
        await ingest._try_post([READING], 0)
    assert client.post.call_args.args[0] == "http://server/aqc/v1/ingest"


# ── check-in ──────────────────────────────────────────────────────────────────

async def test_check_in_applies_a_new_config_once(creds, monkeypatch):
    replies = [(200, {"config_version": 4, "config": {"schedule": {"active": "08:00-15:00"}, "update": {"now": True}}}),
               (200, {"config_version": 4, "unchanged": True})]
    sent = []
    monkeypatch.setattr(ingest.data_server, "check_in", lambda *a, **k: sent.append(a) or replies[len(sent) - 1])
    handle = AsyncMock()
    monkeypatch.setattr(ingest, "_handle_response", handle)

    assert await ingest._check_in_once() == 200
    assert sent[0][:4] == (DEV, "series-token", "26A14ABCDE", 0)
    handle.assert_awaited_once_with({"schedule": {"active_start": "08:00", "active_end": "15:00"},
                                     "update_now": True}, trusted=True)
    # Remembered across restarts: the next check-in has it, and nothing is applied again.
    assert await ingest._check_in_once() == 200
    assert sent[1][3] == 4
    handle.assert_awaited_once()


async def test_check_in_carries_the_wiring_check(creds, monkeypatch, hardware_file):
    import hardware_record
    kw = []
    monkeypatch.setattr(ingest.data_server, "check_in", lambda *a, **k: kw.append(k) or (200, {"config_version": 0, "unchanged": True}))
    monkeypatch.setattr(ingest, "_handle_response", AsyncMock())
    await ingest._check_in_once()
    assert kw[0]["wiring"] == ""                              # nothing checked yet
    hardware_record.set_motor_wiring(["IN4-open"])
    await ingest._check_in_once()
    assert kw[1]["wiring"] == "IN4-open"


async def test_a_config_for_another_series_is_not_remembered(creds, monkeypatch):
    (creds / "check-in.json").write_text(json.dumps({"device_id": "other", "config_version": 9}))
    assert ingest._load_config_version() == 0


async def test_refused_check_in_changes_nothing(creds, monkeypatch):
    monkeypatch.setattr(ingest.data_server, "check_in", lambda *a, **k: (401, None))
    handle = AsyncMock()
    monkeypatch.setattr(ingest, "_handle_response", handle)
    assert await ingest._check_in_once() == 401
    handle.assert_not_awaited()


async def test_the_ping_is_the_check_in(creds, monkeypatch):
    monkeypatch.setattr(ingest, "_check_in_once", AsyncMock(return_value=200))
    led = MagicMock()
    monkeypatch.setattr(ingest, "_set_led_ok", led)
    with patch("httpx.AsyncClient") as client:
        assert await ingest._startup_connectivity_ping() is True
    client.assert_not_called()
    led.assert_called_once()


async def test_locked_flower_does_not_check_in(creds, monkeypatch):
    ingest._identity_locked = True
    called = MagicMock()
    monkeypatch.setattr(ingest.data_server, "check_in", called)
    assert await ingest._check_in_once() == 0
    called.assert_not_called()


async def test_update_now_from_a_check_in_updates_at_once(monkeypatch):
    trig = AsyncMock()
    monkeypatch.setattr(ingest, "_trigger_update", trig)
    tasks = []
    monkeypatch.setattr(ingest.asyncio, "create_task", lambda c: tasks.append(c) or c.close())
    await ingest._handle_response({"update_now": True}, trusted=True)
    assert len(tasks) == 1
    tasks.clear()
    # From the old server, update_now alone (no min_version) still does nothing.
    await ingest._handle_response({"update_now": True})
    assert tasks == []


# ── remote access (schoolair-remote) ──────────────────────────────────────────

@pytest.fixture
def helper(monkeypatch, tmp_path):
    """A stand-in for /usr/local/bin/schoolair-remote: prints STATE, logs calls and stdin."""
    log, state = tmp_path / "remote.log", tmp_path / "remote.state"
    state.write_text("wanted")
    script = tmp_path / "schoolair-remote"
    script.write_text(f'#!/bin/bash\necho "$*" >> "{log}"\n'
                      f'case "$1" in status) cat "{state}";; join) cat > "{tmp_path}/stdin"; echo joined;; '
                      f'sleep) sleep 5;; install) echo installed;; esac\n')
    script.chmod(0o755)
    monkeypatch.setattr(ingest, "REMOTE_HELPER", str(script))
    monkeypatch.setattr(ingest, "REMOTE_SUDO", [])
    ingest._remote_busy = False
    calls = lambda: log.read_text().splitlines() if log.exists() else []
    return state, calls, tmp_path


async def _drain():
    import asyncio
    for t in [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
        await t


async def test_check_in_reports_wanted_and_joins_with_the_key(creds, helper, monkeypatch):
    state, calls, tmp = helper
    sent = []
    monkeypatch.setattr(ingest.data_server, "check_in", lambda *a, **k: sent.append(k) or
                        (200, {"config_version": 0, "unchanged": True, "remote_key": "tskey-auth-kX-abc123"}))
    assert await ingest._check_in_once() == 200
    await _drain()
    assert sent[0]["remote"] == "wanted"
    assert calls() == ["status", "join 26A14ABCDE"]
    assert (tmp / "stdin").read_text() == "tskey-auth-kX-abc123\n"      # on stdin, not argv


@pytest.mark.parametrize("state_now,key", [("joined", "tskey-auth-kX-abc123"), ("off", "tskey-auth-kX-abc123"),
                                           ("offline", "tskey-auth-kX-abc123"),
                                           ("wanted", "not-a-key"), ("wanted", None)])
async def test_no_join_unless_wanted_and_given_a_key(creds, helper, monkeypatch, state_now, key):
    state, calls, _ = helper
    state.write_text(state_now)
    reply = {"config_version": 0, "unchanged": True}
    if key:
        reply["remote_key"] = key
    monkeypatch.setattr(ingest.data_server, "check_in", lambda *a, **k: (200, reply))
    await ingest._check_in_once()
    await _drain()
    assert calls() == ["status"]


async def test_without_the_helper_nothing_is_reported(creds, monkeypatch):
    monkeypatch.setattr(ingest, "REMOTE_HELPER", "/nonexistent/schoolair-remote")
    sent = []
    monkeypatch.setattr(ingest.data_server, "check_in", lambda *a, **k: sent.append(k) or (200, {"unchanged": True}))
    await ingest._check_in_once()
    assert sent[0]["remote"] == ""


async def test_an_odd_answer_from_the_helper_is_not_reported(helper):
    state, _, _ = helper
    state.write_text("whatever; rm")
    assert await ingest._remote_status() == ""


async def test_the_off_switch_comes_from_the_check_in_config(helper):
    _, calls, _ = helper
    await ingest._handle_response({"remote_access": False}, trusted=True)
    await _drain()
    await ingest._handle_response({"remote_access": True}, trusted=True)
    await _drain()
    await ingest._handle_response({"remote_access": False})          # old server: ignored
    await _drain()
    assert calls() == ["off", "on"]


async def test_a_stuck_helper_is_stopped(helper):
    rc, out = await ingest._remote("sleep", timeout=0.5)
    assert rc == -1


async def test_no_second_key_while_a_join_runs(helper):
    ingest._remote_busy = True
    try:
        assert await ingest._remote_status() == ""
    finally:
        ingest._remote_busy = False


async def test_a_missing_install_is_retried_once_a_day(helper, monkeypatch):
    state, calls, _ = helper
    state.write_text("missing")
    monkeypatch.setattr(ingest, "_remote_install_at", 0.0)
    assert await ingest._remote_status() == "missing"
    await _drain()
    assert await ingest._remote_status() == "missing"      # same day: no second try
    await _drain()
    assert calls() == ["status", "install", "status"]
    monkeypatch.setattr(ingest, "_remote_install_at", ingest._time_mod.monotonic() - 25 * 3600)
    await ingest._remote_status()
    await _drain()
    assert calls()[-1] == "install"


async def test_offline_is_reported_as_such(creds, helper, monkeypatch):
    state, _, _ = helper
    state.write_text("offline")
    sent = []
    monkeypatch.setattr(ingest.data_server, "check_in", lambda *a, **k: sent.append(k) or (200, {"unchanged": True}))
    await ingest._check_in_once()
    assert sent[0]["remote"] == "offline"


# ── the flower's position in the check-in (tag page) ─────────────────────────

@pytest.fixture
def flower_cal(monkeypatch, tmp_path):
    """A calibration.json the way the flower writes it, and a running service."""
    import mqtt_publish
    cal = tmp_path / "calibration.json"
    monkeypatch.setattr(mqtt_publish, "FLOWER_CAL", str(cal))
    monkeypatch.setattr(mqtt_publish, "WIRING_FAULT", str(tmp_path / "no-fault"))
    monkeypatch.setattr(mqtt_publish, "flower_service_state", lambda: "active")

    def write(state="known", mm=64.12, activity=None, mtime=1797498000):   # 2026-12-17T09:00:00Z
        d = {"position_state": state, "current_position_mm": mm}
        if activity:
            d["activity"] = activity
        cal.write_text(json.dumps(d))
        os.utime(cal, (mtime, mtime))
    return write


def test_flower_at_rest(flower_cal):
    flower_cal()
    assert ingest._flower() == {"state": "known", "height_mm": 64.1, "activity": "",
                                "moved_at": "2026-12-17T09:00:00+00:00"}


def test_flower_moving_has_no_rest_time(flower_cal):
    flower_cal(state="moving", activity="homing")
    assert ingest._flower() == {"state": "moving", "activity": "homing"}


def test_flower_stopped_service(flower_cal, monkeypatch):
    import mqtt_publish
    flower_cal()
    monkeypatch.setattr(mqtt_publish, "flower_service_state", lambda: "failed")
    f = ingest._flower()
    assert f["state"] == "failed" and f["activity"] == "" and f["height_mm"] == 64.1


def test_no_flower_no_fields(monkeypatch, tmp_path):
    import mqtt_publish
    monkeypatch.setattr(mqtt_publish, "FLOWER_CAL", str(tmp_path / "none.json"))
    assert ingest._flower() == {}


async def test_check_in_carries_the_flower(creds, monkeypatch, flower_cal):
    kw = []
    monkeypatch.setattr(ingest.data_server, "check_in", lambda *a, **k: kw.append(k) or (200, {"config_version": 0, "unchanged": True}))
    monkeypatch.setattr(ingest, "_handle_response", AsyncMock())
    flower_cal()
    await ingest._check_in_once()
    assert kw[0]["flower"]["height_mm"] == 64.1 and kw[0]["flower"]["moved_at"]


@pytest.mark.parametrize("before,now,send", [
    ({"state": "moving", "activity": "nod"}, {"state": "known", "activity": ""}, True),     # came to rest
    ({"state": "known", "activity": ""}, {"state": "known", "activity": ""}, False),        # still at rest
    ({"state": "known", "activity": ""}, {"state": "moving", "activity": "moving"}, False), # set off
    ({"state": "known", "activity": ""}, {"state": "failed", "activity": ""}, True),        # service failed
    ({"state": "known", "activity": ""}, {"state": "wiring fault", "activity": ""}, True),
    ({"state": "known", "activity": ""}, {}, False),                                        # file gone
])
def test_when_the_flower_watch_checks_in(before, now, send):
    assert ingest._flower_settled(before, now) is send


async def test_flower_watch_checks_in_once_a_minute_at_most(monkeypatch):
    """At rest 20 s after the last check-in: it waits out the minute, then sends
    one; standing still after that sends nothing more."""
    class Done(BaseException):          # not an Exception: the loop's guard lets it through
        pass
    states = iter([{"state": "moving", "activity": "nod"},     # at start
                   {"state": "known", "activity": ""},         # comes to rest -> check in
                   {"state": "known", "activity": ""},         # read again after the check-in
                   {"state": "known", "activity": ""}])        # still at rest -> nothing
    monkeypatch.setattr(ingest, "_flower", lambda: next(states))
    slept, sent = [], []

    async def fake_sleep(s):
        slept.append(s)
        if len(slept) > 3:
            raise Done()

    async def fake_check_in():
        sent.append(1)
        return 200
    monkeypatch.setattr(ingest.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(ingest, "_check_in_once", fake_check_in)
    monkeypatch.setattr(ingest._time_mod, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(ingest, "_last_check_in", 980.0)   # a check-in 20 s ago
    with pytest.raises(Done):
        await ingest._flower_watch_loop()
    assert sent == [1]
    assert slept == [ingest.FLOWER_WATCH_S, 40.0, ingest.FLOWER_WATCH_S, ingest.FLOWER_WATCH_S]
