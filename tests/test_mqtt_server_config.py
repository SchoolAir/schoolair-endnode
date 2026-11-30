"""tests/test_mqtt_server_config.py

The public broker settings the server gives a unit (mqtt_server_config.py)
and how the publisher picks its broker from them (mqtt_publish.choose_broker).
A school's real-time data choice: a reply without "mqtt" changes nothing, only
an explicit public:false turns it off, and a broker set by hand still wins.
"""

import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mqtt_publish as mp  # noqa: E402
import mqtt_server_config as msc  # noqa: E402

ON = {"public": True, "host": "mqtt.schoolair.org", "port": 8883, "tls": True,
      "username": "X76VJRCCFP", "password": "U4WvZ1jpeDXGcUNpb4U_-vrS"}


def test_never_heard_means_off(tmp_path):
    assert msc.load(str(tmp_path / "mqtt-server.json")) is None


def test_saves_the_block_owner_only_and_only_when_it_changed(tmp_path, capsys):
    path = str(tmp_path / "config" / "mqtt-server.json")
    assert msc.save_from_reply({"mqtt": ON}, path) is True
    assert msc.load(path) == ON
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600          # holds the unit's password
    assert "public broker ON: mqtt.schoolair.org" in capsys.readouterr().out
    assert "U4Wv" not in capsys.readouterr().out
    assert msc.save_from_reply({"mqtt": dict(ON)}, path) is False   # same again: no SD write


def test_a_reply_without_mqtt_is_no_news(tmp_path):
    path = str(tmp_path / "mqtt-server.json")
    msc.save_from_reply({"mqtt": ON}, path)
    for reply in ({}, {"criteria": []}, None, "x"):
        assert msc.save_from_reply(reply, path) is False
    assert msc.load(path) == ON


def test_only_an_explicit_false_turns_it_off(tmp_path):
    path = str(tmp_path / "mqtt-server.json")
    msc.save_from_reply({"mqtt": ON}, path)
    assert msc.save_from_reply({"mqtt": {"public": False}}, path) is True
    assert msc.load(path) == {"public": False}


def test_unusable_blocks_are_ignored(tmp_path, capsys):
    path = str(tmp_path / "mqtt-server.json")
    msc.save_from_reply({"mqtt": ON}, path)
    bad = [None, [], {}, {"public": "yes"}, {**ON, "password": ""}, {**ON, "host": None},
           {**ON, "port": 0}, {**ON, "port": "8883"}, {**ON, "port": True}, {k: v for k, v in ON.items() if k != "username"}]
    for block in bad:
        assert msc.save_from_reply({"mqtt": block}, path) is False, block
    assert msc.load(path) == ON
    assert "not usable" in capsys.readouterr().out


def test_defaults_port_8883_and_tls(tmp_path):
    block = {k: v for k, v in ON.items() if k not in ("port", "tls")}
    assert msc.normalise(block) == ON


# ── which broker ──────────────────────────────────────────────────────────────

def test_opted_in_school_uses_the_public_broker_with_its_login():
    cfg, source = mp.choose_broker(mp.load_config({}), {}, ON)
    assert source == "server"
    assert (cfg["host"], cfg["port"], cfg["tls"], cfg["username"], cfg["password"]) == \
        ("mqtt.schoolair.org", 8883, True, "X76VJRCCFP", "U4WvZ1jpeDXGcUNpb4U_-vrS")


def test_not_opted_in_or_never_heard_keeps_the_in_house_default():
    for server in (None, {"public": False}):
        cfg, source = mp.choose_broker(mp.load_config({}), {}, server)
        assert source == "default" and cfg["host"] == mp.DEFAULT_HOST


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
    with patch("jobs.ingest._drain_alerts", new_callable=AsyncMock):
        await ingest._handle_response({"mqtt": ON})
        assert msc.load(path) == ON
        await ingest._handle_response({})                        # no news
        assert msc.load(path) == ON
        await ingest._handle_response({"mqtt": {"public": False}})
    assert json.loads(Path(path).read_text()) == {"public": False}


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
