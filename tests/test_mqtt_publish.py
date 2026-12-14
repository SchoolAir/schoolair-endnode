"""tests/test_mqtt_publish.py: the MQTT feed (mqtt_publish.py).

Pure parts on a laptop; one end-to-end test against a real local Mosquitto
(skipped when mosquitto isn't installed) checks the retained topics, the
password, and the "last will" that marks a vanished unit offline.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import device_identity  # noqa: E402
import mqtt_publish as mp  # noqa: E402

GOOD = {
    "data": {"sen6x": {"co2": 905, "pm10": 1.04, "pm25": 3.1, "pm40": 3.9, "pm100": 4.0,
                       "temp": 21.437, "humidity": 48.2}},
    "recorded_at": "2026-11-26T22:41:00+00:00",
}


# ── unit ID ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("serial", ["00000000a1b2c3d4", "10000000deadbeef", "0000000012345678"])
def test_public_id_starts_with_the_sticker_id(serial):
    pid = mp.public_id(serial)
    assert len(pid) == 10
    assert pid[:5] == device_identity.short_id(serial)


def test_public_id_uses_the_sticker_alphabet():
    assert set(mp.public_id("00000000a1b2c3d4")) <= set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")


def test_public_ids_differ_between_units():
    ids = {mp.public_id(f"{i:016x}") for i in range(2000)}
    assert len(ids) == 2000


# ── settings ─────────────────────────────────────────────────────────────────

def test_on_by_default_and_off_only_when_turned_off():
    # Martin, 2026-11-27: "standard and on unless turned off"
    assert mp.load_config({})["enabled"] is True
    for off in ("0", "false", "no", "off"):
        assert mp.load_config({"MQTT_ENABLED": off})["enabled"] is False
    assert mp.load_config({})["ha"] is None                   # decided by the broker: broker_extras
    assert mp.load_config({"MQTT_HA_DISCOVERY": "0"})["ha"] is False


def _resolves_to(*addrs):
    return lambda host, port, type=None: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addrs]


def test_public_broker_gets_no_wifi_name_and_no_home_assistant_discovery():
    """mqtt.schoolair.org is anonymous-read: a school's Wi-Fi name would say where the unit is,
    and its ACL only lets units write schoolair/v1/# (homeassistant/ would be dropped)."""
    assert mp.broker_is_private("mqtt.schoolair.org", resolve=_resolves_to("34.1.2.3")) is False
    assert mp.broker_is_private("cp-localmqtt.com", resolve=_resolves_to("192.168.6.47")) is True
    assert mp.broker_is_private("localhost", resolve=_resolves_to("127.0.0.1")) is True
    assert mp.broker_is_private("mixed", resolve=_resolves_to("192.168.1.2", "34.1.2.3")) is False
    def unresolvable(*a, **k):
        raise socket.gaierror("no network yet")
    assert mp.broker_is_private("mqtt.schoolair.org", resolve=unresolvable) is False
    assert mp.broker_extras(mp.load_config({}), private=False) == (False, False)
    assert mp.broker_extras(mp.load_config({}), private=True) == (True, True)
    assert mp.broker_extras(mp.load_config({"MQTT_HA_DISCOVERY": "1", "MQTT_SEND_SSID": "1"}), private=False) == (True, True)
    assert mp.broker_extras(mp.load_config({"MQTT_HA_DISCOVERY": "0", "MQTT_SEND_SSID": "0"}), private=True) == (False, False)


def test_config_from_env(tmp_path):
    env = tmp_path / ".env"
    env.write_text('AUTH_TOKEN=x\nMQTT_ENABLED=1\nMQTT_USERNAME="unit"\nMQTT_PASSWORD=p=w\n'
                   "# MQTT_PORT=9\nMQTT_TOPIC_PREFIX=test/units/\n")
    cfg = mp.load_config(mp.read_env(env))
    assert cfg["enabled"] and not cfg["tls"]
    assert (cfg["host"], cfg["port"]) == ("cp-localmqtt.com", 1883)     # the commented port is ignored
    assert (cfg["username"], cfg["password"]) == ("unit", "p=w")        # "=" inside a password survives
    assert cfg["prefix"] == "test/units"


