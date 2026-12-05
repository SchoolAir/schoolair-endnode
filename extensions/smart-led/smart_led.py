#!/usr/bin/env python3
"""smart_led.py — the flower's single smart (WS2812-type) status LED.

An extension (experimental), not part of the release or the card image:
install.sh in this folder puts it on one unit. Martin, 2026-12-05: "it
doesn't provide enough benefit to keep it" in the product; kept here for
later. The 2026-12-04 trial never got the LED on TEST to light (wiring and
supply voltage unresolved). It shows the same five states as the plain LED
(led_status.py), now with a colour each:

  ok        — all's good, uploading normally   → green, slow breathe
  thinking  — connecting / no reading yet      → blue, fast pulse
  ap        — waiting for set-up (hotspot or Bluetooth) → blue, double blink
  error     — registration/upload error, or a crashed service → red, blink every 1 s
  no_sensor — the sensor read is failing       → amber, steady

Which state shows is decided exactly as for the plain LED: this module
reuses led_status.py's state file, health check, hotspot, Bluetooth and
flower rules (_resolve_state). Only the drawing differs.

Wiring: LED data (DIN) to GPIO10 = SPI0 MOSI = header pin 19; 5 V on pin 2
or 4; GND on pin 6 or 9. A WS2812 wants a pulse train with exact timing,
and the SPI hardware sends one: every LED bit becomes a run of SPI bits,
mostly high for a 1 and briefly high for a 0 (see PARTS and _encode). So nothing here uses
pigpiod, and the stepper's pigpio waves are never touched. That is why
this LED can run beside the flower, which the plain LED could not
(schoolair-led.service).

Needs, in config.txt (install.sh adds them, uninstall.sh removes them):
  dtparam=spi=on   — the /dev/spidev0.0 device
  core_freq=250    — the SPI clock is divided from the core clock, which a
                     Pi Zero W otherwise moves between 250 and 400 MHz; at
                     400 every pulse would be 1.6 times too short.

Which LED: LED_PART (one of PARTS), which sets both the colour order and
the pulse timing. /etc/schoolair-smart-led, if present, holds a part name
that overrides it on one unit.
"""

import fcntl
import os
import signal
import sys
import threading
import time

# The state rules live in the firmware itself (led_status.py).
sys.path.insert(0, os.environ.get("SCHOOLAIR_DIR", "/home/admin/schoolair"))
import led_status as ls  # noqa: E402

SPI_DEVICE = "/dev/spidev0.0"
CONFIG_FILE = "/etc/schoolair-smart-led"
SPI_WAIT_S = 30.0           # /dev/spidev0.0 can appear a moment after we start
SPI_HZ = 6_400_000          # the kernel rounds down to 250 MHz / 40 = 6.25 MHz: 160 ns per SPI bit
# Each part: the order its colour bytes go out in, and the SPI bits (160 ns
# each) that draw an LED 0 and an LED 1.
PARTS = {
    # WS2812B (and 5 mm F5/F8 WS2811 clones): 8 SPI bits = 1.28 us per LED bit (spec 1.25 +/- 0.6)
    #   0: high 320 ns (spec 400 +/- 150), low 960 ns;  1: high 800 ns (spec 800 +/- 150), low 480 ns
    "WS2812B": {"order": "GRB", "zero": "11000000", "one": "11111000"},
    # SK6812 RGBW: WS2812 timing, a fourth (white) byte, left off
    "SK6812-RGBW": {"order": "GRBW", "zero": "11000000", "one": "11111000"},
    # Worldsemi WS2812D-F5 / -F8 (5 / 8 mm through-hole, Martin's from Diotronic):
    # 9 SPI bits = 1.44 us (spec 1.25 +/- 0.6), WS2812 v5 windows
    #   0: high 320 ns (spec 220-380), low 1120 ns (580-1000; long lows are tolerated)
    #   1: high 800 ns (spec 580-1000), low 640 ns (580-1000)
    # Colour order RGB is a guess (through-hole parts usually are); if "ok" shows red
    # instead of green, it is GRB.
    "WS2812D": {"order": "RGB", "zero": "110000000", "one": "111110000"},
    # PL9823 / APA106 (5 mm, 4 legs): slower bits, 11 SPI bits = 1.76 us (spec 1.71)
    #   0: high 320 ns (spec 350 +/- 150), low 1440 ns (1360 +/- 150)
    #   1: high 1440 ns (spec 1360 +/- 150), low 320 ns (350 +/- 150)
    "PL9823": {"order": "RGB", "zero": "11000000000", "one": "11111111100"},
    "APA106": {"order": "RGB", "zero": "11000000000", "one": "11111111100"},
}
# The part fitted: Martin's are Worldsemi WS2812D-F5 and -F8 (procurement,
# 4 Dec). Legs from the flat side: DIN, VDD, GND, DOUT (VDD/GND by meter).
LED_PART = "WS2812D"
# Linux spidev ioctl: _IOW('k', 4, __u32)
SPI_IOC_WR_MAX_SPEED_HZ = 0x40046B04

