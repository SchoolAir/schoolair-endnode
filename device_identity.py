"""device_identity.py

Binds this uSD card to the Pi it runs on.

The Pi's CPU serial and MAC address are kept in .env (DEVICE_CPU_SERIAL /
DEVICE_MAC). Every time schoolair.service starts (boot or restart),
jobs/ingest.py calls enforce() before its first contact with the server:
  - nothing saved yet → save this Pi's; carry on.
  - saved and matching → carry on.
  - saved and different (e.g. the cards of two endnodes were swapped) →
    ingest keeps reading the sensor but stops talking to the server, and
    MISMATCH_FILE makes the wizard/netwatch.sh put the device in AP mode so
    it can be re-registered on the spot.
Once saved, only a successful registration (wizard, valid token) may replace
the saved identity with the current one — see the wizard's _bind_identity().

Stdlib-only: imported both by jobs/ingest.py (venv) and by the wizard (system python).
"""

import hashlib
import os
import re
from pathlib import Path

from atomic_file import write_atomic

ENV_PATH = Path(__file__).resolve().parent / ".env"

# Under schoolair.service's RuntimeDirectory (tmpfs, owned by admin, kept across
# service restarts) — so it can never survive a reboot stale: every boot starts
# clean and enforce() re-decides.
MISMATCH_FILE = "/run/schoolair/identity-mismatch"

SERIAL_KEY = "DEVICE_CPU_SERIAL"
MAC_KEY    = "DEVICE_MAC"
UNKNOWN    = "unknown"


def read_cpu_serial() -> str:
    """The Pi's CPU serial, read live from /proc/cpuinfo."""
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("Serial"):
                    return line.split(":", 1)[1].strip().lower()
    except OSError:
        pass
    return UNKNOWN


def read_mac() -> str:
    """The onboard Wi-Fi MAC, read live from sysfs.

    wlan0 first: it's the onboard radio on every endnode, whereas an eth0 can
    come and go with a USB Ethernet dongle — which would otherwise look like a
    different Pi.
    """
    for iface in ("wlan0", "eth0"):
        try:
            return Path(f"/sys/class/net/{iface}/address").read_text().strip().lower()
        except OSError:
            pass
    return UNKNOWN


# Crockford base32: no I, L, O or U, so a short ID read off a sticker can't be
# misread as another (0/O, 1/I/L).
_SHORT_ID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
SHORT_ID_LENGTH = 5


def short_id(cpu_serial: "str | None" = None) -> str:
    """5-character ID for this Pi, derived from its CPU serial: what the
    Bluetooth name (SchoolAir-<ID>) and the printed sticker show, so an
    installer can tell units apart. 25 bits from SHA-256 of the serial, so
    two units in one school practically never share one. Pass the serial to
    compute another unit's ID (e.g. when printing stickers)."""
    serial = (cpu_serial or read_cpu_serial()).strip().lower()
    value = int.from_bytes(hashlib.sha256(serial.encode()).digest()[:4], "big") >> 7
    return "".join(_SHORT_ID_ALPHABET[(value >> (5 * i)) & 31]
                   for i in reversed(range(SHORT_ID_LENGTH)))


UNIT_ID_LENGTH = 10


def unit_id(cpu_serial: "str | None" = None) -> str:
    """10-character unit ID: 50 bits of SHA-256 of the CPU serial. Its first 5
    characters are short_id() (the sticker), so the sticker finds the unit,
    while 10 characters keep IDs apart across thousands of units. The MQTT
    topics (mqtt_publish.public_id), the Bluetooth status ("unit") and the
    server's publicId() all use it. "" when the serial is unknown."""
    serial = (cpu_serial or read_cpu_serial()).strip().lower()
    if not serial or serial == UNKNOWN:
        return ""
    value = int.from_bytes(hashlib.sha256(serial.encode()).digest()[:7], "big") >> 6
    return "".join(_SHORT_ID_ALPHABET[(value >> (5 * i)) & 31]
                   for i in reversed(range(UNIT_ID_LENGTH)))


def _read_env(path: Path) -> dict:
    env = {}
    try:
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip()
    except OSError:
        pass
    return env


def _write_env_keys(path: Path, values: dict) -> None:
    """Set keys in .env in place (appending missing ones), atomically, so a
    power cut mid-write can't truncate the tokens."""
    try:
        content = path.read_text()
    except FileNotFoundError:
        content = ""
    for key, value in values.items():
        pattern = rf"^{re.escape(key)}=.*$"
        if re.search(pattern, content, re.MULTILINE):
            content = re.sub(pattern, f"{key}={value}", content, flags=re.MULTILINE)
        else:
            if content and not content.endswith("\n"):
                content += "\n"
            content += f"{key}={value}\n"
    write_atomic(path, content)


def save(env_path: Path = ENV_PATH) -> tuple[str, str]:
    """Record the current hardware as this card's identity (called by the
    wizard after a successful registration). Returns (serial, mac)."""
    serial, mac = read_cpu_serial(), read_mac()
    _write_env_keys(Path(env_path), {SERIAL_KEY: serial, MAC_KEY: mac})
    return serial, mac


def clear_mismatch() -> None:
    try:
        os.remove(MISMATCH_FILE)
    except FileNotFoundError:
        pass


def mismatch_detected() -> bool:
    return os.path.exists(MISMATCH_FILE)


def _flag_mismatch(detail: str) -> None:
    try:
        with open(MISMATCH_FILE, "w") as f:
            f.write(detail + "\n")
    except OSError as e:
        print(f"[identity] WARNING: could not write {MISMATCH_FILE}: {e}")


def enforce(env_path: Path = ENV_PATH) -> bool:
    """Compare the saved identity with the live hardware. Returns True if this
    card may talk to the server as this device, False on a mismatch (after
    flagging it in MISMATCH_FILE). Registration doesn't matter here: an
    unregistered card is bound to the first Pi it runs on just the same."""
    env = _read_env(Path(env_path))
    saved_serial = env.get(SERIAL_KEY, "").lower()
    saved_mac    = env.get(MAC_KEY, "").lower()
    serial, mac  = read_cpu_serial(), read_mac()

    if not saved_serial and not saved_mac:
        if serial == UNKNOWN or mac == UNKNOWN:
            print(f"[identity] WARNING: can't read hardware identity "
                  f"(serial={serial} mac={mac}) — not saving it yet")
        else:
            _write_env_keys(Path(env_path), {SERIAL_KEY: serial, MAC_KEY: mac})
            print(f"[identity] No saved identity — saved this Pi "
                  f"(serial={serial} mac={mac})")
        clear_mismatch()
        return True

    if saved_serial == serial and saved_mac == mac:
        clear_mismatch()
        return True

    detail = (f"saved serial={saved_serial or '-'} mac={saved_mac or '-'} / "
              f"this Pi serial={serial} mac={mac}")
    print(f"[identity] MISMATCH — this card belongs to a different Pi ({detail}). "
          f"Not contacting the server; re-register this device via the wizard (AP mode).")
    _flag_mismatch(detail)
    return False
