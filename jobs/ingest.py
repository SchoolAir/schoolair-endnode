"""jobs/ingest.py

Write-through pipeline with local fallback and server-controlled backlog drain:

  Read loop   — samples the sensors every SAMPLE_SECONDS and publishes each
                sample locally (state.set → /run/schoolair/latest.json), so
                services on this Pi such as the wilting flower follow the room
                within seconds. Every READ_ACTIVE_SECONDS (active window) or
                READ_IDLE_SECONDS (outside it), aligned to the device's upload
                offset, the mean of that interval's samples becomes the one
                reading to upload, and _live_event is signalled. Sampling faster
                does not upload more often.

  Upload loop — on each live reading: POSTs immediately to the server with
                the current backlog count; falls back to SQLite on failure.
                On success, drains any SQLite backlog using the server-granted
                credit_bytes, pacing between batches with recommended_delay_seconds.
                A new live reading interrupts the drain sleep and is sent first;
                the drain then resumes with the freshly returned credit.

  NTP task    — monitors wall-clock divergence from the monotonic projection.
                On first NTP step fires a one-time bulk timestamp correction
                on SQLite readings taken before sync was established.

Before anything talks to the server, ingest_loop() checks that this card
belongs to this Pi (device_identity.enforce). If it doesn't, readings go on
(kept in SQLite) but nothing is sent, and the wizard is started in AP mode so
the device can be re-registered.
"""

import asyncio
import json
import os
import re
import random
import time as _time_mod
from datetime import datetime, timezone, timedelta, time
from pathlib import Path
import httpx
from dotenv import load_dotenv
from services.sensor import (read_sensor, average_readings, probe_aux_sensors,
                             read_aux_sensor, set_temperature_offset, SENSOR_REGISTRY)
import db.queue as queue
import device_identity
import hardware_record
import mqtt_server_config
import data_server
from atomic_file import write_atomic
import jobs.aggregate as aggregate
from jobs.incident import IncidentDetector, load_config as load_incident_config
from jobs.demo import DemoSwitch, load_config as load_demo_config
import state

load_dotenv()

LED_STATE_FILE = "/run/schoolair-led-state"


def _set_led_state(state: str) -> None:
    """Best-effort status-LED signal — led_status.py renders the pattern;
    this just writes the current word. Never let a missing/unwritable
    state file (e.g. outdoor units, or led_status.py not started yet)
    affect real ingest behavior."""
    try:
        with open(LED_STATE_FILE, "w") as f:
            f.write(state)
    except OSError:
        pass


def _get_led_state() -> "str | None":
    """Current word in the LED state file, or None if there isn't one (outdoor
    units, or led_status.py not started). Only used to decide whether the LED is
    still waiting for confirmation — see _connectivity_ping_loop()."""
    try:
        with open(LED_STATE_FILE) as f:
            return f.read().strip()
    except OSError:
        return None


# True from a failed SEN6x read until the next good one. While it is set the LED
# keeps "no_sensor": uploading the interval's earlier samples, or a server
# ping, must not turn a failing sensor back into "ok".
_sensor_failing = False


def _set_led_ok() -> None:
    if not _sensor_failing:
        _set_led_state("ok")


# Held by the registration wizard for the whole of a connect-and-register attempt
# (see registration_wizard/wizard.py run_registration). While it exists the wizard
# owns the LED ("thinking" is its own), so don't second-guess it.
WIZARD_BUSY_FILE = "/run/schoolair-wizard-busy"

_PING_RECHECK_S = 15       # while the LED is "thinking": ping again this often (each check is one RAM read)...
_PING_RETRY_MAX_S = 300    # ...backing off (doubling) up to this if the server keeps refusing


PENDING_UPDATE_FILE = "/var/lib/schoolair/update-pending.json"


def _confirm_update_if_pending() -> None:
    """A successful upload is proof the just-applied OTA update actually
    works end-to-end — clear schoolair-update-watchdog.timer's pending
    marker so it doesn't auto-revert this version after its deadline. See
    schoolair_setup.sh (writes the marker) and schoolair_rollback.sh (the
    watchdog that reads it)."""
    try:
        os.remove(PENDING_UPDATE_FILE)
        print("[OTA] Update confirmed working — rollback watchdog disarmed")
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"[OTA] Warning: could not clear pending-update marker: {e}")

VERSION = "2.3.54"


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def _version_is_older_than(min_version: str) -> bool:
    try:
        return _version_tuple(VERSION) < _version_tuple(min_version)
    except (ValueError, AttributeError):
        return False

_PRIMARY_SERVER_URL   = os.getenv("NEW_SERVER_URL", "").rstrip("/")


def _device_id() -> str:
    """The data-server series this flower uploads to (creds 2, data_server.py);
    "" for a flower registered the old way (NEW_AUTH_TOKEN, Oded's server)."""
    d = os.getenv("DEVICE_ID", "").strip()
    return d if data_server.valid_device_id(d) else ""


def _data_mode() -> bool:
    return bool(_device_id() and os.getenv("AUTH_TOKEN", "").strip())


def _upload_token() -> str:
    return os.getenv("AUTH_TOKEN" if _data_mode() else "NEW_AUTH_TOKEN", "").strip()

_PRIMARY_INGEST_URL   = os.getenv("NEW_INGEST_URL", f"{_PRIMARY_SERVER_URL}/aqc/v1/ingest") if _PRIMARY_SERVER_URL else ""

# Upload intervals: one reading goes to the server per interval (not
# user-configurable; env vars for testing only). The names predate sampling,
# when every read was also an upload.
READ_ACTIVE_SECONDS   = int(os.getenv("READ_INTERVAL_ACTIVE",  300))   # 5 min
READ_IDLE_SECONDS     = int(os.getenv("READ_INTERVAL_IDLE",    900))   # 15 min

# Local sample interval: how often the sensor is read and latest.json updated.
# Samples between two uploads are averaged into that upload. At or above the
# upload interval, every sample is an upload again (the original behaviour).
SAMPLE_SECONDS        = int(os.getenv("SAMPLE_INTERVAL",        15))   # 15 s (was 60 until 2.3.20; Martin, 2026-10-02)

# Upload stagger: a random offset per unit, so units don't all upload at once
DRAIN_JITTER_MAX      = int(os.getenv("DRAIN_JITTER_MAX",       120))  # fallback jitter cap

SETTINGS_PATH = Path("config/settings.json")

DEFAULT_SETTINGS = {"active_window": {"start": "07:00", "end": "16:00"}}

MAX_ACTIVE_HOURS = 9

NTP_CORRECTED_KEY    = "ntp_clock_corrected"
NTP_STEP_THRESHOLD_S = 30  # divergence above this (seconds) indicates an NTP step

# ── Upload state ──────────────────────────────────────────────────────────────

_samples:           list[dict]    = []     # this upload interval's samples, oldest first
_demo_in_window:    bool          = False  # demo mode was on at a sample this interval: the upload says data.mode = "demo"
_last_kept_mono:    float | None  = None   # when the last sample went into _samples (monotonic)
_incident:          IncidentDetector = IncidentDetector()   # reconfigured from settings.json in ingest_loop()
_demo:              DemoSwitch = DemoSwitch()                 # /run/schoolair/demo; see jobs/demo.py
_pending_live:      dict | None   = None   # reading ready to POST (set by _run_read)
_live_event:        asyncio.Event | None = None  # signalled when _pending_live is ready
_credit_bytes:      int   = 0              # server-granted byte budget; always overwritten
_recommended_delay: float = 0.0            # seconds to wait between drain batches

# ── Settings state ────────────────────────────────────────────────────────────

_settings:        dict             = {}    # live settings; updated by server schedule pushes
_settings_event:  asyncio.Event | None = None  # fired when active_window changes mid-sleep

# ── Identity lockout ──────────────────────────────────────────────────────────