FRAME_S = 0.025             # 40 frames a second while a pattern moves
STATE_POLL_S = 0.25         # how often the state is worked out again

# Full colours (0..1 per channel), scaled by PEAK below. Martin may change them.
COLOURS = {
    "ok":        (0.0, 1.0, 0.0),     # green
    "thinking":  (0.0, 0.3, 1.0),     # blue
    "ap":        (0.0, 0.3, 1.0),     # blue
    "error":     (1.0, 0.0, 0.0),     # red
    "no_sensor": (1.0, 0.45, 0.0),    # amber
}
# Brightest any channel ever goes (of 255). A bare WS2812 at full power is
# painful to look at from a desk; tune by eye on the real flower.
PEAK = 48


def _level(state: str, t: float) -> float:
    """How bright (0..1 of PEAK) the LED is t seconds into a state's pattern.
    Breathe and pulse use the plain LED's perceptual curve (_breath_on_us);
    the blinks use its timings."""
    if state in ("ok", "thinking"):
        cycle = ls.OK_CYCLE_S if state == "ok" else ls.THINKING_CYCLE_S
        return ls._breath_on_us((t % cycle) * 1e6, cycle) / ls.PEAK_US
    if state == "ap":                       # on 0-100 ms and 250-350 ms of every 2.35 s
        t %= 2.35
        return 1.0 if (t < 0.1 or 0.25 <= t < 0.35) else 0.0
    if state == "error":                    # on 100 ms of every 1 s
        return 1.0 if t % 1.0 < 0.1 else 0.0
    return 1.0                              # no_sensor: steady


_CYCLE_S = {"ok": ls.OK_CYCLE_S, "thinking": ls.THINKING_CYCLE_S, "ap": 2.35, "error": 1.0, "no_sensor": FRAME_S}


def _frames(state: str, part: str = None):
    """One repeat of a state's pattern, as the SPI bytes of every FRAME_S
    step. Worked out once per state: a Pi Zero W has one slow core, and the
    loop then only looks up the next frame."""
    n = max(1, round(_CYCLE_S[state] / FRAME_S))
    return [_encode(_rgb(state, i * FRAME_S), part) for i in range(n)]


def _next_change_s(frames, i: int) -> float:
    """Seconds from frame i until the pattern shows something else (the
    whole cycle if it never does): the loop sleeps until then."""
    n = len(frames)
    for k in range(1, n):
        if frames[(i + k) % n] != frames[i]:
            return k * FRAME_S
    return n * FRAME_S


def _rgb(state: str, t: float):
    level = _level(state, t)
    return tuple(round(c * PEAK * level) for c in COLOURS[state])


def _led_part() -> str:
    """LED_PART, unless /etc/schoolair-smart-led names another known part."""
    try:
        with open(CONFIG_FILE) as f:
            name = f.read().strip().upper()
        for part in PARTS:
            if part.upper() == name:
                return part
    except OSError:
        pass
    return LED_PART


