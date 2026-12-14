#!/usr/bin/env python3
"""mqtt_publish.py: send every sensor sample to an MQTT broker.

So that anyone can open an MQTT app (MQTT Explorer, IoT MQTT Panel, Home
Assistant, Node-RED) and graph a unit's air within minutes. Spec:
docs/mqtt.md in the schoolair repo.

How it works
------------
The ingest service (main.py) writes every sample, about every 15 s, to
/run/schoolair/latest.json (see state.py). This service watches that file and
publishes each new sample. It is a separate process on purpose: the upload to
the SchoolAir server never waits for MQTT, and if the broker is down the unit
carries on as before.

Topics, under MQTT_TOPIC_PREFIX (default schoolair/v1/units) and the unit ID:

    .../{unit}/co2          905          one plain number per topic: what MQTT
    .../{unit}/pm25         3.1          apps graph with one click
    .../{unit}/temperature  21.4         (also pm1, pm4, pm10, humidity,
                                          voc, nox: whatever the sensor has)
    .../{unit}/readings     {"v": 1, "t": "...", "co2": 905, ...}   for scripts
    .../{unit}/mode         normal       normal / incident / demo (demo = a display
                                          unit people blow on: not a real reading)
    .../{unit}/online       true / false (false is sent by the broker when the
                                          unit vanishes: MQTT's "last will")
    .../{unit}/info         {"v": 1, "kind": "flower", "sensor": "indoor", ...}

Every minute, how the unit is doing:

    .../{unit}/wifi_ssid      CP-IOT     the Wi-Fi network it is connected to (only to a
                                         broker on a private network: MQTT_SEND_SSID)
    .../{unit}/wifi_rssi      -48        Wi-Fi signal, dBm (above -67 is good)
    .../{unit}/uptime         86400      seconds since the Pi started
    .../{unit}/wiring         ok         the unit's own wiring check: ok, or fault codes
                                         such as IN4-open,sensor (hardware_record.py,
                                         "Wiring faults"); absent until first checked
    .../{unit}/flower_height  64.1       flower units: the stem's height, mm
    .../{unit}/flower_state   known      flower units: known / unknown (homes next) /
                                         moving, or stopped / failed when the flower
                                         service is not running (then no activity), or
                                         wiring fault when a motor wire is wrong
    .../{unit}/flower_activity homing    flower units: what it is doing right now (homing,
                                         nod, status nod, shiver, bounce, moving); empty
                                         while it stands still. Sent as soon as it changes.

And, for Home Assistant, a discovery message per value under
homeassistant/sensor/schoolair_{unit}/.../config, so the unit appears there
by itself with names and units. Sent only to a broker on a private network
(not to the public mqtt.schoolair.org, whose ACL would drop it);
MQTT_HA_DISCOVERY=0/1 overrides.

All are retained: the broker keeps the last value of each topic and hands it
to a new subscriber at once, so an app shows a value as soon as it connects.

The unit ID is 10 characters whose first 5 are the sticker ID (see
public_id()), so a teacher finds their unit by its sticker.

Which broker. A school that opted in to real-time data (a checkbox at
registration, "mqtt_public" on the card, switchable in the admin page) gets
the public broker, mqtt.schoolair.org, and this unit's own login in the
server's replies; mqtt_server_config.py keeps them in config/mqtt-server.json
and this service follows that file: on, off (every retained value is cleared
first), or a new login. A broker set by hand in .env (MQTT_HOST) wins over it.
With neither, the in-house test broker where it is on the network.

Settings, in the unit's .env (never in this repo):

    MQTT_ENABLED=0                 on unless set to 0 (Martin, 2026-11-27)
    MQTT_HOST=cp-localmqtt.com     the in-house test broker (default; see
                                   private_broker_address() for its guard)
    MQTT_PORT=1883
    MQTT_TLS=0                     1 = TLS with the system's certificates
    MQTT_USERNAME=...              optional: no username = no login, as
    MQTT_PASSWORD=...                the test broker allows
    MQTT_TOPIC_PREFIX=schoolair/v1/units
    MQTT_HA_DISCOVERY=1            Home Assistant discovery (default: on for a private broker only)
    MQTT_SEND_SSID=1               publish the Wi-Fi name (default: private broker only)
    MQTT_HA_PREFIX=homeassistant
"""