# Set by ingest_loop() when this card belongs to a different Pi: from then on
# nothing is sent to the server until a re-registration restarts the service.
_identity_locked = False

# ── OTA state ─────────────────────────────────────────────────────────────────

_update_in_progress = False

# ── NTP correction state ──────────────────────────────────────────────────────

_ntp_fake_wall: datetime | None = None   # wall-clock value recorded at service start
_ntp_mono_ref:  float    | None = None   # monotonic value recorded at service start


# ── Settings ──────────────────────────────────────────────────────────────────


def _parse_hhmm(hhmm: str) -> time:
    h, m = map(int, hhmm.split(":"))
    return time(h, m)


def _window_hours(window: dict) -> float:
    start = _parse_hhmm(window["start"])
    end   = _parse_hhmm(window["end"])
    s = start.hour + start.minute / 60
    e = end.hour   + end.minute   / 60
    return (e - s) % 24


def _in_active_window(settings: dict, now: time | None = None) -> bool:
    if now is None:
        now = datetime.now(timezone.utc).time()
    w = settings["active_window"]
    start, end = _parse_hhmm(w["start"]), _parse_hhmm(w["end"])
    if start <= end:
        return start <= now < end
    return (now >= start) or (now < end)


def load_settings() -> dict:
    if not SETTINGS_PATH.exists():
        print("settings.json not found — using defaults")
        return dict(DEFAULT_SETTINGS)
    try:
        return json.loads(SETTINGS_PATH.read_text())
    except json.JSONDecodeError:
        print("settings.json is malformed — using defaults")
        return dict(DEFAULT_SETTINGS)


TEMP_OFFSET_KEY = "temp_offset_c"


