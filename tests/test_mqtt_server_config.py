"""tests/test_mqtt_server_config.py

The public broker settings the server gives a unit (mqtt_server_config.py)
and how the publisher picks its broker from them (mqtt_publish.choose_broker).
A school's real-time data choice comes as the server's broker list
(schoolair-server src/utils/mqttConfig.ts): a reply without "mqtt" changes
nothing, a list without a public entry turns it off, and a broker set by hand
still wins.
"""

import json
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mqtt_publish as mp  # noqa: E402
import mqtt_server_config as msc  # noqa: E402

PUBLIC = {"id": "b1", "name": "SchoolAir public", "host": "mqtt.schoolair.org", "port": 8883,
          "tls": True, "lan_only": False, "username": "X76VJRCCFP",
          "password": "U4WvZ1jpeDXGcUNpb4U_-vrS", "topic_prefix": "schoolair/v1/units"}
LAN = {**PUBLIC, "id": "b0", "name": "Can Picard", "host": "cp-localmqtt.com", "port": 1883,
       "tls": False, "lan_only": True, "username": None, "password": None}
REPLY_ON = {"mqtt": {"brokers": [PUBLIC]}}
ON = {"public": True, "host": "mqtt.schoolair.org", "port": 8883, "tls": True,
      "username": "X76VJRCCFP", "password": "U4WvZ1jpeDXGcUNpb4U_-vrS",
      "prefix": "schoolair/v1/units"}                 # the unit's saved form
OFF = {"public": False}


def test_never_heard_means_off(tmp_path):
    assert msc.load(str(tmp_path / "mqtt-server.json")) is None


def test_saves_the_block_owner_only_and_only_when_it_changed(tmp_path, capsys):
    path = str(tmp_path / "config" / "mqtt-server.json")
    assert msc.save_from_reply(REPLY_ON, path) is True
    assert msc.load(path) == ON
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600          # holds the unit's password
    assert "public broker ON: mqtt.schoolair.org" in capsys.readouterr().out
    assert "U4Wv" not in capsys.readouterr().out
    assert msc.save_from_reply({"mqtt": {"brokers": [dict(PUBLIC)]}}, path) is False   # same again: no SD write


def test_a_reply_without_mqtt_is_no_news(tmp_path):
    path = str(tmp_path / "mqtt-server.json")
    msc.save_from_reply(REPLY_ON, path)
    for reply in ({}, {"criteria": []}, None, "x"):
        assert msc.save_from_reply(reply, path) is False
    assert msc.load(path) == ON


def test_an_empty_list_turns_it_off(tmp_path):
    path = str(tmp_path / "mqtt-server.json")
    msc.save_from_reply(REPLY_ON, path)
    assert msc.save_from_reply({"mqtt": {"brokers": []}}, path) is True
    assert msc.load(path) == OFF


def test_a_list_without_a_public_entry_is_off():
    no_public = [
        [LAN],                                                    # LAN only
        [{**PUBLIC, "lan_only": True}],
        [{k: v for k, v in PUBLIC.items() if k != "lan_only"}],   # not said: not public
        [{**PUBLIC, "host": "192.168.6.47"}], [{**PUBLIC, "host": "10.0.0.2"}],
        [{**PUBLIC, "host": "127.0.0.1"}], [{**PUBLIC, "host": "homeassistant.local"}],
        [{**PUBLIC, "host": "mosquitto"}], [{**PUBLIC, "host": ""}], [{**PUBLIC, "host": None}],
        [{**PUBLIC, "password": None}], [{**PUBLIC, "username": ""}],   # no login
        [{**PUBLIC, "port": 0}], [{**PUBLIC, "port": "8883"}], [{**PUBLIC, "port": True}],
        [None, "x", 3],
        [LAN] * 5 + [PUBLIC],                                     # the server sends at most 5
    ]
    for brokers in no_public:
        assert msc.from_reply({"brokers": brokers}) == OFF, brokers


def test_first_public_entry_wins():
    other = {**PUBLIC, "host": "mqtt.example.org", "username": "u", "password": "p"}
    assert msc.from_reply({"brokers": [LAN, PUBLIC, other]}) == ON
    assert msc.from_reply({"brokers": [LAN, {**PUBLIC, "password": None}, other]})["host"] == "mqtt.example.org"


def test_topic_prefix_is_kept_only_when_safe():
    for bad in (None, "", "/", "schoolair/#", "a/+/b", 7):
        assert "prefix" not in msc.from_reply({"brokers": [{**PUBLIC, "topic_prefix": bad}]}), bad
    assert msc.from_reply({"brokers": [{**PUBLIC, "topic_prefix": "/x/y/"}]})["prefix"] == "x/y"


def test_unusable_fields_are_ignored(tmp_path, capsys):
    path = str(tmp_path / "mqtt-server.json")
    msc.save_from_reply(REPLY_ON, path)
    for field in (None, [], {}, {"brokers": None}, {"brokers": {}}, {"public": True, "host": "x.org"}):
        assert msc.save_from_reply({"mqtt": field}, path) is False, field
    assert msc.load(path) == ON
    out = capsys.readouterr().out
    assert "not usable" in out and "U4Wv" not in out