import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import device_identity  # noqa: E402
import hardware_record  # noqa: E402
import mqtt_server_config  # noqa: E402

ENV_PATH = Path(os.getenv("SCHOOLAIR_ENV", str(HERE / ".env")))
LATEST_FILE = os.getenv("LATEST_READING_FILE", "/run/schoolair/latest.json")
FLOWER_MARKER = os.getenv("FLOWER_MARKER", "/etc/schoolair-flower-fitted")
UNIT_TYPE_FILE = os.getenv("UNIT_TYPE_FILE", "/etc/schoolair-unit-type")
FLOWER_CAL = os.getenv("FLOWER_CALIBRATION", "/home/admin/flower/calibration.json")
WIRING_FAULT = os.getenv("WIRING_FAULT", "/run/schoolair-motor-wiring-fault")  # detect_flower.sh
PROC_WIRELESS = os.getenv("PROC_WIRELESS", "/proc/net/wireless")
PROC_UPTIME = os.getenv("PROC_UPTIME", "/proc/uptime")
DEFAULT_HOST = os.getenv("SCHOOLAIR_MQTT_DEFAULT_HOST", "cp-localmqtt.com")   # override: tests only
CHANNEL_FILE = os.getenv("SCHOOLAIR_CHANNEL_FILE", "/etc/schoolair-channel")    # override: tests only
INGEST_PY = HERE / "jobs" / "ingest.py"      # holds VERSION

POLL_S = 1.0          # how often latest.json is checked; samples come every ~15 s
KEEPALIVE_S = 60      # the broker marks the unit offline about 1.5 x this after it vanishes
STATUS_EVERY_S = 60   # Wi-Fi, uptime and flower topics
RESOLVE_RETRY_S = 300 # the default broker not found (not on the CP network): look again

# The sensor's field names -> topic names. Careful: Sensirion's "pm10" is
# PM1.0 and "pm100" is PM10, so they are renamed here, or a graph labelled
# "pm10" would show the wrong particles.
METRICS = {
    "co2":         "co2",          # ppm, indoor (SEN63C)
    "pm10":        "pm1",          # PM1.0, µg/m³
    "pm25":        "pm25",         # PM2.5, µg/m³
    "pm40":        "pm4",          # PM4.0, µg/m³
    "pm100":       "pm10",         # PM10, µg/m³
    "temp":        "temperature",  # °C, after the unit's temperature offset
    "humidity":    "humidity",     # % RH
    "voc":         "voc",          # Sensirion index, outdoor (SEN65)
    "nox":         "nox",          # Sensirion index, outdoor (SEN65)
}


# ── Pure helpers (tested on a laptop) ────────────────────────────────────────

def public_id(cpu_serial: str) -> str:
    """10-character unit ID for the topics: 50 bits of SHA-256 of the CPU
    serial. Its first 5 characters are the sticker ID (device_identity.short_id
    takes the first 25 of the same bits), so the sticker finds the unit, while
    10 characters keep IDs apart across thousands of units."""
    return device_identity.unit_id(cpu_serial)


def read_env(path: Path) -> dict:
    """KEY=value lines of a .env file; a missing file is empty."""
    env = {}
    try:
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def load_config(env: dict) -> dict:
    """The MQTT settings from .env values, with the in-house test broker's
    defaults (cp-localmqtt.com, plain MQTT, no login; Martin, 2026-11-26).
    On unless MQTT_ENABLED=0 (Martin, 2026-11-27: "standard and on unless
    turned off")."""
    def on(key, default="0"):
        return env.get(key, default).strip().lower() in ("1", "true", "yes", "on")
    return {
        "enabled":  on("MQTT_ENABLED", "1"),
        "host":     env.get("MQTT_HOST", DEFAULT_HOST),
        "port":     int(env.get("MQTT_PORT", "1883")),
        "tls":      on("MQTT_TLS", "0"),
        "username": env.get("MQTT_USERNAME", ""),
        "password": env.get("MQTT_PASSWORD", ""),
        "prefix":   env.get("MQTT_TOPIC_PREFIX", "schoolair/v1/units").rstrip("/"),
        # None = decided by where the broker is (broker_extras): on for a
        # broker on a private network, off for a public one.
        "ha":       on("MQTT_HA_DISCOVERY") if env.get("MQTT_HA_DISCOVERY", "").strip() else None,
        "ssid":     on("MQTT_SEND_SSID") if env.get("MQTT_SEND_SSID", "").strip() else None,
        "ha_prefix": env.get("MQTT_HA_PREFIX", "homeassistant").rstrip("/"),
    }