def _temperature_offset(settings: dict) -> float:
    """This unit's SEN6x temperature correction in °C: settings.json
    "temp_offset_c" (e.g. -4.7 when the sensor reads 4.7 °C high in its dock),
    default 0. settings.json survives updates, so it is set once per unit:
    edit the file and restart schoolair. Anything that isn't a number between
    -20 and 20 is ignored (0), so a typo can't wreck the readings."""
    value = settings.get(TEMP_OFFSET_KEY, 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not -20 <= value <= 20:
        print(f"[settings] {TEMP_OFFSET_KEY}={value!r} ignored — needs a number of °C between -20 and 20")
        return 0.0
    return float(value)


def _ensure_drain_jitter(settings: dict) -> int:
    """Return the persisted upload jitter offset for this device.

    If drain_jitter_seconds is already in settings it is used unchanged —
    making migration to server-assigned offsets easy (write the value into
    settings.json).  If absent a random offset is generated, saved, and returned.
    """
    if "drain_jitter_seconds" in settings:
        return int(settings["drain_jitter_seconds"])
    jitter = random.randint(0, DRAIN_JITTER_MAX)
    settings["drain_jitter_seconds"] = jitter
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(SETTINGS_PATH, json.dumps(settings, indent=2))
    print(f"[upload] jitter slot assigned: {jitter}s — saved to {SETTINGS_PATH}")
    return jitter


def _get_upload_offset(settings: dict) -> int:
    """Return upload offset in seconds.

    Prefers server-assigned UPLOAD_OFFSET from .env (written at provisioning).
    Falls back to locally-generated jitter stored in settings.json.
    """
    env_val = os.getenv("UPLOAD_OFFSET", "").strip()
    if env_val.lstrip("-").isdigit():
        return int(env_val)
    return _ensure_drain_jitter(settings)


_VALID_BOUNDARY_MINUTES = {0, 15, 30, 45}


def validate_settings(settings: dict):
    window = settings["active_window"]
    hours = _window_hours(window)
    if hours > MAX_ACTIVE_HOURS:
        raise SystemExit(
            f"Config error: active window is {hours:.1f}h, "
            f"max allowed is {MAX_ACTIVE_HOURS}h. Edit config/settings.json."
        )
    for key in ("start", "end"):
        t = _parse_hhmm(window[key])
        if t.minute not in _VALID_BOUNDARY_MINUTES:
            raise SystemExit(
                f"Config error: active_window.{key} ({window[key]}) must be on a "
                f"15-minute boundary (:00, :15, :30, or :45). Edit config/settings.json."
            )


def current_read_interval(settings: dict, now: time | None = None) -> int:
    return READ_ACTIVE_SECONDS if _in_active_window(settings, now) else READ_IDLE_SECONDS


def _seconds_to_next_boundary(interval: int, offset: int = 0, now: datetime | None = None) -> float:
    """Seconds until the next upload boundary for this device.

    offset shifts the boundary grid so devices within an organisation are
    staggered.  offset=0 aligns to the Unix epoch (same as before).
    """
    if now is None:
        now = datetime.now(timezone.utc)
    past = (now.timestamp() - offset) % interval
    return float(interval - past)


# ── HTTP helpers ──────────────────────────────────────────────────────────────


CHANNEL_FILE = "/etc/schoolair-channel"


def _channel() -> str:
    """Which branch this unit follows: "dev" (bench units, self-updating from
    the dev branch hourly) or "stable" (school units, moved by the server's
    min_version). Missing file = stable. Reported so the server can tell."""
    try:
        with open(CHANNEL_FILE) as f:
            return "dev" if f.read().strip() == "dev" else "stable"
    except OSError:
        return "stable"


UNIT_TYPE_FILE = "/etc/schoolair-unit-type"
FLOWER_MARKER = "/etc/schoolair-flower-fitted"
REDETECT_DONE_FILE = "/var/lib/schoolair-redetect-done"
BLUETOOTH_DONE_FILE = "/var/lib/schoolair-bluetooth-done"
BLUETOOTH_MAX_MINUTES = 60
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _hardware() -> str:
    """What this unit found it is: "indoor+flower", "indoor", "outdoor" or
    "unknown" (detect_unit_type.sh / detect_flower.sh). Reported so the server
    can tell, and can ask for a re-check (see _maybe_redetect)."""
    try:
        with open(UNIT_TYPE_FILE) as f:
            unit = f.read().strip()
    except OSError:
        return "unknown"
    if unit not in ("indoor", "outdoor"):
        return "unknown"
    if unit == "indoor" and os.path.exists(FLOWER_MARKER):
        return "indoor+flower"
    return unit


def _wiring() -> str:
    """The wiring check's one-line answer for the check-in: "ok", fault codes
    ("IN4-open,sensor"), or "" when nothing was checked (hardware_record.py,
    "Wiring faults"). Never lets a bad record stop a check-in."""
    try:
        return hardware_record.wiring_summary()
    except Exception:
        return ""


def _redetect_done() -> str:
    """Id of the server's last re-check request this unit carried out, or ""."""
    return _read_done(REDETECT_DONE_FILE)


def _bluetooth_done() -> str:
    """Id of the server's last Bluetooth request this unit carried out, or ""."""
    return _read_done(BLUETOOTH_DONE_FILE)


def _read_done(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _auth_headers() -> dict:
    """Headers for every call to the primary server.

    Since 2026-09-23 the server binds each token to the MAC it was registered
    with (schoolair-server deviceAuth.ts): a request without a valid
    X-Device-Mac is a 401 before the token is even looked at, and a CPU serial,
    when sent, must match the one on file. Both are read live, the same values
    device_identity.enforce() locks the card to. Unknown values are left out
    rather than sent as garbage.
    """
    headers = {
        "Authorization":      f"Bearer {os.getenv('NEW_AUTH_TOKEN', '').strip()}",
        "Content-Type":       "application/json",
        "X-Schoolair-Version": VERSION,
        "X-Schoolair-Channel": _channel(),   # "dev" or "stable"; see schoolair-dev-update
        "X-Schoolair-Hardware": _hardware(),
    }
    done = _redetect_done()
    if done:
        headers["X-Schoolair-Redetect-Done"] = done
    done = _bluetooth_done()
    if done:
        headers["X-Schoolair-Bluetooth-Done"] = done
    mac, serial = device_identity.read_mac(), device_identity.read_cpu_serial()
    if mac != device_identity.UNKNOWN:
        headers["X-Device-Mac"] = mac
    if serial != device_identity.UNKNOWN:
        headers["X-Device-Cpu-Serial"] = serial
    return headers


async def _try_post(
    readings: list[dict],
    backlog_count: int,
    bpr: int | None = None,
    timeout: float = 3.0,
) -> dict | None:
    """POST readings to the primary server. Returns parsed response or None on failure.

    Request body:
      readings        — always an array; single element for live readings
      backlog_readings — count still in SQLite after this batch (0 = no backlog)
      bytes_per_reading — serialised size of one reading; present only when backlog > 0
      hardware        — the hardware record (hardware_record.py), when it changed
                        since the server last accepted it
    """
    global _hw_sent
    if _identity_locked:
        return None
    if _data_mode():
        return await _post_data_server(readings, timeout)
    body: dict = {"readings": readings, "backlog_readings": backlog_count}
    if backlog_count > 0 and bpr is not None:
        body["bytes_per_reading"] = bpr

    wifi_state   = _load_wifi_state()
    pending_acks = wifi_state.get("pending_acks", [])
    if pending_acks:
        body["wifi_acks"] = pending_acks
    hardware, hardware_text = _hardware_for_upload()
    if hardware:
        body["hardware"] = hardware

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            res = await client.post(
                _PRIMARY_INGEST_URL,
                headers=_auth_headers(),
                json=body,
            )
        if res.status_code == 401:
            print("Ingest failed: auth token rejected.")
            _maybe_trigger_update_from_error(res)
            return None
        try:
            res.raise_for_status()
        except httpx.HTTPStatusError:
            print(f"Ingest failed: server returned {res.status_code}")
            _maybe_trigger_update_from_error(res)
            return None

        if pending_acks:
            wifi_state["pending_acks"] = []
            _save_wifi_state(wifi_state)
        if hardware_text:
            _hw_sent = hardware_text

        return res.json()

    except (httpx.ConnectError, httpx.TimeoutException):
        return None
    except Exception as e:
        print(f"Ingest POST error: {e}")
        return None


STATUS_FILE = os.getenv("SCHOOLAIR_STATUS_FILE", "/home/admin/.config/schoolair/status.json")


def _setup_name() -> str:
    """The room name the install page gave (status.json asset_name)."""
    try:
        return str(json.loads(Path(STATUS_FILE).read_text()).get("asset_name") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _uptime_s() -> "float | None":
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


async def _post_data_server(readings: list[dict], timeout: float) -> dict | None:
    """POST readings to data.schoolair.org (data-contract.md §3). Returns only
    the backlog pacing of its reply (credit_bytes, recommended_delay_seconds):
    nothing else in it is an instruction for a Pi flower — its firmware
    announcement especially is ignored (updates come from GitHub)."""
    body = data_server.upload_body(readings, VERSION, _uptime_s(), _setup_name())
    try:
        async with httpx.AsyncClient(timeout=max(timeout, 10.0)) as client:
            res = await client.post(
                data_server.measurement_url(_device_id()),
                headers={"Authorization": f"Bearer {_upload_token()}",
                         "Content-Type": "application/json",
                         "X-Schoolair-Version": VERSION},
                json=body,
            )
        if res.status_code in (401, 403):
            print(f"Upload refused by the data server (HTTP {res.status_code}): token or device id not accepted.")
            return None
        if res.status_code == 429:
            print(f"Upload held by the data server (429, retry after {res.headers.get('Retry-After', '?')} s)")
            return None
        if not res.is_success:
            print(f"Upload failed: data server returned {res.status_code}")
            return None
        try:
            reply = res.json()
        except ValueError:
            reply = {}
        if not isinstance(reply, dict):
            reply = {}
        if reply.get("rejected"):
            print(f"[upload] data server set aside: {json.dumps(reply.get('rejected'))[:300]}")
        if reply.get("out_of_range"):
            print(f"[upload] values out of range: {json.dumps(reply.get('out_of_range'))[:300]}")
        return {k: reply[k] for k in ("credit_bytes", "recommended_delay_seconds") if k in reply}
    except (httpx.ConnectError, httpx.TimeoutException):
        return None
    except Exception as e:
        print(f"Upload error: {e}")
        return None


# ── Check-in (creds 2) ────────────────────────────────────────────────────────

# The config_version this flower last applied, kept across restarts and updates:
# a config is applied once, so a staff "update now" in it never loops.
CHECK_IN_STATE_FILE = os.getenv("SCHOOLAIR_CHECK_IN_STATE", "/home/admin/.config/schoolair/check-in.json")


def _load_config_version() -> int:
    try:
        d = json.loads(Path(CHECK_IN_STATE_FILE).read_text())
        if d.get("device_id") == _device_id() and isinstance(d.get("config_version"), int):
            return d["config_version"]
    except (OSError, ValueError, AttributeError):
        pass
    return 0                  # none yet: the check-in sends the whole config


def _save_config_version(version: int) -> None:
    try:
        Path(CHECK_IN_STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
        write_atomic(CHECK_IN_STATE_FILE, json.dumps({"device_id": _device_id(), "config_version": version}))
    except OSError as e:
        print(f"[check-in] could not save the config version: {e}")


async def _check_in_once() -> int:
    """One unit-check-in (data_server.py). A new config is applied whole, through
    the same handlers the old server's replies used. Returns the HTTP status
    (0: Supabase not reached). One at a time: the timer and the flower watch
    (below) may both want one."""
    global _check_in_lock
    if _check_in_lock is None:
        _check_in_lock = asyncio.Lock()
    async with _check_in_lock:
        return await _check_in_now()


async def _check_in_now() -> int:
    global _last_check_in
    if _identity_locked or not _data_mode():
        return 0
    _last_check_in = _time_mod.monotonic()
    unit = device_identity.unit_id()
    if not unit:
        print("[check-in] this Pi's unit code is unknown — cannot check in")
        return 0
    have = _load_config_version()
    remote = await _remote_status()
    loop = asyncio.get_running_loop()
    status, reply = await loop.run_in_executor(None, lambda: data_server.check_in(
        _device_id(), _upload_token(), unit, have,
        firmware=VERSION, channel=_channel(), hardware=_hardware(), remote=remote,
        wiring=_wiring(), flower=_flower()))
    if status == 401:
        print("[check-in] refused (401): this flower's registration is no longer accepted")
        return status
    if status != 200 or reply is None:
        print(f"[check-in] failed (HTTP {status or 'no answer'}) — trying again later")
        return status
    key = reply.get("remote_key")
    if remote == "wanted" and isinstance(key, str) and key.startswith("tskey-auth-"):
        asyncio.create_task(_remote_join(key, unit))
    version = reply.get("config_version")
    if isinstance(version, int) and version != have and isinstance(reply.get("config"), dict):
        print(f"[check-in] config {have} → {version}: applying")
        _save_config_version(version)     # first: a restart mid-apply never repeats it
        await _handle_response(data_server.directives(reply["config"]), trusted=True)
    return status


# ── Remote access (schoolair-remote; Martin, 2026-12-10) ─────────────────────
# Each check-in reports whether this flower is on the team's private network.
# "wanted" (installed, not joined) gets a one-off key in the reply, and the
# root-owned helper joins with it. The key is never written to disk by us.

REMOTE_HELPER = os.getenv("SCHOOLAIR_REMOTE_HELPER", "/usr/local/bin/schoolair-remote")
REMOTE_STATES = ("joined", "wanted", "offline", "off", "missing")
REMOTE_SUDO = ["sudo", "-n"]          # tests run the helper without sudo
_remote_busy = False


async def _remote(*args: str, stdin: "bytes | None" = None, timeout: float = 30) -> "tuple[int, str]":
    """Run the helper with sudo. (-1, "") when it isn't there or doesn't finish."""
    if not os.path.exists(REMOTE_HELPER):
        return -1, ""
    try:
        proc = await asyncio.create_subprocess_exec(
            *REMOTE_SUDO, REMOTE_HELPER, *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as e:
        print(f"[remote] could not run the helper: {e}")
        return -1, ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        print(f"[remote] {args[0]} did not finish in {timeout:.0f} s")
        return -1, ""
    return proc.returncode, out.decode(errors="replace").strip()


REMOTE_INSTALL_EVERY_S = 24 * 3600
_remote_install_at = 0.0               # monotonic time of the last install attempt


async def _remote_status() -> str:
    """joined | wanted | offline | off | missing, or "" when unknown (not reported).
    "missing" (the update's install failed) retries the install once a day."""
    global _remote_install_at
    if _remote_busy:
        return ""                      # a join is running: don't ask for another key
    rc, out = await _remote("status")
    state = out if rc == 0 and out in REMOTE_STATES else ""
    now = _time_mod.monotonic()
    if state == "missing" and (not _remote_install_at or now - _remote_install_at >= REMOTE_INSTALL_EVERY_S):
        _remote_install_at = now
        asyncio.create_task(_remote_install())
    return state


async def _remote_install() -> None:
    global _remote_busy
    if _remote_busy:
        return
    _remote_busy = True
    try:
        rc, out = await _remote("install", timeout=1200)
        if out:
            print(out[-1000:])
        print(f"[remote] install {'done' if rc == 0 else f'failed (exit {rc}) — trying again in a day'}")
    finally:
        _remote_busy = False


async def _remote_join(key: str, unit: str) -> None:
    global _remote_busy
    if _remote_busy:
        return
    _remote_busy = True
    try:
        rc, out = await _remote("join", unit, stdin=(key + "\n").encode(), timeout=150)
        if out:
            print(out[-1000:])
        print(f"[remote] join {'done' if rc == 0 else f'failed (exit {rc}) — the next check-in tries again'}")
    finally:
        _remote_busy = False


async def _remote_switch(on: bool) -> None:
    """Staff's per-flower off-switch, from the check-in config."""
    rc, out = await _remote("on" if on else "off")
    if out:
        print(out[-500:])


# ── The flower's position in the check-in (tag page; Martin, 2026-12-17) ─────
# Every check-in says where the stem is, and the flower watch below sends an
# extra one as soon as the stem comes to rest or the flower's state changes,
# so the tag page's "Last moved" is fresh without waiting for the timer.

FLOWER_WATCH_S = 10          # how often calibration.json is looked at
FLOWER_CHECK_IN_GAP_S = 60   # at most one extra check-in a minute
_check_in_lock: "asyncio.Lock | None" = None
_last_check_in = 0.0         # monotonic time of the last check-in sent


def _flower() -> dict:
    """{"state", "height_mm", "activity", "moved_at"} for the check-in, from the
    same reading as MQTT's flower topics (mqtt_publish.flower_status), or {} on
    a Pi without a flower. moved_at is when the stem last came to rest: the
    flower rewrites calibration.json on every move and again when it stops, so
    while it stands still the file's time is that moment (UTC, ISO). Never lets
    a bad file stop a check-in."""
    try:
        import mqtt_publish
        st = mqtt_publish.flower_status(mqtt_publish.FLOWER_CAL, mqtt_publish.flower_service_state)
        if not st:
            return {}
        out = {"state": st.get("flower_state", ""), "activity": st.get("flower_activity", "")}
        if "flower_height" in st:
            out["height_mm"] = st["flower_height"]
        if not out["activity"]:
            mtime = os.path.getmtime(mqtt_publish.FLOWER_CAL)
            out["moved_at"] = datetime.fromtimestamp(mtime, timezone.utc).isoformat(timespec="seconds")
        return out
    except Exception:
        return {}


def _flower_settled(before: dict, now: dict) -> bool:
    """True when the flower has something new to tell while standing still: it
    just came to rest, or its state changed (stopped, wiring fault, unknown)."""
    if not now or now.get("activity"):
        return False
    return (before.get("state"), bool(before.get("activity"))) != (now.get("state"), False)


async def _flower_watch_loop() -> None:
    """An extra check-in when the stem comes to rest, at most one a minute (a
    rest inside the minute waits for the minute, then sends the latest)."""
    before = _flower()
    while True:
        await asyncio.sleep(FLOWER_WATCH_S)
        try:
            now = _flower()
            if _flower_settled(before, now):
                wait = _last_check_in + FLOWER_CHECK_IN_GAP_S - _time_mod.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                await _check_in_once()
                now = _flower()
            before = now
        except Exception as e:
            print(f"[check-in] flower watch error: {e}")


async def _check_in_loop() -> None:
    """Every CHECK_IN_EVERY_S after the first (ingest_loop's ping did that)."""
    while True:
        await asyncio.sleep(data_server.CHECK_IN_EVERY_S)
        try:
            await _check_in_once()
        except Exception as e:
            print(f"[check-in] error: {e}")


def _maybe_trigger_update_from_error(res: "httpx.Response") -> None:
    """A rejected/error response can't go through _handle_response (the caller
    treats it as a failed post and must not touch schedule/wifi_push
    from it) but may still carry min_version — e.g. a revoked token shouldn't
    also hide a mandatory update. Body may not be JSON at all; that's fine."""
    try:
        _maybe_trigger_update(res.json())
    except Exception:
        pass


async def _startup_connectivity_ping() -> bool:
    """Confirms the server is reachable and resolves the LED out of
    "thinking" (its default state on startup) immediately, instead of leaving
    it there until the first real sensor read/upload succeeds — which can be
    up to READ_IDLE_SECONDS (15 min) away outside the active window, reading as
    "something's wrong" the whole time even though nothing is. GET
    /aqc/v1/validate is a deliberately cheap, no-DB-write endpoint — this
    isn't meant to replace the real upload, just prove connectivity exists.
    Returns True if the server accepted the token (LED set to "ok"), False
    otherwise. A failure leaves the LED alone; _connectivity_ping_loop() retries.

    Also carries the same backlog-drain credit as a real ingest response —
    a device reconnecting with a queued backlog (e.g. after being offline,
    or after an OTA update) starts draining it right away instead of
    waiting for its first live reading to trigger a drain, which can itself
    be minutes away outside the active window."""
    if _data_mode():
        # The check-in is this flower's sign of life (and its instructions).
        if await _check_in_once() == 200:
            _set_led_ok()
            print("[startup] checked in with SchoolAir")
            return True
        return False
    token = os.getenv("NEW_AUTH_TOKEN", "").strip()
    if _identity_locked or not token or not _PRIMARY_SERVER_URL:
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            res = await client.get(f"{_PRIMARY_SERVER_URL}/aqc/v1/validate", headers=_auth_headers())
        if not res.is_success:
            _maybe_trigger_update_from_error(res)
            return False
        _set_led_ok()
        print("[startup] connectivity confirmed")
        try:
            response = res.json()
            _maybe_trigger_update(response)
            _update_credit(response)
            if queue.count_pending() > 0 and _credit_bytes > 0:
                await _drain_backlog()
        except Exception:
            pass
        return True
    except Exception:
        return False


async def _connectivity_ping_loop() -> None:
    """Pings at startup, then keeps re-checking for as long as the LED is stuck
    in "thinking". The one-shot ping used to be the only thing that could
    resolve it early, so a boot ping that fired before the network was really
    up (or a restart of led_status.py, which resets the LED to "thinking" while
    everything else is fine) left the LED "thinking" until the next real upload
    — up to 15 minutes. Now it resolves within _PING_RECHECK_S.

    Cheap when nothing is wrong: one read of the (RAM-backed) state file per
    interval, no network. Backs off if the server keeps refusing (e.g. revoked
    token). Skipped while the wizard is mid-registration, and on units with no
    LED state file at all."""
    ok = await _startup_connectivity_ping()
    delay = _PING_RECHECK_S
    while True:
        await asyncio.sleep(delay)
        if os.path.exists(WIZARD_BUSY_FILE) or _get_led_state() != "thinking":
            delay = _PING_RECHECK_S
            continue
        ok = await _startup_connectivity_ping()
        delay = _PING_RECHECK_S if ok else min(delay * 2, _PING_RETRY_MAX_S)


# ── OTA update ────────────────────────────────────────────────────────────────


async def _trigger_update():
    global _update_in_progress
    if _update_in_progress:
        print("[OTA] Update already in progress — skipping duplicate trigger")
        return
    _update_in_progress = True
    print(f"[OTA] Server signalled update available (running v{VERSION}) — starting update")
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "/usr/local/bin/schoolair-update",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        output = stdout.decode(errors="replace") if stdout else ""
        if proc.returncode == 0:
            print("[OTA] Update finished successfully — service will restart")
            return  # _update_in_progress stays True; blocks re-trigger before restart
        else:
            print(f"[OTA] Update exited with code {proc.returncode}")
            if output:
                print(output[-2000:])
    except Exception as e:
        print(f"[OTA] Update failed: {e}")
    _update_in_progress = False  # only reached on failure


# ── Hardware re-check ─────────────────────────────────────────────────────────

_redetect_in_progress = False


def _maybe_redetect(response: dict) -> None:
    """The server asks for a hardware re-check with {"redetect": "<id>"} and
    keeps sending it until X-Schoolair-Redetect-Done carries that id. Each id
    is carried out once."""
    request = response.get("redetect")
    if not isinstance(request, str) or not request or request == _redetect_done():
        return
    asyncio.create_task(_run_redetect(request))


async def _run_redetect(request: str = "") -> bool:
    """Run schoolair-redetect; request is the server's id ("" when the unit
    asks itself, see _maybe_type_from_sensor). False if skipped."""
    global _redetect_in_progress
    # An update re-checks too, and both start and stop the flower: one at a
    # time. The server repeats the request, so a skipped one comes back.
    if _redetect_in_progress or _update_in_progress:
        return False
    _redetect_in_progress = True
    if request:
        print(f"[hardware] Server asked for a re-check ({request}) — running schoolair-redetect")
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "/usr/local/bin/schoolair-redetect", *([request] if request else []),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        if stdout:
            print(stdout.decode(errors="replace")[-2000:].rstrip())
        print(f"[hardware] Re-check finished (exit {proc.returncode}) — now {_hardware()}")
    except Exception as e:
        print(f"[hardware] Re-check failed: {e}")
    finally:
        _redetect_in_progress = False
    return True


# A unit whose SEN6x didn't answer at setup has no unit type, so its flower
# never started (BFIS, 2026-12-12). When a sensor answers later (fitted,
# reseated or swapped while the unit runs; read_sensor() re-starts it), the
# unit re-checks itself once: schoolair-redetect writes the type from the
# sensor, finds the flower and starts it. No restart needed.
_typed_from_sensor = False


def _maybe_type_from_sensor(model: "str | None") -> None:
    global _typed_from_sensor
    if _typed_from_sensor or not model or _hardware() != "unknown":
        return
    _typed_from_sensor = True
    print(f"[hardware] {model} answers but the unit type is unknown — re-checking the hardware")
    async def run():
        global _typed_from_sensor
        if not await _run_redetect():
            _typed_from_sensor = False      # an update or re-check was running: next sample
    asyncio.create_task(run())


# ── Bluetooth on request ──────────────────────────────────────────────────────

def _maybe_open_bluetooth(response: dict, trusted: bool = False) -> None:
    """The server asks to open Bluetooth registration with {"bluetooth": {"id":
    "<id>", "minutes": N}} and keeps sending it until X-Schoolair-Bluetooth-Done
    carries that id. Each id is carried out once. Only the server can ask: this
    comes in the reply to our own upload, and is ignored unless that went over
    HTTPS (certificate checked), so nobody on the network can fake it."""
    request = response.get("bluetooth")
    if not isinstance(request, dict) or not (trusted or _PRIMARY_INGEST_URL.startswith("https://")):
        return
    rid, minutes = request.get("id"), request.get("minutes")
    if (not isinstance(rid, str) or not _REQUEST_ID_RE.match(rid) or rid == _bluetooth_done()
            or type(minutes) is not int or not 1 <= minutes <= BLUETOOTH_MAX_MINUTES):
        return
    asyncio.create_task(_run_bluetooth(rid, minutes))


_bluetooth_starting = False


async def _run_bluetooth(request: str, minutes: int) -> None:
    global _bluetooth_starting
    if _bluetooth_starting:  # the server repeats the request, so a skipped one comes back
        return
    _bluetooth_starting = True
    print(f"[bluetooth] Server asked to open Bluetooth registration for {minutes} min ({request})")
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "/usr/local/bin/schoolair-bluetooth", str(minutes), request,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        if stdout:
            print(stdout.decode(errors="replace")[-1000:].rstrip())
        if proc.returncode != 0:
            print(f"[bluetooth] schoolair-bluetooth exited {proc.returncode}")
    except Exception as e:
        print(f"[bluetooth] Could not open Bluetooth: {e}")
    finally:
        _bluetooth_starting = False


# ── WiFi push ─────────────────────────────────────────────────────────────────

_WIFI_STATE_FILE  = "config/wifi_state.json"
_WIFI_CONN_PREFIX = "schoolair-"
_WIFI_MAX_ENTRIES = 100
_WIFI_PRUNE_KEEP  = 50


def _load_wifi_state() -> dict:
    try:
        return json.loads(Path(_WIFI_STATE_FILE).read_text())
    except (OSError, json.JSONDecodeError):
        return {"pending_acks": [], "managed": []}


def _save_wifi_state(s: dict) -> None:
    write_atomic(_WIFI_STATE_FILE, json.dumps(s, indent=2))


async def _nmcli_run(*args: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "nmcli", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        print(f"[wifi-push] nmcli {' '.join(str(a) for a in args[:4])} "
              f"failed: {out.decode(errors='replace').strip()}")
    return proc.returncode == 0


async def _apply_wifi_credential(credential_id: int, ssid: str, password: str) -> bool:
    conn_name = f"{_WIFI_CONN_PREFIX}{credential_id}-{ssid[:30]}"
    args = ["connection", "add", "type", "wifi", "con-name", conn_name, "ssid", ssid]
    if password:
        args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
    ok = await _nmcli_run(*args)
    if ok:
        print(f"[wifi-push] Added '{conn_name}' (SSID '{ssid}')")
    return ok


async def _prune_wifi_if_needed(s: dict) -> None:
    managed: list = s.get("managed", [])
    if len(managed) <= _WIFI_MAX_ENTRIES:
        return
    managed.sort(key=lambda e: e.get("added_at", ""))
    to_prune, keep = managed[:-_WIFI_PRUNE_KEEP], managed[-_WIFI_PRUNE_KEEP:]
    for entry in to_prune:
        await _nmcli_run("connection", "delete", entry["conn_name"])
        print(f"[wifi-push] Pruned '{entry['conn_name']}'")
    s["managed"] = keep


async def _handle_wifi_push(push_list: list) -> None:
    if not push_list:
        return
    s       = _load_wifi_state()
    managed: list = s.setdefault("managed", [])
    pending: list = s.setdefault("pending_acks", [])
    known   = {e["credential_id"] for e in managed}

    for entry in push_list:
        cred_id  = entry.get("credential_id")
        ssid     = entry.get("ssid", "")
        password = entry.get("password", "")
        if cred_id is None or not ssid:
            continue
        if cred_id in known:
            continue
        success = await _apply_wifi_credential(cred_id, ssid, password)
        pending.append({"credential_id": cred_id, "success": success})
        if success:
            managed.append({
                "credential_id": cred_id,
                "ssid":          ssid,
                "conn_name":     f"{_WIFI_CONN_PREFIX}{cred_id}-{ssid[:30]}",
                "added_at":      datetime.now(timezone.utc).isoformat(),
            })
            known.add(cred_id)

    await _prune_wifi_if_needed(s)
    _save_wifi_state(s)


# ── Response handling ─────────────────────────────────────────────────────────


def _update_credit(response: dict) -> None:
    """Overwrite credit with the latest server grant. Never accumulates."""
    global _credit_bytes, _recommended_delay
    _credit_bytes      = int(response.get("credit_bytes", 0))
    _recommended_delay = float(response.get("recommended_delay_seconds", 0))


def _apply_window_update(new_window: dict) -> bool:
    """Apply a server-provided active_window if it differs from the current one.

    Compares against the in-memory value first — writes settings.json only on
    actual change.  Invalid windows (bad boundaries, window too wide) are
    silently ignored so a bad server response can't crash the service.
    Returns True if the window was changed.
    """
    global _settings
    if new_window == _settings.get("active_window"):
        return False
    candidate = {**_settings, "active_window": new_window}
    try:
        validate_settings(candidate)
    except SystemExit as e:
        print(f"[settings] server sent invalid active_window — ignoring ({e})")
        return False
    _settings["active_window"] = new_window
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(SETTINGS_PATH, json.dumps(_settings, indent=2))
    print(f"[settings] active_window updated: {new_window['start']}–{new_window['end']}")
    return True


async def _wait_for_boundary(seconds: float) -> None:
    """Sleep until the next read boundary, waking early if active_window changes."""
    if seconds <= 0:
        return
    if _settings_event is None:
        await asyncio.sleep(seconds)
        return
    _settings_event.clear()
    try:
        await asyncio.wait_for(asyncio.shield(_settings_event.wait()), timeout=seconds)
    except asyncio.TimeoutError:
        pass


# School (stable-channel) units install updates only at night, outside school
# hours, so a class never sees the flower restart or the unit go quiet (Martin,
# 2026-11-28: 01:00-05:00 local time, stable only). The Pi's own time zone is
# used. Outside the window the update simply waits: uploads keep coming (every
# 15 min at most), and the first reply inside the window starts it. The server
# can still push an urgent fix at once with "update_now": true. Dev units are
# not held: they test releases straight away.
UPDATE_WINDOW_HOURS = (1, 5)        # [start, end) in local hours
_update_wait_logged_hour = None


def _in_update_window(now: "datetime | None" = None) -> bool:
    hour = (now or datetime.now().astimezone()).hour
    start, end = UPDATE_WINDOW_HOURS
    return start <= hour < end


def _maybe_trigger_update(response: dict) -> None:
    """Check a server response's min_version, however it got here — a normal
    successful ingest, or a rejected/error response. A device with a revoked
    token or one hitting rate limits should still be able to learn it's
    outdated and self-heal, not just a device with a healthy token."""
    global _update_wait_logged_hour
    min_ver = response.get("min_version")
    if not (min_ver and _version_is_older_than(min_ver)):
        return
    if _channel() == "stable" and response.get("update_now") is not True and not _in_update_window():
        hour = datetime.now().astimezone().strftime("%Y-%m-%d %H")
        if hour != _update_wait_logged_hour:           # once an hour, not every upload
            _update_wait_logged_hour = hour
            start, end = UPDATE_WINDOW_HOURS
            print(f"[OTA] v{min_ver} available; waiting for the night window "
                  f"({start:02d}:00-{end:02d}:00 local) to install")
        return
    asyncio.create_task(_trigger_update())


async def _handle_response(response: dict, trusted: bool = False) -> None:
    """Process server directives from any successful ingest response, or from a
    check-in's config (trusted: it came over HTTPS from Supabase)."""
    if trusted and response.get("update_now") is True:
        asyncio.create_task(_trigger_update())     # staff's "update now", once per config
    else:
        _maybe_trigger_update(response)
    _maybe_redetect(response)
    _maybe_open_bluetooth(response, trusted)
    if trusted and isinstance(response.get("remote_access"), bool):
        asyncio.create_task(_remote_switch(response["remote_access"]))
    try:
        # The school's real-time data choice and the unit's broker login;
        # schoolair-mqtt follows the file (mqtt_server_config.py).
        mqtt_server_config.save_from_reply(response)
    except OSError as e:
        print(f"[mqtt] could not save the server's mqtt settings: {e}")
    schedule = response.get("schedule")
    if schedule and "active_start" in schedule and "active_end" in schedule:
        new_window = {"start": schedule["active_start"], "end": schedule["active_end"]}
        if _apply_window_update(new_window) and _settings_event is not None:
            _settings_event.set()
    if response.get("wifi_push"):
        asyncio.create_task(_handle_wifi_push(response["wifi_push"]))


# ── NTP correction ────────────────────────────────────────────────────────────


async def _ntp_correction_task():
    """One-shot: detect first NTP sync and correct pre-sync SQLite timestamps."""
    global _ntp_fake_wall, _ntp_mono_ref

    settings_data = load_settings()
    if settings_data.get(NTP_CORRECTED_KEY):
        return  # already corrected on a previous boot

    # One subprocess call to check if NTP is already synced at startup
    try:
        proc = await asyncio.create_subprocess_exec(
            "timedatectl", "show", "--property=NTPSynchronized",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3)
        if b"NTPSynchronized=yes" in stdout:
            settings_data[NTP_CORRECTED_KEY] = True
            SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(SETTINGS_PATH, json.dumps(settings_data, indent=2))
            print("[ntp] already synced at startup — no correction needed")
            return
    except Exception:
        pass  # can't determine — proceed with monitoring

    # Record reference point: wrong wall time + monotonic (never jumps)
    _ntp_fake_wall = datetime.now(timezone.utc)
    _ntp_mono_ref  = _time_mod.monotonic()
    print(f"[ntp] monitoring for NTP step (pre-sync ref: {_ntp_fake_wall.isoformat()})")

    while _ntp_fake_wall is not None:
        await asyncio.sleep(5)

        elapsed    = _time_mod.monotonic() - _ntp_mono_ref
        projected  = _ntp_fake_wall + timedelta(seconds=elapsed)
        divergence = abs((datetime.now(timezone.utc) - projected).total_seconds())

        if divergence < NTP_STEP_THRESHOLD_S:
            continue

        # NTP stepped the clock
        real_now = datetime.now(timezone.utc)
        delta    = (real_now - projected).total_seconds()
        print(f"[ntp] step detected: delta={delta:+.0f}s, boundary={projected.isoformat()}")

        if abs(delta) >= 10:
            corrected = queue.apply_clock_correction(projected.isoformat(), delta)
            if corrected:
                print(f"[ntp] corrected timestamps on {corrected} queued reading(s)")

        current = load_settings()
        current[NTP_CORRECTED_KEY] = True
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(SETTINGS_PATH, json.dumps(current, indent=2))

        _ntp_fake_wall = None  # exit loop


# ── Read step ─────────────────────────────────────────────────────────────────


_sensor_lock: asyncio.Lock | None = None


async def _read_off_loop(read, *args):
    """Run a sensor read in a worker thread. A read is a subprocess: about a
    second normally, up to 10 s on a timeout, 15 s per aux driver, and 90 s when
    read_sensor() re-initialises the SEN6x. Run on the event loop, as it was,
    that froze the dashboard, uploads and the ping loop at every sample. One
    read at a time, so two reads never share the I2C bus."""
    global _sensor_lock
    if _sensor_lock is None:
        _sensor_lock = asyncio.Lock()
    async with _sensor_lock:
        return await asyncio.to_thread(read, *args)


def _read_all_sensors(active_sensors: list) -> dict:
    data = read_sensor()
    for sensor in active_sensors:
        reading = read_aux_sensor(sensor)
        if reading:
            data.update(reading)
    return data


# ── Hardware record ───────────────────────────────────────────────────────────
#
# hardware_record.py keeps when each part was first and last seen. The read
# loop confirms the SEN6x model as it reads it: at most every SEN6X_REFRESH_S
# while nothing changes (the record lives on the SD card), and at once when the
# model changes or the sensor has stopped answering for SEN6X_MISSING_AFTER_S
# (one failed read is not a missing sensor). Best effort: never stops a read.

SEN6X_REFRESH_S       = 6 * 3600
SEN6X_MISSING_AFTER_S = 10 * 60
_hw_sen6x_noted: tuple | None = None    # (model or None, monotonic time) last written
_sensor_failing_since: float | None = None


def _note_sen6x(model: str | None, now: float) -> None:
    global _hw_sen6x_noted
    if _hw_sen6x_noted and _hw_sen6x_noted[0] == model and now - _hw_sen6x_noted[1] < SEN6X_REFRESH_S:
        return
    _hw_sen6x_noted = (model, now)
    try:
        hardware_record.update(hardware_record.sen6x_observations(model))
    except Exception as e:
        print(f"[hardware] could not update the hardware record: {e}")


def _sen6x_missing() -> bool:
    """No SEN6x has answered for SEN6X_MISSING_AFTER_S."""
    return (_sensor_failing_since is not None
            and _time_mod.monotonic() - _sensor_failing_since >= SEN6X_MISSING_AFTER_S)


# The record goes to the server in an upload's body ("hardware") whenever it
# differs from what the server last accepted: after a start, and after each
# change (at most a few times a day). The dashboard shows it per unit.
_hw_sent: str | None = None


def _hardware_for_upload() -> tuple[dict | None, str | None]:
    """(record, its canonical text) when it should be sent, else (None, None)."""
    record = hardware_record.load()
    if not record:
        return None, None
    text = json.dumps(record, sort_keys=True)
    return (record, text) if text != _hw_sent else (None, None)


def _note_aux_sensors(active_sensors: list) -> None:
    """The auxiliary I2C sensors probed at start: found, or not (any that were
    there before are kept as missing)."""
    active = {s["name"]: s for s in active_sensors}
    try:
        hardware_record.update([
            {"part": s["name"], "found": s["name"] in active, "kind": "aux_sensor",
             "extra": {"address": f"0x{active[s['name']]['detected_addr']:02x}"} if s["name"] in active else None}
            for s in SENSOR_REGISTRY])
    except Exception as e:
        print(f"[hardware] could not update the hardware record: {e}")


async def _take_sample(active_sensors: list, recorded_at: str | None = None, keep: bool = False) -> dict | None:
    """Read the sensors once, publish the result locally and keep it for the
    next upload's mean. Returns the reading, or None if the SEN6x read failed
    (aux sensors are optional: a failed one is just missing from the reading).

    Every reading goes to latest.json and to the incident detector. Only one
    per SAMPLE_SECONDS goes into the upload mean (or this one when `keep`,
    the upload-boundary sample), so incident-mode readings every 10 s don't
    weigh more in the 5/15-minute average than a calm minute does."""
    global _last_kept_mono, _sensor_failing, _sensor_failing_since, _demo_in_window
    if recorded_at is None:
        recorded_at = datetime.now(timezone.utc).isoformat()
    try:
        data = await _read_off_loop(_read_all_sensors, active_sensors)
    except RuntimeError as e:
        print(f"Sensor read failed: {e}")
        _sensor_failing = True
        failing_since = _sensor_failing_since = _sensor_failing_since or _time_mod.monotonic()
        if _time_mod.monotonic() - failing_since >= SEN6X_MISSING_AFTER_S:
            _note_sen6x(None, _time_mod.monotonic())
        _set_led_state("no_sensor")
        state.publish_error(str(e), recorded_at)
        return None

    if _sensor_failing:
        # The sensor is back. Without this the LED kept "no_sensor" until the
        # next upload, up to 15 min after one missed sample. "thinking", not
        # "ok": the ping loop confirms the server within _PING_RECHECK_S.
        _sensor_failing = False
        if _get_led_state() == "no_sensor":
            _set_led_state("ap" if _identity_locked else "thinking")

    now = _time_mod.monotonic()
    _sensor_failing_since = None
    model = hardware_record.model_in_reading(data)
    if model:
        _note_sen6x(model, now)
        _maybe_type_from_sensor(model)
    change = _incident.observe(data, now)
    state.set(data, recorded_at, mode=_mode())
    if change == "start":
        print(f"[incident] air changing fast — reading every {_incident.cfg['sample_seconds']}s")
    elif change == "end":
        print(f"[incident] steady for {_incident.cfg['steady_minutes']:g} min — back to every {SAMPLE_SECONDS}s")

    if _demo.active():
        _demo_in_window = True
    if keep or _last_kept_mono is None or now - _last_kept_mono >= SAMPLE_SECONDS - 1:
        _samples.append(data)
        _last_kept_mono = now
    return data


async def _run_read(settings: dict, active_sensors: list):
    """Upload boundary: take one more sample and hand the mean of this
    interval's samples to the upload loop. If that sample fails, the
    interval's earlier samples are still uploaded.

    The unit raises no alerts itself (removed in 2.3.38, Martin 2026-12-01):
    the event manager works on the uploaded readings, server side."""
    global _pending_live, _samples, _demo_in_window

    recorded_at = datetime.now(timezone.utc).isoformat()
    await _take_sample(active_sensors, recorded_at, keep=True)
    samples, _samples = _samples, []
    demo, _demo_in_window = _demo_in_window, False
    if not samples:
        if not _sen6x_missing():
            return  # no successful read this interval: nothing to send
        # No SEN6x has answered for SEN6X_MISSING_AFTER_S (none fitted, or it
        # died): upload the unit's own state instead, as the ESP32's sensorless
        # units do, so it still reports its version and hears the server's
        # requests (an OTA, Bluetooth on request, a hardware re-check). Without
        # it such a unit never contacted the server again (found on the
        # sensorless bench Pi, 2026-11-16).
        _pending_live = {"data": {"unit": {"sensor": None}}, "recorded_at": recorded_at, "severity": 0}
        _get_live_event().set()
        return

    entry = {"data": average_readings(samples), "recorded_at": recorded_at, "severity": 0}
    if demo:
        # Demo mode was on during this interval (kids blowing on a display
        # unit): label the reading so the server can leave it out. It sits in
        # data because only data survives the offline queue; the server keeps
        # keys beside sen6x as they are (measurements.data).
        entry["data"]["mode"] = "demo"

    # Signal upload loop — overwrites any previous unsent reading
    _pending_live = entry
    _get_live_event().set()


def _get_live_event() -> asyncio.Event:
    """The event that tells _upload_loop a reading is ready, created by whichever
    side needs it first. At startup the read loop takes its first reading before
    the upload loop has run at all; when the upload loop created the event, that
    first reading was signalled to nobody and never uploaded (one reading lost
    per service start)."""
    global _live_event
    if _live_event is None:
        _live_event = asyncio.Event()
    return _live_event


# ── Upload and drain ──────────────────────────────────────────────────────────


def _format_reading(item: dict) -> dict:
    return {
        "recorded_at":   item["recorded_at"],
        "data":          item["data"],
        "is_aggregated": item.get("is_aggregated", False),
        "severity":      item.get("severity", 0),
    }


def _format_sqlite_row(row) -> dict:
    return {
        "recorded_at":   row["recorded_at"],
        "data":          json.loads(row["data"]),
        "is_aggregated": bool(row["is_aggregated"]),
        "severity":      0,
    }


async def _wait_for_live(seconds: float) -> bool:
    """Sleep up to `seconds`. Returns True early if a live reading arrives."""
    if _live_event is None or seconds <= 0:
        return False if seconds <= 0 else _live_event is not None and _live_event.is_set()
    try:
        await asyncio.wait_for(asyncio.shield(_live_event.wait()), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return _live_event.is_set()


async def _drain_backlog() -> None:
    """Drain SQLite backlog using current credit. Interruptible by live readings."""
    global _credit_bytes, _recommended_delay

    # Compact old rows before draining
    try:
        summary = aggregate.run_aggregation()
        if summary["buckets"]:
            print(f"[drain] aggregated {summary['rows_in']} row(s) → {summary['buckets']} hourly")
    except Exception as e:
        print(f"[drain] aggregation error: {e}")

    depth = queue.count_pending()
    if depth > aggregate.MAX_QUEUE_ROWS:
        dropped = queue.trim_aggregated(depth - aggregate.QUEUE_LOW_WATER)
        if dropped:
            print(f"[drain] queue over cap — dropped {dropped} oldest aggregated row(s)")

    while True:
        backlog = queue.count_pending()
        if backlog == 0 or _credit_bytes <= 0:
            break

        # Wait recommended_delay but wake early if a live reading arrives
        if _recommended_delay > 0:
            interrupted = await _wait_for_live(seconds=_recommended_delay)
            if interrupted:
                break  # live reading ready — let _upload_loop handle it first

        # Measure bytes per reading from one queued row to size the batch
        sample = queue.get_pending(limit=1)
        if not sample:
            break
        sample_reading = _format_sqlite_row(sample[0])
        bpr        = len(json.dumps(sample_reading).encode())
        batch_size = max(1, _credit_bytes // bpr)

        rows = queue.get_pending(limit=batch_size)
        ids  = [r["id"] for r in rows]
        readings  = [_format_sqlite_row(r) for r in rows]
        remaining = backlog - len(rows)

        queue.set_status_many(ids, "sending")

        response = await _try_post(readings, remaining, bpr, timeout=10.0)

        if response is None:
            queue.set_status_many(ids, "pending")
            print(f"[drain] server unreachable — {backlog} reading(s) held in SQLite")
            break

        queue.remove_many(ids)
        _update_credit(response)
        await _handle_response(response)
        print(f"[drain] sent {len(rows)} reading(s), {remaining} remaining")

    if queue.count_pending() == 0:
        print("[drain] backlog cleared")


async def _upload_loop() -> None:
    """Send live readings immediately; drain backlog on server credit."""
    live_event = _get_live_event()   # may already be set by the first reading

    while True:
        await live_event.wait()
        live_event.clear()

        entry = _pending_live
        if entry is None:
            continue

        if _identity_locked:
            queue.enqueue(entry["data"], entry["recorded_at"])
            print("[upload] identity lockout — reading kept in SQLite, not sent")
            continue

        token = _upload_token()
        if not token:
            queue.enqueue(entry["data"], entry["recorded_at"])
            print(f"[upload] no token — reading stored in SQLite")
            _set_led_state("error")
            continue

        backlog_count = queue.count_pending()
        bpr = len(json.dumps(_format_reading(entry)).encode()) if backlog_count > 0 else None

        response = await _try_post([_format_reading(entry)], backlog_count, bpr)

        if response is None:
            queue.enqueue(entry["data"], entry["recorded_at"])
            total = backlog_count + 1
            print(f"[upload] server unreachable — reading queued (SQLite total: {total})")
            continue

        _update_credit(response)
        await _handle_response(response)
        print(f"[upload] live reading sent (backlog: {backlog_count})")
        _set_led_ok()
        _confirm_update_if_pending()

        if backlog_count > 0 and _credit_bytes > 0:
            await _drain_backlog()


# ── Loops ─────────────────────────────────────────────────────────────────────


async def _read_loop(active_sensors: list):
    offset      = _get_upload_offset(_settings)
    prev_active = _in_active_window(_settings)

    while True:
        curr_active = _in_active_window(_settings)

        if curr_active != prev_active:
            if prev_active and not curr_active:
                print("[transition] active→idle")
            else:
                print("[transition] idle→active: immediate read")
            prev_active = curr_active

        await _run_read(_settings, active_sensors)
        interval = current_read_interval(_settings)
        offset   = _get_upload_offset(_settings)  # re-read in case settings changed
        delay    = _seconds_to_next_boundary(interval, offset)
        mode     = "active" if curr_active else "idle"
        print(f"[read/{mode}] next upload in {delay:.0f}s (offset={offset}s), sampling every {SAMPLE_SECONDS}s")
        await _sample_until_boundary(delay, active_sensors)


def _mode() -> str:
    """What drives the read cadence right now, for latest.json and the dashboard."""
    if _demo.active():
        return "demo"
    return "incident" if _incident.active else "normal"


async def _sample_until_boundary(seconds: float, active_sensors: list) -> None:
    """Between two uploads: take a sample every SAMPLE_SECONDS (or every few
    seconds during an incident, see jobs/incident.py) until the next upload
    boundary, `seconds` from now. Returns at the boundary, or early when the
    active window changes (the read loop then uploads at once, as before).
    Samples are not logged: a line every 15 s would only wear the SD card."""
    deadline = _time_mod.monotonic() + seconds
    while True:
        step = _demo.sample_seconds if _demo.active() else (_incident.sample_seconds or SAMPLE_SECONDS)
        remaining = deadline - _time_mod.monotonic()
        if remaining <= step:
            await _wait_for_boundary(remaining)
            return
        await _wait_for_boundary(step)
        if _settings_event is not None and _settings_event.is_set():
            return
        await _take_sample(active_sensors)
        # The window may also change during the read; the next wait would clear it.
        if _settings_event is not None and _settings_event.is_set():
            return


async def _enter_identity_lockout() -> None:
    """This card belongs to a different Pi: stop all server contact (the
    _identity_locked checks) and start the wizard, which brings up the AP when
    it sees device_identity.MISMATCH_FILE — right away, not on netwatch.sh's
    next poll. admin may start the wizard through sudoers (see
    schoolair_setup.sh); -n so a missing rule fails instead of hanging."""
    global _identity_locked
    _identity_locked = True
    _set_led_state("ap")
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "systemctl", "start", "schoolair-wizard",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        if proc.returncode != 0:
            print(f"[identity] could not start the wizard (rc={proc.returncode}) "
                  f"— netwatch will bring up the AP on its next poll")
    except OSError as e:
        print(f"[identity] could not start the wizard: {e}")


async def ingest_loop():
    """Initialise SQLite, probe aux sensors, run read / upload / NTP tasks."""
    global _settings, _settings_event, _incident, _demo
    queue.init()
    _settings = load_settings()
    validate_settings(_settings)
    _settings_event = asyncio.Event()
    _incident = IncidentDetector(load_incident_config(_settings))   # settings.json "incident"
    _demo = DemoSwitch(load_demo_config(_settings))                 # settings.json "demo"
    # Always sent, 0 included: an offset set earlier survives a service
    # restart on the sensor, so changing it back to 0 must reach it too.
    set_temperature_offset(_temperature_offset(_settings))
    active_sensors = probe_aux_sensors()
    _note_aux_sensors(active_sensors)
    print(
        f"Ingest started — "
        f"samples every {SAMPLE_SECONDS}s, uploads {READ_ACTIVE_SECONDS}s/{READ_IDLE_SECONDS}s (active/idle) | "
        f"write-through with SQLite fallback"
        + (f" | aux sensors: {', '.join(s['name'] for s in active_sensors)}" if active_sensors else "")
    )
    # First thing before any server contact (the boot ping just below).
    if not device_identity.enforce():
        await _enter_identity_lockout()
    else:
        asyncio.create_task(_connectivity_ping_loop())
        if _data_mode():
            asyncio.create_task(_check_in_loop())
            asyncio.create_task(_flower_watch_loop())
    await asyncio.gather(
        _read_loop(active_sensors),
        _upload_loop(),
        _ntp_correction_task(),
    )