def test_missing_env_file_means_the_defaults(tmp_path):
    cfg = mp.load_config(mp.read_env(tmp_path / "nope"))
    assert cfg["enabled"] and cfg["host"] == "cp-localmqtt.com"


def test_main_does_nothing_when_off(monkeypatch, tmp_path, capsys):
    (tmp_path / ".env").write_text("MQTT_ENABLED=0\n")
    monkeypatch.setattr(mp, "ENV_PATH", tmp_path / ".env")
    for k in list(os.environ):
        if k.startswith("MQTT_"):
            monkeypatch.delenv(k)
    assert mp.main() == 0
    assert "not publishing" in capsys.readouterr().out


def test_tls_can_be_switched_on():
    assert mp.load_config({"MQTT_TLS": "1"})["tls"] is True


# ── messages ─────────────────────────────────────────────────────────────────

def test_one_plain_number_per_topic():
    msgs = dict(mp.messages_for(GOOD, "p/U"))
    assert msgs["p/U/co2"] == "905"
    assert msgs["p/U/pm25"] == "3.1"
    assert msgs["p/U/temperature"] == "21.44"
    assert msgs["p/U/humidity"] == "48.2"


def test_sensirion_pm_names_are_translated():
    # Sensirion's pm10 is PM1.0 and its pm100 is PM10.
    msgs = dict(mp.messages_for(GOOD, "p/U"))
    assert msgs["p/U/pm1"] == "1.04"
    assert msgs["p/U/pm4"] == "3.9"
    assert msgs["p/U/pm10"] == "4.0"


def test_readings_json_carries_everything():
    r = json.loads(dict(mp.messages_for(GOOD, "p/U"))["p/U/readings"])
    assert r["v"] == 1 and r["t"] == GOOD["recorded_at"]
    assert r["co2"] == 905 and r["pm10"] == 4.0 and r["pm1"] == 1.04
    assert "mode" not in r


def test_null_values_are_left_out_not_faked():
    doc = {"data": {"sen6x": {"co2": None, "pm25": 2.0, "temp": float("nan")}}, "recorded_at": "t"}
    msgs = dict(mp.messages_for(doc, "p/U"))
    assert "p/U/co2" not in msgs and "p/U/temperature" not in msgs
    assert msgs["p/U/pm25"] == "2.0"


def test_failed_read_sends_only_an_error():
    doc = {"data": None, "recorded_at": "t", "error": "Sensor script failed: x"}
    assert mp.messages_for(doc, "p/U") == [("p/U/readings", json.dumps({"v": 1, "t": "t", "error": "sensor"}))]


def test_outdoor_unit_sends_voc_and_nox():
    doc = {"data": {"sen6x": {"voc": 102, "nox": 1, "pm25": 3}}, "recorded_at": "t"}
    msgs = dict(mp.messages_for(doc, "p/U"))
    assert msgs["p/U/voc"] == "102" and msgs["p/U/nox"] == "1" and "p/U/co2" not in msgs


def test_demo_mode_is_marked():
    r = json.loads(dict(mp.messages_for({**GOOD, "mode": "demo"}, "p/U"))["p/U/readings"])
    assert r["mode"] == "demo"
    assert dict(mp.messages_for({**GOOD, "mode": "demo"}, "p/U"))["p/U/mode"] == "demo"
    assert dict(mp.messages_for(GOOD, "p/U"))["p/U/mode"] == "normal"
    assert "p/U/mode" not in dict(mp.messages_for({"recorded_at": "t", "error": "x"}, "p/U"))   # failed read: keep the last


def test_mode_is_a_text_sensor_for_home_assistant():
    (topic, payload), = mp.discovery_messages(["mode"], "X76VJRCCFP", "b", {"kind": "flower", "sticker": "X76VJ"}, "homeassistant")
    assert "unit_of_measurement" not in json.loads(payload)


def test_info_says_flower_or_box(tmp_path, monkeypatch):
    marker, utype = tmp_path / "flower", tmp_path / "type"
    utype.write_text("indoor\n")
    monkeypatch.setattr(mp, "FLOWER_MARKER", str(marker))
    monkeypatch.setattr(mp, "UNIT_TYPE_FILE", str(utype))
    assert mp.unit_info("ABCDE")["kind"] == "box"
    marker.touch()
    info = mp.unit_info("ABCDE")
    assert info["kind"] == "flower" and info["sensor"] == "indoor" and info["sticker"] == "ABCDE"
    assert info["firmware"] == mp.firmware_version() != "unknown"


