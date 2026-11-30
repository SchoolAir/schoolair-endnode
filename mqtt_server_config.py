"""mqtt_server_config.py — the public broker settings the server gives this unit.

A unit publishes to the public broker (mqtt.schoolair.org) only when its
school opted in to real-time data: a checkbox at registration
("mqtt_public" on the card, sent with the registration), switchable later
from the admin page (portal/mqtt.html). The server holds that choice and
the unit's login, and sends this unit's broker list in its upload replies
(schoolair-server src/utils/mqttConfig.ts, at most 5 entries):

    {"mqtt": {"brokers": [{"id": "...", "name": "SchoolAir public",
              "host": "mqtt.schoolair.org", "port": 8883, "tls": true,
              "lan_only": false, "username": "...", "password": "...",
              "topic_prefix": "schoolair/v1/units"}]}}

    {"mqtt": {"brokers": []}}            the school turned it off

The unit uses the first public entry: lan_only false, a host that is not a
private address, and a login. A list without one counts as off. The unit
saves it in its own form:

    {"public": true, "host": ..., "port": ..., "tls": ..., "username": ...,
     "password": ..., "prefix": ...}     or     {"public": false}

Rules (agreed with registration-agent, docs/mqtt-broker.md §3):
  - A reply without "mqtt" is no news: the unit keeps what it last heard.
    Only an explicit list (empty, or with no public entry) turns it off.
  - Until a block has been heard, the unit does not publish publicly.
  - The block is saved in config/mqtt-server.json (owner-only, kept across
    updates) only when it changed; schoolair-mqtt watches the file.
  - A broker set by hand in .env (MQTT_HOST) still wins: see mqtt_publish.
"""

import ipaddress
import json
import os

PATH = os.getenv("MQTT_SERVER_CONFIG", "config/mqtt-server.json")


MAX_BROKERS = 5                                        # the server sends at most 5


def _private_host(host: str) -> bool:
    """A LAN name or address: never the public broker. Names are not looked
    up here (no DNS in the upload path); mqtt_publish checks again."""
    if host.lower().endswith((".local", ".lan", ".home", ".internal")) or "." not in host:
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _usable_prefix(prefix):
    """A topic prefix without MQTT wildcards, or None."""
    if isinstance(prefix, str) and prefix.strip("/") and not set(prefix) & {"#", "+", "\0"}:
        return prefix.strip("/")
    return None


def from_reply(field):
    """The unit's form of a reply's "mqtt" field, or None if it is not usable."""
    if not isinstance(field, dict) or not isinstance(field.get("brokers"), list):
        return None
    for entry in field["brokers"][:MAX_BROKERS]:
        if not isinstance(entry, dict) or entry.get("lan_only") is not False:
            continue
        host = entry.get("host")
        if not isinstance(host, str) or not host or _private_host(host):
            continue
        block = normalise({**entry, "public": True})
        if block is None:
            continue                                   # e.g. no login: skip it
        prefix = _usable_prefix(entry.get("topic_prefix"))
        if prefix:
            block["prefix"] = prefix
        return block
    return {"public": False}


def normalise(block):
    """The saved form checked again, or None if it is not one."""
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
    out = {"public": True, "host": host, "port": port, "tls": block.get("tls", True) is not False,
           "username": user, "password": pw}
    prefix = _usable_prefix(block.get("prefix"))
    if prefix:
        out["prefix"] = prefix
    return out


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
    block = from_reply(response["mqtt"])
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