def _encode(rgb, part: str = None) -> bytes:
    """One LED's colour as the SPI bytes that draw it. The colour's bits,
    most significant first, each become the part's run of SPI bits; the runs
    are packed into bytes. A leading zero byte makes sure the line starts
    low; the zero padding at the end leaves it low, which the LED takes as
    "show it" once it has lasted 280 us (the next frame is 25 ms away)."""
    spec = PARTS[part or LED_PART]
    r, g, b = rgb
    channels = {"R": r, "G": g, "B": b, "W": 0}
    bits = "".join(spec["one"] if (channels[c] >> (7 - i)) & 1 else spec["zero"]
                   for c in spec["order"] for i in range(8))
    bits += "0" * (-len(bits) % 8)
    return b"\x00" + int(bits, 2).to_bytes(len(bits) // 8, "big") + b"\x00"


def _open_spi(path: str = SPI_DEVICE, wait_s: float = SPI_WAIT_S):
    deadline = time.monotonic() + wait_s
    while not os.path.exists(path):
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)
    fd = os.open(path, os.O_WRONLY)
    fcntl.ioctl(fd, SPI_IOC_WR_MAX_SPEED_HZ, SPI_HZ.to_bytes(4, "little"))
    return fd


def main() -> None:
    fd = _open_spi()
    if fd is None:
        print(f"[smart-led] {SPI_DEVICE} not there — SPI is off (dtparam=spi=on, then reboot); exiting")
        return
    part = _led_part()

    # Same reset as led_status.py: this service replaces it on flower units,
    # so it owns preparing the shared state file.
    try:
        with open(ls.LED_STATE_FILE, "w") as f:
            f.write("thinking")
        os.chmod(ls.LED_STATE_FILE, 0o666)
    except OSError as e:
        print(f"[smart-led] warning: could not prepare {ls.LED_STATE_FILE}: {e}")

    health = {"unhealthy_until": 0.0, "reason": ""}
    ls._publish_error(None)
    threading.Thread(target=ls._health_monitor_loop, args=(health,), daemon=True).start()
    signal.signal(signal.SIGTERM, ls._on_sigterm)
    print(f"[smart-led] {SPI_DEVICE} at {SPI_HZ} Hz, {part}, peak {PEAK}/255")

    frames: dict = {}
    state, last_state, started = None, None, time.monotonic()
    last_poll, last_frame, last_reason = 0.0, None, None
    ap_active, last_ap_check = ls._ap_active(), time.monotonic()
    try:
        while True:
            now = time.monotonic()
            if now - last_poll >= STATE_POLL_S:
                last_poll = now
                if now - last_ap_check >= ls.HEARTBEAT_S:
                    ap_active, last_ap_check = ls._ap_active(), now
                mtime = ls._flower_request_mtime()
                request = ls._flower_request(mtime, time.time())
                state = ls._resolve_state(health, now, ls._read_state(), ap_active,
                                          request, ls._ble_window_open(time.time()))
                reason = ls._error_reason(health, now)
                if reason != last_reason:
                    ls._publish_error(reason)
                    last_reason = reason
                if state != last_state:
                    print(f"[smart-led] state {last_state} -> {state}")
                    last_state, started = state, now
            if state not in frames:
                frames[state] = _frames(state, part)
            pattern = frames[state]
            elapsed = now - started
            i = int(elapsed / FRAME_S) % len(pattern)
            if pattern[i] != last_frame:     # a WS2812 holds its colour: only send changes
                os.write(fd, pattern[i])
                last_frame = pattern[i]
            wait = _next_change_s(pattern, i) - elapsed % FRAME_S
            time.sleep(max(0.001, min(wait, STATE_POLL_S - (time.monotonic() - last_poll))))
    finally:
        ls._publish_error(None)
        try:
            os.write(fd, _encode((0, 0, 0), part))
        except OSError:
            pass
        os.close(fd)


if __name__ == "__main__":
    main()
