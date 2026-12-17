"""data_server.py — a flower registered with a device id + token (creds 2).

Since 2026-12 a flower is registered by the install page (schoolair.org/install):
the page calls Supabase's register-unit as the school's coordinator and hands the
flower finished credentials over Bluetooth, {device_id, token}. The flower then
talks to two places, neither of them Oded's old server:

  Supabase unit-check-in   its instructions (schoolair docs/unit-check-in.md):
                           at start-up, every 15 minutes, and straight after the
                           Bluetooth registration (the install page's "Is it up?"
                           waits for that first check-in).
  data.schoolair.org       its readings, POST /apiV0/measurements/<device_id>
                           (SchoolAir/dataserver data-contract.md §3).

Both take the token as `Authorization: Bearer`. The credentials live in the app's
.env (DEVICE_ID=, AUTH_TOKEN=, mode 0600). AUTH_TOKEN is what every service
already reads as "registered".

Standard library only: the wizard (system python) and the telemetry service
(the app's venv) both use it.
"""

import json
import os
import re
import urllib.error
import urllib.request

# The 2 in the Bluetooth Status "creds": the flower takes {device_id, token}.
CREDS_VERSION = 2

SUPABASE_FUNCTIONS_URL = os.getenv("SCHOOLAIR_SUPABASE_FUNCTIONS_URL",
                                   "https://gzbuvywxrzcovqohmbol.supabase.co/functions/v1").rstrip("/")
DATA_SERVER_URL = os.getenv("SCHOOLAIR_DATA_SERVER_URL", "https://data.schoolair.org").rstrip("/")
CHECK_IN_URL = f"{SUPABASE_FUNCTIONS_URL}/unit-check-in"
CHECK_IN_EVERY_S = 15 * 60
TIMEOUT_S = 15

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

# The data server's nine named values (data-contract.md §3). The SEN6x's NOx
# index goes in no2, which the contract describes as "the sensor's index, 0-500".
NAMED = {"temp": "temp", "humidity": "humidity", "co2": "co2",
         "pm10": "pm10", "pm25": "pm25", "pm40": "pm40", "pm100": "pm100",
         "voc": "voc", "nox": "no2"}
# The bounds of data / metadata / status (data-contract.md §3): kept well inside.
MAX_ENTRIES = 32
MAX_TEXT = 128


def valid_device_id(device_id) -> bool:
    return isinstance(device_id, str) and bool(UUID_RE.match(device_id))


def measurement_url(device_id: str) -> str:
    return f"{DATA_SERVER_URL}/apiV0/measurements/{device_id}"


def _number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _small(value, depth: int = 0):
    """A copy of value inside the data server's bounds (3 levels, 32 entries,
    128-character strings), or None when nothing fits."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:MAX_TEXT]
    if depth >= 2:
        return None
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:MAX_ENTRIES]:
            v = _small(v, depth + 1)
            if v is not None:
                out[str(k)[:MAX_TEXT]] = v
        return out or None
    if isinstance(value, (list, tuple)):
        out = [x for x in (_small(v, depth + 1) for v in list(value)[:MAX_ENTRIES]) if x is not None]
        return out or None
    return None


def to_measurement(reading: dict) -> dict:
    """One reading as ingest keeps it ({"recorded_at", "data": {"sen6x": {...},
    <aux sensor>: {...}}, "is_aggregated"?, "severity"?}) → one reading of the
    data server's upload. The SEN6x's values become the named columns; the other
    sensors go in "data" under their own names; how the reading was made goes in
    "metadata". A value the sensor didn't give is left out, never sent as a number."""
    data = reading.get("data") or {}
    out = {"recorded_at": reading["recorded_at"]}
    sen6x = data.get("sen6x") if isinstance(data.get("sen6x"), dict) else {}
    for ours, theirs in NAMED.items():
        v = _number(sen6x.get(ours))
        if v is not None:
            out[theirs] = v
    extra = {k: v for k, v in data.items() if k != "sen6x"}
    extra = _small(extra)
    if extra:
        out["data"] = extra
    meta = {}
    if reading.get("is_aggregated"):
        meta["aggregated"] = True          # an hourly mean of readings kept offline
    if reading.get("severity"):
        meta["severity"] = reading["severity"]
    if meta:
        out["metadata"] = meta
    return out