def private_broker_address(host: str, resolve=socket.getaddrinfo):
    """The address to use for the default broker, or None.

    cp-localmqtt.com is a name only Can Picard's router knows (it answers
    192.168.6.47); on the public internet the name is not registered
    (2026-11-27), so anyone could buy it. With MQTT on by default, every unit
    would then send its readings and Wi-Fi name to them. So the default broker
    is used only where the name points into a private network; anywhere else
    the unit sends nothing. A broker set in .env (MQTT_HOST) is trusted as set."""
    try:
        infos = resolve(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None
    for info in infos:
        addr = info[4][0]
        ip = ipaddress.ip_address(addr)
        if ip.is_private and not ip.is_loopback:
            return addr
    return None


def unit_channel(path: str = CHANNEL_FILE) -> str:
    """"dev" for test units (they follow the dev branch), else "stable"."""
    try:
        with open(path) as f:
            return "dev" if f.read().strip() == "dev" else "stable"
    except OSError:
        return "stable"


def choose_broker(cfg: dict, env: dict, server, channel: str = "stable") -> tuple:
    """Which broker to use: (settings, source).

    source "env":     a broker set by hand in .env (MQTT_HOST): a school's or
                      home's own broker, or the test broker. Always wins.
    source "server":  the public broker, because the school opted in to
                      real-time data (mqtt_server_config: the first public
                      entry of the server's broker list, with its topic prefix).
    source "default": the in-house test broker, only on a test unit (dev
                      channel) and only where it resolves to a private
                      address (private_broker_address).
    source "none":    a school unit with none of the above: it publishes
                      nothing until the school opts in. (Until 2.3.38 every
                      unit looked for the Can Picard office broker.)"""
    if env.get("MQTT_HOST", "").strip():
        return cfg, "env"
    if server and server.get("public"):
        return {**cfg, "host": server["host"], "port": server["port"], "tls": server["tls"],
                "username": server["username"], "password": server["password"],
                "prefix": server.get("prefix") or cfg["prefix"]}, "server"
    return cfg, ("default" if channel == "dev" else "none")


def clear_messages(topics) -> list:
    """Empty retained payloads: the broker forgets each topic (opt-out), and
    the unit says it is gone."""
    out = [(t, "") for t in sorted(topics) if not t.endswith("/online")]
    return out + [(t, "false") for t in sorted(topics) if t.endswith("/online")]


def broker_is_private(host: str, resolve=socket.getaddrinfo) -> bool:
    """Is the broker inside this network (a private address, or this Pi itself)?
    A name that does not resolve counts as public: the safe side."""
    try:
        infos = resolve(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_private for i in infos)


def broker_extras(cfg: dict, private: bool) -> tuple:
    """(Home Assistant discovery?, send the Wi-Fi name?) for this broker.

    On a broker inside the school's or home's own network both are useful.
    On a public broker (mqtt.schoolair.org, anonymous read) the Wi-Fi name
    would tell anyone where a unit is, and the broker's ACL only lets units
    write schoolair/v1/#, so discovery under homeassistant/ would be dropped.
    MQTT_HA_DISCOVERY / MQTT_SEND_SSID in .env override either way."""
    ha = private if cfg.get("ha") is None else cfg["ha"]
    ssid = private if cfg.get("ssid") is None else cfg["ssid"]
    return ha, ssid


def _number(value):
    """A finite number, or None (missing, null, or not a number)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def messages_for(doc: dict, base: str) -> list:
    """The (topic, payload) pairs for one latest.json document.

    A good sample gives one plain-number topic per metric the sensor has,
    plus the JSON readings topic. A failed read gives only
    {"v": 1, "t": ..., "error": "sensor"} on readings: the number topics keep
    their last value and a graph shows a gap, never a fake value."""
    t = doc.get("recorded_at")
    data = doc.get("data")
    if not isinstance(data, dict):
        return [(f"{base}/readings", json.dumps({"v": 1, "t": t, "error": "sensor"}))]

    values = {}
    for sensor in data.values():                 # {"sen6x": {...}, "mgs_v2": {...}}
        if not isinstance(sensor, dict):
            continue
        for field, name in METRICS.items():
            v = _number(sensor.get(field))
            if v is not None and name not in values:
                values[name] = round(v, 2)
        no2 = _number(sensor.get("no2"))         # optional extra sensor
        if no2 is not None and "no2" not in values:
            values["no2"] = round(no2, 2)

    out = [(f"{base}/{name}", json.dumps(v)) for name, v in values.items()]
    reading = {"v": 1, "t": t, **values}
    if doc.get("mode") and doc["mode"] != "normal":
        reading["mode"] = doc["mode"]            # "demo" or "incident": faster samples
    out.append((f"{base}/readings", json.dumps(reading)))
    out.append((f"{base}/mode", doc.get("mode") or "normal"))   # a page can say "Demo unit"
    return out


# ── Every minute: Wi-Fi, uptime, flower ──────────────────────────────────────

def parse_wireless(text: str, iface: str = "wlan0"):
    """Signal level in dBm from /proc/net/wireless, or None."""
    for line in text.splitlines():
        if line.strip().startswith(iface + ":"):
            fields = line.split(":", 1)[1].split()
            try:
                dbm = float(fields[2].rstrip("."))
            except (IndexError, ValueError):
                return None
            return int(dbm) if -120 < dbm < 0 else None
    return None


def parse_nmcli_ssid(text: str):
    """The connected network's name from `nmcli -t -f ACTIVE,SSID dev wifi list`,
    or None. nmcli escapes a ":" inside a name as "\\:"."""
    for line in text.splitlines():
        if line.startswith("yes:"):
            return line[4:].replace("\\:", ":") or None
    return None


def wifi_ssid():
    try:
        out = subprocess.run(["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi", "list", "--rescan", "no"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_nmcli_ssid(out)


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


FLOWER_SERVICE = "schoolair-flower.service"
# systemctl is-active answers -> what flower_state says instead of the file.
# Anything else (active, activating, reloading, unknown, no systemctl) leaves
# today's reading of calibration.json in charge.
_SERVICE_DOWN = {"inactive": "stopped", "deactivating": "stopped", "failed": "failed"}


def flower_service_state():
    """systemctl's one-word answer for the flower service, or None if unknown."""
    try:
        out = subprocess.run(["systemctl", "is-active", FLOWER_SERVICE],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def flower_status(path: str = FLOWER_CAL, service=flower_service_state) -> dict:
    """The stem's height, whether the flower knows it, and what it is doing
    right now, from the flower service's calibration.json (rewritten on every
    move). The flower writes "activity" only while it moves; "" then means it
    stands still, and an empty retained payload clears the topic.

    calibration.json only says where the stem is, not whether anything is
    driving it: when the flower service is stopped or has failed, flower_state
    says so ("stopped" / "failed") instead, and there is no activity. The
    height is still sent, so you can see where it was parked."""
    try:
        with open(path) as f:
            cal = json.load(f)
    except (OSError, ValueError):
        return {}
    state = cal.get("position_state")
    out = {"flower_state": state} if isinstance(state, str) else {}
    mm = _number(cal.get("current_position_mm"))
    if state == "known" and mm is not None:
        out["flower_height"] = round(mm, 1)
    if out:
        activity = cal.get("activity")
        out["flower_activity"] = activity if isinstance(activity, str) else ""
        down = _SERVICE_DOWN.get(service() if callable(service) else service)
        if down:
            # Kept still on purpose: a motor wire is wrong (detect_flower.sh).
            if os.path.exists(WIRING_FAULT):
                down = "wiring fault"
            out["flower_state"], out["flower_activity"] = down, ""
    return out


def wiring_status() -> str:
    """hardware_record.wiring_summary(), or "" if the record can't be read."""
    try:
        return hardware_record.wiring_summary()
    except Exception:
        return ""


def status_values(ssid=None, wireless_text=None, uptime_text=None, flower=None, wiring=None) -> dict:
    """The every-minute values; anything unreadable is left out."""
    values = {}
    wiring = wiring_status() if wiring is None else wiring
    if wiring:
        values["wiring"] = wiring
    if ssid:
        values["wifi_ssid"] = ssid
    rssi = parse_wireless(wireless_text if wireless_text is not None else _read(PROC_WIRELESS))
    if rssi is not None:
        values["wifi_rssi"] = rssi
    try:
        values["uptime"] = int(float((uptime_text if uptime_text is not None else _read(PROC_UPTIME)).split()[0]))
    except (IndexError, ValueError):
        pass
    values.update(flower or {})
    return values


def status_messages(values: dict, base: str) -> list:
    """Numbers as plain numbers, names (SSID, flower state) as plain text."""
    return [(f"{base}/{k}", v if isinstance(v, str) else json.dumps(v)) for k, v in values.items()]


def flower_change_messages(before: dict, after: dict, base: str) -> list:
    """Only the flower values that changed, checked every POLL_S, so a display
    shows "Rehoming" when the home starts, not up to a minute later."""
    return status_messages({k: v for k, v in after.items() if before.get(k) != v}, base)


# ── Home Assistant discovery ─────────────────────────────────────────────────

# topic name -> (label, unit, Home Assistant device class, diagnostic?)
HA_SENSORS = {
    "co2":           ("CO₂", "ppm", "carbon_dioxide", False),
    "pm1":           ("PM1", "µg/m³", "pm1", False),
    "pm25":          ("PM2.5", "µg/m³", "pm25", False),
    "pm4":           ("PM4", "µg/m³", None, False),
    "pm10":          ("PM10", "µg/m³", "pm10", False),
    "temperature":   ("Temperature", "°C", "temperature", False),
    "humidity":      ("Humidity", "%", "humidity", False),
    "voc":           ("VOC index", None, None, False),
    "nox":           ("NOx index", None, None, False),
    "no2":           ("NO₂", None, None, False),
    "flower_height": ("Flower height", "mm", "distance", False),
    "flower_state":  ("Flower position", None, None, True),
    "flower_activity": ("Flower activity", None, None, True),
    "mode":          ("Mode", None, None, True),
    "wifi_ssid":     ("Wi-Fi network", None, None, True),
    "wifi_rssi":     ("Wi-Fi signal", "dBm", "signal_strength", True),
    "uptime":        ("Uptime", "s", "duration", True),
    "wiring":        ("Wiring", None, None, True),
}
_TEXT_SENSORS = {"flower_state", "flower_activity", "wifi_ssid", "mode", "wiring"}


def discovery_messages(names, unit: str, base: str, info: dict, ha_prefix: str) -> list:
    """One retained config message per value, so Home Assistant makes the
    sensors itself, grouped as one device per unit."""
    kind = info.get("kind", "box")
    device = {
        "identifiers": [f"schoolair_{unit}"],
        "name": f"SchoolAir {'Flower' if kind == 'flower' else 'sensor'} {unit[:5]}",
        "manufacturer": "SchoolAir",
        "model": f"{kind}, {info.get('sensor', 'unknown')} sensor",
        "sw_version": info.get("firmware", "unknown"),
    }
    out = []
    for name in names:
        if name not in HA_SENSORS:
            continue
        label, unit_of, device_class, diagnostic = HA_SENSORS[name]
        cfg = {
            "name": label,
            "unique_id": f"schoolair_{unit}_{name}",
            "state_topic": f"{base}/{name}",
            "availability_topic": f"{base}/online",
            "payload_available": "true",
            "payload_not_available": "false",
            "device": device,
        }
        if name not in _TEXT_SENSORS:
            cfg["state_class"] = "measurement"
        if unit_of:
            cfg["unit_of_measurement"] = unit_of
        if device_class:
            cfg["device_class"] = device_class
        if diagnostic:
            cfg["entity_category"] = "diagnostic"
        out.append((f"{ha_prefix}/sensor/schoolair_{unit}/{name}/config", json.dumps(cfg, ensure_ascii=False)))
    return out


def firmware_version(path: Path = INGEST_PY) -> str:
    try:
        m = re.search(r'^VERSION\s*=\s*"([^"]+)"', path.read_text(), re.M)
        return m.group(1) if m else "unknown"
    except OSError:
        return "unknown"


def unit_info(sticker: str) -> dict:
    try:
        sensor = Path(UNIT_TYPE_FILE).read_text().strip() or "unknown"
    except OSError:
        sensor = "unknown"
    return {
        "v": 1,
        "kind": "flower" if os.path.exists(FLOWER_MARKER) else "box",
        "sensor": sensor,                        # indoor (SEN63C) / outdoor (SEN65)
        "firmware": firmware_version(),
        "sticker": sticker,
    }


def read_latest(path: str = LATEST_FILE):
    """latest.json as a dict, or None if it is missing or half-written."""
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ── The service ──────────────────────────────────────────────────────────────

def _server_config_stamp():
    try:
        return os.stat(mqtt_server_config.PATH).st_mtime_ns
    except OSError:
        return None


def _restart(why: str):
    """Start again with the new broker settings (same process id for systemd)."""
    print(f"[mqtt] {why}: starting again with the new settings")
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable, "-u", *sys.argv])


