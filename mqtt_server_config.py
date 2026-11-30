"""mqtt_server_config.py — the public broker settings the server gives this unit.

A unit publishes to the public broker (mqtt.schoolair.org) only when its
school opted in to real-time data: a checkbox at registration
("mqtt_public" on the card, sent with the registration), switchable later
from the admin page. The server holds that choice and the unit's login (a
password the server derives from the unit id; the master key never leaves
the server). It sends them in its replies:

    {"mqtt": {"public": true, "host": "mqtt.schoolair.org", "port": 8883,
              "tls": true, "username": "<unit id>", "password": "..."}}

    {"mqtt": {"public": false}}          the school turned it off

Rules (agreed with registration-agent, docs/mqtt-broker.md §3):
  - A reply without "mqtt" is no news: the unit keeps what it last heard.
    Only an explicit "public": false turns it off.
  - Until a block has been heard, the unit does not publish publicly.
  - The block is saved in config/mqtt-server.json (owner-only, kept across
    updates) only when it changed; schoolair-mqtt watches the file.
  - A broker set by hand in .env (MQTT_HOST) still wins: see mqtt_publish.
"""

import json
import os

PATH = os.getenv("MQTT_SERVER_CONFIG", "config/mqtt-server.json")


def normalise(block):
    """The usable form of a reply's "mqtt" block, or None if it is not one."""
    if not isinstance(block, dict) or not isinstance(block.get("public"), bool):
        return None
    if not block["public"]:
        return {"public": False}
    host, user, pw = block.get("host"), block.get("username"), block.get("password")
    port = block.get("port", 8883)
    if not (isinstance(host, str) and host and isinstance(user, str) and user
            and isinstance(pw, str) and pw):
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        return None
    return {"public": True, "host": host, "port": port, "tls": block.get("tls", True) is not False,
            "username": user, "password": pw}


def load(path: str = PATH):
    """What the server last said, or None (never heard / unreadable)."""
    try:
        with open(path) as f:
            return normalise(json.load(f))
    except (OSError, ValueError):
        return None


def save_from_reply(response, path: str = PATH) -> bool:
    """Store the reply's "mqtt" block if it is new. True if the file changed."""
    if not isinstance(response, dict) or "mqtt" not in response:
        return False                                   # no news: keep what we have
    block = normalise(response["mqtt"])
    if block is None:
        print("[mqtt] the server's mqtt settings were not usable: ignored")
        return False
    if block == load(path):
        return False
    tmp = f"{path}.tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(block, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    print(f"[mqtt] public broker {'ON: ' + block['host'] if block['public'] else 'OFF'} (from the server)")
    return True