def test_read_latest_tolerates_missing_and_broken_files(tmp_path):
    assert mp.read_latest(str(tmp_path / "none")) is None
    (tmp_path / "bad").write_text("{half")
    assert mp.read_latest(str(tmp_path / "bad")) is None


# ── service file ─────────────────────────────────────────────────────────────

def test_service_runs_the_publisher_as_admin_from_the_venv():
    unit = (ROOT / "deploy" / "schoolair-mqtt.service").read_text()
    assert "User=admin" in unit
    assert "ExecStart=/home/admin/schoolair/.venv/bin/python -u /home/admin/schoolair/mqtt_publish.py" in unit
    assert "Restart=on-failure" in unit      # exit 0 when off must not loop


def test_paho_is_pinned():
    assert "paho-mqtt==2.1.0" in (ROOT / "requirements.txt").read_text().splitlines()


def test_no_real_credentials_in_env_example():
    text = (ROOT / ".env.example").read_text()
    assert "# MQTT_PASSWORD=<unit password>" in text


# ── end to end, against a real local broker ──────────────────────────────────

MOSQUITTO = shutil.which("mosquitto") or "/opt/homebrew/sbin/mosquitto"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(params=["password", "anonymous"])
def broker(request, tmp_path):
    paho = pytest.importorskip("paho.mqtt.client")
    if not os.path.exists(MOSQUITTO):
        pytest.skip("mosquitto not installed")
    passwd = shutil.which("mosquitto_passwd") or str(Path(MOSQUITTO).parent.parent / "bin" / "mosquitto_passwd")
    pwfile = tmp_path / "pw"
    subprocess.run([passwd, "-c", "-b", str(pwfile), "unit", "unitpw"], check=True, capture_output=True)
    subprocess.run([passwd, "-b", str(pwfile), "viewer", "viewpw"], check=True, capture_output=True)
    port = _free_port()
    conf = tmp_path / "m.conf"
    if request.param == "password":
        conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous false\npassword_file {pwfile}\n")
    else:                                   # like the in-house test broker, cp-localmqtt.com
        conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
    proc = subprocess.Popen([MOSQUITTO, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.1)
    yield paho, port, request.param
    proc.terminate()
    proc.wait(5)


def _subscribe(paho, port, user, pw, topic, seconds=3.0):
    got, codes = {}, []
    c = paho.Client(paho.CallbackAPIVersion.VERSION2)
    c.username_pw_set(user, pw)
    c.on_connect = lambda cl, u, f, rc, p: (codes.append(rc), cl.subscribe(topic))
    c.on_message = lambda cl, u, m: got.__setitem__(m.topic, m.payload.decode())
    c.connect("127.0.0.1", port)
    c.loop_start()
    time.sleep(seconds)
    c.loop_stop()
    c.disconnect()
    return got, codes


def test_end_to_end_retained_topics_password_and_last_will(broker, tmp_path, monkeypatch):
    paho, port, mode = broker
    login = "MQTT_USERNAME=unit\nMQTT_PASSWORD=unitpw\n" if mode == "password" else ""
    latest = tmp_path / "latest.json"
    latest.write_text(json.dumps(GOOD))
    uptime, wireless = tmp_path / "uptime", tmp_path / "wireless"
    uptime.write_text("3600.4 100.0\n")
    wireless.write_text(WIRELESS)
    env = tmp_path / ".env"
    env.write_text(f"MQTT_ENABLED=1\nMQTT_HOST=127.0.0.1\nMQTT_PORT={port}\nMQTT_TLS=0\n"
                   + login + "MQTT_TOPIC_PREFIX=t/units\n")
    clean = {k: v for k, v in os.environ.items() if not k.startswith("MQTT_")}
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "mqtt_publish.py")],
        env={**clean, "PYTHONUNBUFFERED": "1", "SCHOOLAIR_ENV": str(env), "LATEST_READING_FILE": str(latest),
             "FLOWER_MARKER": str(tmp_path / "no-flower"), "UNIT_TYPE_FILE": str(tmp_path / "no-type"),
             "PROC_UPTIME": str(uptime), "PROC_WIRELESS": str(wireless)},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        time.sleep(3)                                    # connect + first publish
        # A new subscriber gets every retained value at once (the "quick graph").
        got, _ = _subscribe(paho, port, "viewer", "viewpw", "t/units/#")
        unit = next(t.split("/")[2] for t in got)
        base = f"t/units/{unit}"
        assert got[f"{base}/co2"] == "905"
        assert got[f"{base}/pm10"] == "4.0"
        assert got[f"{base}/online"] == "true"
        assert json.loads(got[f"{base}/info"])["kind"] == "box"
        assert json.loads(got[f"{base}/readings"])["co2"] == 905
        # Home Assistant finds the unit by itself: retained discovery configs.
        ha, _ = _subscribe(paho, port, "viewer", "viewpw", "homeassistant/#", seconds=1.5)
        cfg = json.loads(ha[f"homeassistant/sensor/schoolair_{unit}/co2/config"])
        assert cfg["state_topic"] == f"{base}/co2"
        # Every minute: uptime (and Wi-Fi, flower on a Pi), from the fake /proc.
        assert got[f"{base}/uptime"] == "3600"
        assert got[f"{base}/wifi_rssi"] == "-48"

        # A new sample is published within a couple of seconds.
        latest.write_text(json.dumps({**GOOD, "recorded_at": "later",
                                      "data": {"sen6x": {**GOOD["data"]["sen6x"], "co2": 1200}}}))
        time.sleep(2.5)
        got, _ = _subscribe(paho, port, "viewer", "viewpw", f"{base}/co2", seconds=1.5)
        assert got[f"{base}/co2"] == "1200"
    finally:
        proc.kill()                                       # vanish without a goodbye
        out = proc.communicate(timeout=5)[0]
    assert "connected" in out, out

    # Killed without a goodbye: the broker publishes the last will at once
    # (the socket closed), so apps see the unit go offline.
    got, _ = _subscribe(paho, port, "viewer", "viewpw", f"{base}/online", seconds=1.5)
    assert got[f"{base}/online"] == "false"

    if mode == "password":
        # The password matters: a wrong one is refused.
        _, codes = _subscribe(paho, port, "viewer", "wrong", "#", seconds=1.0)
        assert codes and codes[0].is_failure


