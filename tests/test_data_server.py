"""tests/test_data_server.py — a flower registered with a device id + token
(creds 2): its readings in the data server's shape, and its check-in."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import data_server as ds

DEV = "0b7c4f0e-1d2a-4c3b-9e8f-123456789abc"


def test_sen6x_values_become_the_named_columns():
    m = ds.to_measurement({"recorded_at": "2026-12-07T10:00:00+00:00",
                           "data": {"sen6x": {"measured_at": "x", "temp": 21.4, "humidity": 48, "co2": 612,
                                              "pm10": 3.1, "pm25": 4.0, "pm40": 4.6, "pm100": 4.9,
                                              "voc": 101, "nox": 1}}})
    assert m == {"recorded_at": "2026-12-07T10:00:00+00:00", "temp": 21.4, "humidity": 48, "co2": 612,
                 "pm10": 3.1, "pm25": 4.0, "pm40": 4.6, "pm100": 4.9, "voc": 101, "no2": 1}


def test_missing_values_are_absent_not_numbers():
    m = ds.to_measurement({"recorded_at": "t", "data": {"sen6x": {"co2": None, "temp": True, "voc": "?"}}})
    assert m == {"recorded_at": "t"}
    assert ds.to_measurement({"recorded_at": "t", "data": {}}) == {"recorded_at": "t"}


def test_other_sensors_go_in_data_and_how_it_was_made_in_metadata():
    m = ds.to_measurement({"recorded_at": "t", "is_aggregated": True, "severity": 2,
                           "data": {"sen6x": {"co2": 500}, "bme280": {"pressure": 1013.2}}})
    assert m["co2"] == 500 and m["data"] == {"bme280": {"pressure": 1013.2}}
    assert m["metadata"] == {"aggregated": True, "severity": 2}


def test_data_stays_inside_the_servers_bounds():
    big = {f"s{i}": {"v": "x" * 500, "deep": {"deeper": {"deepest": 1}}} for i in range(50)}
    d = ds.to_measurement({"recorded_at": "t", "data": big})["data"]
    assert len(d) == 32
    assert all(len(v["v"]) == 128 for v in d.values())
    assert all("deep" not in v for v in d.values())      # nested past the limit: left out


def test_upload_body_carries_the_status():
    b = ds.upload_body([{"recorded_at": "t", "data": {}}], "2.3.46", 1234.7, "Room 12")
    assert b == {"readings": [{"recorded_at": "t"}],
                 "status": {"firmware": "2.3.46", "uptime_s": 1234, "setup_name": "Room 12"}}
    assert "setup_name" not in ds.upload_body([], "2.3.46", None)["status"]


def test_measurement_url():
    assert ds.measurement_url(DEV) == f"https://data.schoolair.org/apiV0/measurements/{DEV}"


def test_device_ids_are_uuids():
    assert ds.valid_device_id(DEV) and not ds.valid_device_id("") and not ds.valid_device_id("abc")


def test_directives_keep_the_old_reply_names():
    d = ds.directives({"schedule": {"active": "07:00-19:00", "days": "1-5"}, "update": {"now": True},
                       "redetect": "r1", "bluetooth": {"id": "b1", "minutes": 10},
                       "wifi_push": [{"ssid": "x", "password": "y"}], "criteria": {"a": 1}})
    assert d == {"schedule": {"active_start": "07:00", "active_end": "19:00"}, "update_now": True,
                 "redetect": "r1", "bluetooth": {"id": "b1", "minutes": 10}}
    assert ds.directives({"schedule": {"active_start": "08:00", "active_end": "16:00"}}) == \
        {"schedule": {"active_start": "08:00", "active_end": "16:00"}}
    assert ds.directives(None) == {} and ds.directives({}) == {}
    assert ds.directives({"remote_access": False}) == {"remote_access": False}
    assert ds.directives({"remote_access": "no"}) == {}


# ── check-in against a stand-in for Supabase ──────────────────────────────────

class _FakeSupabase(BaseHTTPRequestHandler):
    seen = []
    answer = (200, {"config_version": 3, "config": {}})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _FakeSupabase.seen.append((self.path, dict(self.headers), json.loads(body)))
        code, reply = _FakeSupabase.answer
        out = json.dumps(reply).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def supabase(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _FakeSupabase)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(ds, "CHECK_IN_URL", f"http://127.0.0.1:{srv.server_port}/functions/v1/unit-check-in")
    _FakeSupabase.seen = []
    yield _FakeSupabase
    srv.shutdown()


def test_check_in_sends_the_contract(supabase):
    status, reply = ds.check_in(DEV, "tok", "26A14ABCDE", 2, firmware="2.3.46", channel="stable", hardware="flower")
    assert status == 200 and reply == {"config_version": 3, "config": {}}
    path, headers, body = supabase.seen[0]
    assert path == "/functions/v1/unit-check-in" and body == {"have": 2}
    assert headers["Authorization"] == "Bearer tok"
    assert headers["X-Device-Id"] == DEV and headers["X-Unit-Code"] == "26A14ABCDE"
    assert headers["X-Firmware"] == "2.3.46" and headers["X-Channel"] == "stable" and headers["X-Hardware"] == "flower"


def test_check_in_reports_the_wiring_check_only_once_there_is_one(supabase):
    ds.check_in(DEV, "tok", "26A14ABCDE", 2, wiring="IN4-open,sensor")
    ds.check_in(DEV, "tok", "26A14ABCDE", 2)
    assert supabase.seen[0][1]["X-Wiring"] == "IN4-open,sensor"
    assert "X-Wiring" not in supabase.seen[1][1]


def test_check_in_refused(supabase):
    supabase.answer = (401, {"error": "not recognised"})
    try:
        assert ds.check_in(DEV, "bad", "26A14ABCDE") == (401, None)
    finally:
        supabase.answer = (200, {"config_version": 3, "config": {}})


def test_check_in_unreachable(monkeypatch):
    monkeypatch.setattr(ds, "CHECK_IN_URL", "http://127.0.0.1:9/unit-check-in")
    assert ds.check_in(DEV, "t", "26A14ABCDE", timeout=2) == (0, None)


def test_check_in_asks_for_remote_access_only_when_told(supabase):
    ds.check_in(DEV, "tok", "26A14ABCDE", 2, remote="wanted")
    ds.check_in(DEV, "tok", "26A14ABCDE", 2)
    assert supabase.seen[0][2] == {"have": 2, "remote": "wanted"}
    assert supabase.seen[1][2] == {"have": 2}


def test_check_in_carries_the_flower_only_when_there_is_one(supabase):
    flower = {"state": "known", "height_mm": 64.1, "activity": "", "moved_at": "2026-12-17T09:00:00+00:00"}
    ds.check_in(DEV, "tok", "26A14ABCDE", 2, flower=flower)
    ds.check_in(DEV, "tok", "26A14ABCDE", 2, flower={})
    assert supabase.seen[0][2] == {"have": 2, "flower": flower}
    assert supabase.seen[1][2] == {"have": 2}