def upload_body(readings: list, firmware: str, uptime_s, setup_name: str = "") -> dict:
    status = {"firmware": firmware}
    if isinstance(uptime_s, (int, float)):
        status["uptime_s"] = int(uptime_s)
    if setup_name:
        status["setup_name"] = setup_name[:60]
    return {"readings": [to_measurement(r) for r in readings], "status": status}


def check_in_headers(device_id: str, token: str, unit_code: str,
                     firmware: str = "", channel: str = "", hardware: str = "",
                     wiring: str = "") -> dict:
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
         "X-Device-Id": device_id, "X-Unit-Code": unit_code}
    for name, value in (("X-Firmware", firmware), ("X-Channel", channel), ("X-Hardware", hardware),
                        ("X-Wiring", wiring)):
        if value:
            h[name] = value
    return h


def check_in(device_id: str, token: str, unit_code: str, have: int = 0,
             firmware: str = "", channel: str = "", hardware: str = "",
             timeout: float = TIMEOUT_S, remote: str = "",
             wiring: str = "", flower: "dict | None" = None) -> "tuple[int, dict | None]":
    """POST unit-check-in. Returns (HTTP status, reply) — status 0 when Supabase
    could not be reached at all. 401: the token isn't this series' (or the series
    isn't active, or it is registered to another flower).

    remote: the flower's remote access (schoolair-remote status). "wanted" asks
    for a one-off key, which comes back as reply["remote_key"].

    wiring: hardware_record.wiring_summary(): "ok", fault codes such as
    "IN4-open,sensor", or "" (not checked yet, left out).

    flower: where the stem is, for the tag page (ingest._flower()): {"state",
    "height_mm", "activity", "moved_at"}. Left out on a Pi without a flower."""
    body = {"have": int(have)}
    if remote:
        body["remote"] = remote
    if flower:
        body["flower"] = flower
    req = urllib.request.Request(
        CHECK_IN_URL, method="POST",
        data=json.dumps(body).encode(),
        headers=check_in_headers(device_id, token, unit_code, firmware, channel, hardware, wiring))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None
    try:
        reply = json.loads(body)
    except ValueError:
        return status, None
    return status, reply if isinstance(reply, dict) else None


def reachable(timeout: float = 10) -> bool:
    """The data server's /health answers: this network reaches SchoolAir."""
    try:
        with urllib.request.urlopen(f"{DATA_SERVER_URL}/health", timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def directives(config: dict) -> dict:
    """The check-in's config (keyed with the old ingest-reply names,
    docs/unit-check-in.md) → the reply shape ingest's handlers already know.
    No Wi-Fi ever comes this way (wifi_push is dropped), and criteria is unused
    since 2.3.38."""
    if not isinstance(config, dict):
        return {}
    out = {}
    schedule = config.get("schedule")
    if isinstance(schedule, dict):
        if "active_start" in schedule and "active_end" in schedule:
            out["schedule"] = {"active_start": schedule["active_start"], "active_end": schedule["active_end"]}
        elif isinstance(schedule.get("active"), str) and "-" in schedule["active"]:
            start, end = (p.strip() for p in schedule["active"].split("-", 1))
            out["schedule"] = {"active_start": start, "active_end": end}
    update = config.get("update")
    if config.get("update_now") is True or (isinstance(update, dict) and update.get("now") is True):
        out["update_now"] = True
    for key in ("redetect", "bluetooth", "mqtt"):
        if key in config:
            out[key] = config[key]
    if isinstance(config.get("remote_access"), bool):     # staff's off-switch, per flower
        out["remote_access"] = config["remote_access"]
    return out