def test_setup_installs_enables_and_restarts_the_feed():
    setup = (ROOT / "schoolair_setup.sh").read_text()
    loop = next(l for l in setup.splitlines() if l.startswith("for svc in sen6x.service"))
    assert "schoolair-mqtt.service" in loop                       # installed with the others
    assert "systemctl enable schoolair-mqtt.service" in setup
    assert "systemctl restart schoolair-mqtt.service" in setup     # new code / .env on update
    assert 'chk "paho-mqtt importable"' in setup


# ── the default broker's guard ───────────────────────────────────────────────

def _resolver(*addrs):
    def resolve(host, port, type=None):
        if not addrs:
            raise socket.gaierror("not found")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addrs]
    return resolve


def test_default_broker_used_on_the_cp_network():
    assert mp.private_broker_address("cp-localmqtt.com", _resolver("192.168.6.47")) == "192.168.6.47"


def test_default_broker_not_used_anywhere_else():
    # A school: the name is unknown. Or someone bought the name: a public address.
    assert mp.private_broker_address("cp-localmqtt.com", _resolver()) is None
    assert mp.private_broker_address("cp-localmqtt.com", _resolver("52.57.248.25")) is None
    assert mp.private_broker_address("cp-localmqtt.com", _resolver("127.0.0.1")) is None


def test_main_waits_instead_of_sending_when_the_default_broker_is_not_private(monkeypatch, tmp_path, capsys):
    (tmp_path / ".env").write_text("")
    monkeypatch.setattr(mp, "ENV_PATH", tmp_path / ".env")
    for k in list(os.environ):
        if k.startswith("MQTT_"):
            monkeypatch.delenv(k)
    pytest.importorskip("paho.mqtt.client")
    monkeypatch.setattr(mp, "private_broker_address", lambda host: None)
    monkeypatch.setattr(mp.device_identity, "read_cpu_serial", lambda: "00000000a1b2c3d4")
    monkeypatch.setattr(mp, "unit_channel", lambda: "dev")       # a test unit

    class Stop(Exception):
        pass

    def no_sleep(s):
        raise Stop
    monkeypatch.setattr(mp.time, "sleep", no_sleep)
    with pytest.raises(Stop):
        mp.main()
    assert "not on this network" in capsys.readouterr().out