def main() -> int:
    env = {**read_env(ENV_PATH), **{k: v for k, v in os.environ.items() if k.startswith("MQTT_")}}
    cfg = load_config(env)
    if not cfg["enabled"]:
        print("[mqtt] MQTT_ENABLED=0 in .env: not publishing")
        return 0
    stamp = _server_config_stamp()
    server = mqtt_server_config.load()
    cfg, source = choose_broker(cfg, env, server, unit_channel())
    if source == "server":
        print(f"[mqtt] the school opted in to real-time data: public broker {cfg['host']}")
    if source == "none":
        print("[mqtt] no broker: real-time data is off for this school; waiting for the server")
        while True:                                     # the school may opt in later
            time.sleep(1)
            if _server_config_stamp() != stamp:
                _restart("the server changed the public broker settings")

    import paho.mqtt.client as mqtt               # on the Pi only; tests don't need it

    serial = device_identity.read_cpu_serial()
    unit = public_id(serial)
    base = f"{cfg['prefix']}/{unit}"
    login = f"as {cfg['username']}" if cfg["username"] else "without a login"
    address = cfg["host"]
    if source == "default" and cfg["host"] == DEFAULT_HOST:
        while (address := private_broker_address(DEFAULT_HOST)) is None:
            print(f"[mqtt] {DEFAULT_HOST} is not on this network (or not a private address): "
                  f"not publishing; looking again in {RESOLVE_RETRY_S} s")
            for _ in range(RESOLVE_RETRY_S):           # the school may opt in meanwhile
                time.sleep(1)
                if _server_config_stamp() != stamp:
                    _restart("the server changed the public broker settings")
    print(f"[mqtt] unit {unit} (sticker {unit[:5]}) -> {cfg['host']} ({address}):{cfg['port']} "
          f"{'TLS' if cfg['tls'] else 'plain'}, {login}, topics {base}/...")
    # A name that does not resolve yet (no network at boot) counts as public.
    private = broker_is_private(address)
    cfg["ha"], send_ssid = broker_extras(cfg, private)
    print(f"[mqtt] {'private' if private else 'public'} broker: Home Assistant discovery "
          f"{'on' if cfg['ha'] else 'off'}, Wi-Fi name {'sent' if send_ssid else 'not sent'}")

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"schoolair-{unit}")
    if cfg["username"]:
        client.username_pw_set(cfg["username"], cfg["password"] or None)
    if cfg["tls"]:
        client.tls_set()                          # the system's CA certificates
    client.will_set(f"{base}/online", "false", qos=1, retain=True)
    client.reconnect_delay_set(min_delay=5, max_delay=300)

    def on_connect(c, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            print(f"[mqtt] broker refused the connection: {reason_code}")
            return
        print("[mqtt] connected")
        c.publish(f"{base}/online", "true", qos=1, retain=True)
        c.publish(f"{base}/info", json.dumps(unit_info(unit[:5])), qos=1, retain=True)
        pending["announce"] = pending["status"] = True   # (re)send both from the main loop

    def on_disconnect(c, userdata, flags, reason_code, properties):
        print(f"[mqtt] disconnected ({reason_code}); reconnecting by itself")

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    pending = {"announce": False, "status": False}
    client.connect_async(address, cfg["port"], keepalive=KEEPALIVE_S)
    client.loop_start()                           # network in a background thread

    sent = set()                                  # topics given a retained value: cleared on opt-out
    publish_raw = client.publish

    def publish(topic, payload, qos=0, retain=False):
        if retain:
            sent.add(topic)
        return publish_raw(topic, payload, qos=qos, retain=retain)

    client.publish = publish

    def follow_server_settings():
        """The school switched real-time data on or off (or the login changed)."""
        nonlocal stamp
        now = _server_config_stamp()
        if now == stamp:
            return
        stamp = now
        if source == "env":
            return                                # a hand-set broker is not the server's to change
        new = mqtt_server_config.load()
        if source == "server" and not (new and new.get("public")):
            # Opted out: the broker forgets this unit's values, then we leave.
            if client.is_connected():
                for topic, payload in clear_messages(sent | {f"{base}/online", f"{base}/info"}):
                    try:
                        publish_raw(topic, payload, qos=1, retain=True).wait_for_publish(5)
                    except (RuntimeError, ValueError) as e:
                        print(f"[mqtt] could not clear {topic}: {e}")
                print(f"[mqtt] real-time data turned off: cleared {len(sent)} topics on {cfg['host']}")
            else:
                print("[mqtt] real-time data turned off while not connected: the broker keeps the last values")
            client.disconnect()
            client.loop_stop()
        _restart("the server changed the public broker settings")

    last_seen, last_status, announced = None, 0.0, set()
    last_flower = None    # flower values last sent: a change goes out at once (a home lasts ~1.5 min)

    def announce(names):
        """Home Assistant config for values not announced since the (re)connect."""
        new = [n for n in names if n not in announced]
        if cfg["ha"] and new:
            for topic, payload in discovery_messages(new, unit, base, unit_info(unit[:5]), cfg["ha_prefix"]):
                client.publish(topic, payload, qos=1, retain=True)
        announced.update(new)

    while True:
        if pending["announce"]:
            pending["announce"] = False
            announced.clear()
        connected = client.is_connected()
        if connected and (pending["status"] or time.monotonic() - last_status >= STATUS_EVERY_S):
            pending["status"] = False
            flower = flower_status() if os.path.exists(FLOWER_MARKER) else {}
            values = status_values(ssid=wifi_ssid() if send_ssid else None, flower=flower)
            for topic, payload in status_messages(values, base):
                client.publish(topic, payload, qos=0, retain=True)
            announce(values)
            last_status, last_flower = time.monotonic(), flower
        elif connected and os.path.exists(FLOWER_MARKER):
            flower = flower_status()
            if flower and flower != last_flower:
                for topic, payload in flower_change_messages(last_flower or {}, flower, base):
                    client.publish(topic, payload, qos=0, retain=True)
                announce(flower)
                last_flower = flower
        doc = read_latest()
        key = None if doc is None else (doc.get("recorded_at"), doc.get("error"))
        # Only a sample actually handed to the broker counts as sent, so the
        # current one goes out as soon as the (re)connection is up. Samples
        # taken while offline are not queued: this is a live feed, and the
        # server keeps the history.
        if doc is not None and key != last_seen and connected:
            messages = messages_for(doc, base)
            for topic, payload in messages:
                client.publish(topic, payload, qos=0, retain=True)
            announce(t.rsplit("/", 1)[1] for t, _ in messages)
            last_seen = key
        follow_server_settings()
        time.sleep(POLL_S)


if __name__ == "__main__":
    sys.exit(main())
