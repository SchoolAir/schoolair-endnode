"""tests/jobs/test_ingest_data_server.py

A flower registered with a device id + token (creds 2, data_server.py): its
readings go to data.schoolair.org, its instructions come from unit-check-in.
A flower registered the old way (NEW_AUTH_TOKEN) is unchanged.
"""

import json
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