def test_main_on_a_school_unit_not_opted_in_publishes_nowhere(monkeypatch, tmp_path, capsys):
    (tmp_path / ".env").write_text("")
    monkeypatch.setattr(mp, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setenv("MQTT_SERVER_CONFIG", str(tmp_path / "none.json"))
    for k in list(os.environ):
        if k.startswith("MQTT_") and k != "MQTT_SERVER_CONFIG":
            monkeypatch.delenv(k)
    monkeypatch.setattr(mp.mqtt_server_config, "load", lambda *a: None)
    monkeypatch.setattr(mp, "unit_channel", lambda: "stable")
    looked = []
    monkeypatch.setattr(mp, "private_broker_address", lambda host: looked.append(host))

    class Stop(Exception):
        pass

    def no_sleep(s):
        raise Stop
    monkeypatch.setattr(mp.time, "sleep", no_sleep)
    with pytest.raises(Stop):
        mp.main()
    assert "real-time data is off" in capsys.readouterr().out
    assert looked == []                                          # never looks for the office broker


# ── every minute: Wi-Fi, uptime, flower ──────────────────────────────────────

WIRELESS = """Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE
 face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22
 wlan0: 0000   62.  -48.  -256        0      0      0     27      0        0
"""


def test_wifi_signal_from_proc():
    assert mp.parse_wireless(WIRELESS) == -48
    assert mp.parse_wireless("") is None
    assert mp.parse_wireless(WIRELESS.replace("-48.", "0.")) is None     # not associated


def test_wifi_name_from_nmcli():
    assert mp.parse_nmcli_ssid("no:Other\nyes:CP-IOT\n") == "CP-IOT"
    assert mp.parse_nmcli_ssid("yes:Room 4\\: lab\n") == "Room 4: lab"
    assert mp.parse_nmcli_ssid("no:Other\n") is None


def test_flower_height_only_when_the_flower_knows_it(tmp_path):
    cal = tmp_path / "calibration.json"
    cal.write_text(json.dumps({"current_position_mm": 64.123, "position_state": "known"}))
    assert mp.flower_status(str(cal), service="active") == {"flower_state": "known", "flower_height": 64.1, "flower_activity": ""}
    cal.write_text(json.dumps({"current_position_mm": None, "position_state": "unknown"}))
    assert mp.flower_status(str(cal), service="active") == {"flower_state": "unknown", "flower_activity": ""}
    cal.write_text("{broken")
    assert mp.flower_status(str(cal), service="active") == {}


def test_flower_activity_while_it_moves(tmp_path):
    """Flower-End-node PR #7: "activity" is in calibration.json only while it moves."""
    cal = tmp_path / "calibration.json"
    cal.write_text(json.dumps({"current_position_mm": 20.0, "position_state": "moving", "activity": "homing"}))
    assert mp.flower_status(str(cal), service="active") == {"flower_state": "moving", "flower_activity": "homing"}
    msgs = dict(mp.status_messages(mp.flower_status(str(cal), service="active"), "b"))
    assert msgs == {"b/flower_state": "moving", "b/flower_activity": "homing"}
    cal.write_text(json.dumps({"current_position_mm": 69.0, "position_state": "known"}))
    assert dict(mp.status_messages(mp.flower_status(str(cal), service="active"), "b"))["b/flower_activity"] == ""   # clears the retained value


@pytest.mark.parametrize("answer, state", [("inactive", "stopped"), ("deactivating", "stopped"), ("failed", "failed")])
def test_flower_state_says_when_the_flower_service_is_not_running(tmp_path, answer, state):
    """calibration.json still says "known" when the service is stopped; the topic must not."""
    cal = tmp_path / "calibration.json"
    cal.write_text(json.dumps({"current_position_mm": 7.5, "position_state": "known"}))
    assert mp.flower_status(str(cal), service=answer) == {"flower_state": state, "flower_height": 7.5, "flower_activity": ""}
    cal.write_text(json.dumps({"current_position_mm": 20.0, "position_state": "moving", "activity": "homing"}))
    assert mp.flower_status(str(cal), service=lambda: answer) == {"flower_state": state, "flower_activity": ""}


@pytest.mark.parametrize("answer", ["active", "activating", "reloading", "unknown", None])
def test_flower_state_from_the_file_while_the_service_runs_or_is_unknown(tmp_path, answer):
    cal = tmp_path / "calibration.json"
    cal.write_text(json.dumps({"current_position_mm": 7.5, "position_state": "known"}))
    assert mp.flower_status(str(cal), service=answer)["flower_state"] == "known"


def test_flower_service_state_asks_systemctl(monkeypatch):
    calls = []
    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 3, stdout="inactive\n", stderr="")
    monkeypatch.setattr(mp.subprocess, "run", fake_run)
    assert mp.flower_service_state() == "inactive"
    assert calls == [["systemctl", "is-active", "schoolair-flower.service"]]
    def no_systemctl(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(mp.subprocess, "run", no_systemctl)
    assert mp.flower_service_state() is None


def test_flower_change_sends_only_what_changed():
    before = {"flower_state": "known", "flower_height": 64.1, "flower_activity": ""}
    after = {"flower_state": "moving", "flower_activity": "homing"}
    assert mp.flower_change_messages(before, after, "b") == [("b/flower_state", "moving"), ("b/flower_activity", "homing")]
    assert mp.flower_change_messages(after, dict(after), "b") == []
    assert mp.flower_change_messages({}, before, "b")[0] == ("b/flower_state", "known")


def test_flower_activity_is_a_text_sensor_for_home_assistant():
    (topic, payload), = mp.discovery_messages(["flower_activity"], "X76VJRCCFP", "b", {"kind": "flower", "sticker": "X76VJ"}, "homeassistant")
    cfg = json.loads(payload)
    assert "unit_of_measurement" not in cfg and "state_class" not in cfg


def test_status_messages():
    values = mp.status_values(ssid="CP-IOT", wireless_text=WIRELESS, uptime_text="86400.52 1000.0\n",
                              flower={"flower_height": 64.1, "flower_state": "known"})
    msgs = dict(mp.status_messages(values, "b"))
    assert msgs == {"b/wifi_ssid": "CP-IOT", "b/wifi_rssi": "-48", "b/uptime": "86400",
                    "b/flower_height": "64.1", "b/flower_state": "known"}
    assert mp.status_values(ssid=None, wireless_text="", uptime_text="") == {}


# ── Home Assistant discovery ─────────────────────────────────────────────────

def test_discovery_one_device_per_unit_with_units_and_classes():
    info = {"kind": "flower", "sensor": "indoor", "firmware": "2.3.30"}
    msgs = dict(mp.discovery_messages(["co2", "pm25", "wifi_ssid", "readings"], "X76VJRCCFP",
                                      "s/X76VJRCCFP", info, "homeassistant"))
    assert set(msgs) == {f"homeassistant/sensor/schoolair_X76VJRCCFP/{n}/config" for n in ("co2", "pm25", "wifi_ssid")}
    co2 = json.loads(msgs["homeassistant/sensor/schoolair_X76VJRCCFP/co2/config"])
    assert co2["state_topic"] == "s/X76VJRCCFP/co2"
    assert (co2["unit_of_measurement"], co2["device_class"], co2["state_class"]) == ("ppm", "carbon_dioxide", "measurement")
    assert co2["availability_topic"] == "s/X76VJRCCFP/online" and co2["payload_not_available"] == "false"
    assert co2["device"]["name"] == "SchoolAir Flower X76VJ" and co2["device"]["sw_version"] == "2.3.30"
    ssid = json.loads(msgs["homeassistant/sensor/schoolair_X76VJRCCFP/wifi_ssid/config"])
    assert ssid["entity_category"] == "diagnostic" and "state_class" not in ssid
    assert json.loads(msgs["homeassistant/sensor/schoolair_X76VJRCCFP/pm25/config"])["unit_of_measurement"] == "µg/m³"


def test_every_published_value_has_a_discovery_entry():
    names = set(mp.METRICS.values()) | {"no2", "wifi_ssid", "wifi_rssi", "uptime", "flower_height", "flower_state"}
    assert names <= set(mp.HA_SENSORS)


def test_end_to_end_school_opts_in_then_out(broker, tmp_path):
    """The server's reply turns the public broker on (the unit was waiting for
    its default broker), then off: the broker forgets every value it had."""
    paho, port, mode = broker
    if mode != "password":
        pytest.skip("the public broker always needs the unit's login")
    latest = tmp_path / "latest.json"
    latest.write_text(json.dumps(GOOD))
    env = tmp_path / ".env"
    env.write_text("MQTT_ENABLED=1\nMQTT_TOPIC_PREFIX=t/units\n")    # no MQTT_HOST: not hand-set
    server = tmp_path / "mqtt-server.json"
    clean = {k: v for k, v in os.environ.items() if not k.startswith("MQTT_")}
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "mqtt_publish.py")],
        env={**clean, "PYTHONUNBUFFERED": "1", "SCHOOLAIR_ENV": str(env), "LATEST_READING_FILE": str(latest),
             "FLOWER_MARKER": str(tmp_path / "no-flower"), "UNIT_TYPE_FILE": str(tmp_path / "no-type"),
             "PROC_UPTIME": str(tmp_path / "none"), "PROC_WIRELESS": str(tmp_path / "none"),
             "MQTT_SERVER_CONFIG": str(server), "SCHOOLAIR_MQTT_DEFAULT_HOST": "default-broker.invalid"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        time.sleep(1.5)
        got, _ = _subscribe(paho, port, "viewer", "viewpw", "t/units/#", seconds=1.0)
        assert got == {}                                  # not opted in: nothing anywhere
        server.write_text(json.dumps({"public": True, "host": "127.0.0.1", "port": port, "tls": False,
                                      "username": "unit", "password": "unitpw"}))
        time.sleep(4)                                     # notices, starts again, connects, publishes
        got, _ = _subscribe(paho, port, "viewer", "viewpw", "t/units/#", seconds=1.0)
        unit = next(t.split("/")[2] for t in got)
        base = f"t/units/{unit}"
        assert got[f"{base}/co2"] == "905" and got[f"{base}/online"] == "true"
        server.write_text(json.dumps({"public": False}))
        time.sleep(4)
        got, _ = _subscribe(paho, port, "viewer", "viewpw", "#", seconds=1.0)
        assert got == {f"{base}/online": "false"}, got   # every retained value cleared
        assert proc.poll() is None                        # still running, waiting for its default
    finally:
        proc.kill()
        out = proc.communicate(timeout=5)[0]
    assert "public broker 127.0.0.1" in out and "real-time data turned off: cleared" in out, out


# ── wiring (hardware_record.py, "Wiring faults") ──────────────────────────────

def test_the_wiring_check_goes_out_with_the_status(hardware_file):
    assert "wiring" not in mp.status_values(ssid=None, wireless_text="", uptime_text="")   # not checked yet
    import hardware_record as hr
    hr.set_motor_wiring(["IN4-open"])
    assert mp.status_values(ssid=None, wireless_text="", uptime_text="")["wiring"] == "IN4-open"
    assert mp.status_values(ssid=None, wireless_text="", uptime_text="", wiring="ok") == {"wiring": "ok"}


def test_wiring_is_a_diagnostic_text_sensor_in_home_assistant():
    cfg = json.loads(dict(mp.discovery_messages(["wiring"], "ABCDE12345", "b", {}, "homeassistant"))[
        "homeassistant/sensor/schoolair_ABCDE12345/wiring/config"])
    assert cfg["entity_category"] == "diagnostic" and "state_class" not in cfg


def test_a_flower_kept_still_by_a_wiring_fault_says_so(tmp_path, monkeypatch):
    cal = tmp_path / "calibration.json"
    cal.write_text(json.dumps({"current_position_mm": 7.5, "position_state": "known"}))
    fault = tmp_path / "fault"
    monkeypatch.setattr(mp, "WIRING_FAULT", str(fault))
    assert mp.flower_status(str(cal), service="inactive")["flower_state"] == "stopped"
    fault.write_text("IN4-open\n")
    assert mp.flower_status(str(cal), service="inactive")["flower_state"] == "wiring fault"
    assert mp.flower_status(str(cal), service="active")["flower_state"] == "known"