def test_defaults_port_8883_and_tls():
    entry = {k: v for k, v in PUBLIC.items() if k not in ("port", "tls")}
    assert msc.from_reply({"brokers": [entry]}) == ON


# ── which broker ──────────────────────────────────────────────────────────────

def test_opted_in_school_uses_the_public_broker_with_its_login():
    cfg, source = mp.choose_broker(mp.load_config({}), {}, ON)
    assert source == "server"
    assert (cfg["host"], cfg["port"], cfg["tls"], cfg["username"], cfg["password"]) == \
        ("mqtt.schoolair.org", 8883, True, "X76VJRCCFP", "U4WvZ1jpeDXGcUNpb4U_-vrS")
    cfg, _ = mp.choose_broker(mp.load_config({}), {}, {**ON, "prefix": "test/units"})
    assert cfg["prefix"] == "test/units"
    cfg, _ = mp.choose_broker(mp.load_config({}), {}, {k: v for k, v in ON.items() if k != "prefix"})
    assert cfg["prefix"] == "schoolair/v1/units"


def test_a_test_unit_not_opted_in_uses_the_in_house_default():
    for server in (None, OFF):
        cfg, source = mp.choose_broker(mp.load_config({}), {}, server, "dev")
        assert source == "default" and cfg["host"] == mp.DEFAULT_HOST


def test_a_school_unit_not_opted_in_publishes_nowhere():
    """The office broker is a test-unit default, not a product one."""
    for server in (None, OFF):
        assert mp.choose_broker(mp.load_config({}), {}, server)[1] == "none"
        assert mp.choose_broker(mp.load_config({}), {}, server, "stable")[1] == "none"


def test_the_channel_comes_from_the_channel_file(tmp_path):
    f = tmp_path / "channel"
    assert mp.unit_channel(str(f)) == "stable"              # no file: a school unit
    f.write_text("dev\n")
    assert mp.unit_channel(str(f)) == "dev"
    f.write_text("stable")
    assert mp.unit_channel(str(f)) == "stable"


def test_a_broker_set_by_hand_wins():
    env = {"MQTT_HOST": "homeassistant.local", "MQTT_PORT": "1883"}
    cfg, source = mp.choose_broker(mp.load_config(env), env, ON)
    assert source == "env" and cfg["host"] == "homeassistant.local" and cfg["username"] == ""


def test_opt_out_clears_every_retained_topic_and_says_offline():
    msgs = mp.clear_messages({"b/co2", "b/online", "b/info", "b/flower_state"})
    assert msgs[-1] == ("b/online", "false")
    assert sorted(msgs[:-1]) == [("b/co2", ""), ("b/flower_state", ""), ("b/info", "")]


# ── the upload reply and the registration ────────────────────────────────────

async def test_upload_reply_saves_the_school_choice(tmp_path, monkeypatch):
    import jobs.ingest as ingest
    path = str(tmp_path / "mqtt-server.json")
    monkeypatch.setattr(msc, "PATH", path)
    monkeypatch.setattr(msc.save_from_reply, "__defaults__", (path,))
    await ingest._handle_response(REPLY_ON)
    assert msc.load(path) == ON
    await ingest._handle_response({})                            # no news
    assert msc.load(path) == ON
    await ingest._handle_response({"mqtt": {"brokers": []}})
    assert json.loads(Path(path).read_text()) == OFF


def test_unit_id_matches_the_server():
    """schoolair-server publicId() gives these for the same serials (checked 2026-12-01)."""
    assert [mp.public_id(s) for s in ("1234", "10000000abcdef01", " 10000000ABCDEF01 ", "00000000deadbeef")] == \
        ["0EP6EGGPYF", "G1VCWBZVMG", "G1VCWBZVMG", "MZR8MGWJEZ"]


async def test_registration_sends_the_card_choice(monkeypatch, tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "registration_wizard"))
    import wizard
    sent = []

    async def fake_heartbeat(body):
        sent.append(body)
        return True, "", "dev-tok"

    monkeypatch.setattr(wizard, "_post_heartbeat", fake_heartbeat)
    for name in ("write_status", "_write_auth_token", "_write_new_auth_token", "_bind_identity"):
        monkeypatch.setattr(wizard, name, lambda *a, **k: None)
    monkeypatch.setattr(wizard, "_get_mac_address", lambda: "AA")
    monkeypatch.setattr(wizard, "_get_cpu_serial", lambda: "1234")
    monkeypatch.setattr(wizard, "STAGING_FILE", str(tmp_path / "staging.json"))
    reg = {"token": "t", "nickname": "Room 12", "site": "", "environment": "indoor"}
    await wizard.register_and_save({**reg, "mqtt_public": True}, None, "SchoolNet", via="card")
    await wizard.register_and_save(reg, None, "SchoolNet", via="card")
    assert sent[0]["mqtt_public"] is True
    assert "mqtt_public" not in sent[1]                           # not said: the server's default
