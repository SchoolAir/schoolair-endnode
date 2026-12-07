#!/usr/bin/env python3
"""led_status.py — status LED driver (indoor units only, needs pigpiod).

Shows one of a small set of patterns on GPIO24, chosen by whatever the other
services last wrote to LED_STATE_FILE (plain text, one word). Producers —
wizard.py, netwatch.sh, jobs/ingest.py — write their state independently and
never talk to pigpio directly; this is the only process that touches the pin.

Each pattern is handed to pigpiod ONCE, as a "wave" (a precomputed list of
timed on/off pulses, repeated forever), and then played entirely by pigpiod's
DMA engine. This process does nothing while a pattern runs except poll the
state file at 5Hz and hand over a new wave when the state changes. So the
animation is exactly timed and stays perfectly smooth however busy the CPU is
(a Pi Zero W is pegged for its whole boot), and costs ~0 CPU — the previous
implementation woke up 50x/s to set the duty cycle, ~6s of CPU per boot and
visibly stuttering under load. See _pattern_segments()/_send_pattern().

States (unrecognized/missing file content falls back to "thinking"):
  ok        — all's good, uploading normally         → slow breathe
  thinking  — connecting / validating / registering   → sharp, fast pulse
  ap        — AP mode, awaiting setup                 → double blink (pair every 2.35s)
  error     — registration/upload error                → single blink every 1s
  no_sensor — sensor read is failing                   → solid on
  (device has no power)                                → off — never written by us

On top of that, this process independently polls sen6x/schoolair/
schoolair-netwatch every few seconds and forces "error" regardless of
LED_STATE_FILE if any of them are down or have restarted since the last
check. This matters specifically when the process that would normally
write "error" itself is what's broken — e.g. a crashed main.py never
reaches the code that writes to LED_STATE_FILE at all, so a stale "ok"
from before the crash would otherwise just sit there being rendered
forever. See _check_watched_services().

While a Bluetooth window the server asked for is open (BLE_WINDOW_FILE, see
schoolair-bluetooth), the LED double-blinks like "ap": the unit can be
registered from a phone. Only a crashed service (below) shows instead.

While the setup hotspot is up (_ap_active), "ap" beats "error" from any
source, the health check included: a person standing in front of the device
must see that it's waiting for them. The error they'd otherwise have seen is
written to DEVICE_ERROR_FILE, which the device dashboard (main.py) shows instead.

LED_STATE_FILE's "error" is downgraded to "ap" while the device isn't
registered yet (see _is_registered/_resolve_state) — a networking/auth
failure is *expected* during AP-mode setup (jobs/ingest.py still runs and
tries to upload with no token), so it shouldn't look like a real problem.
The independent health check above still overrides everything, including
this downgrade — a genuinely crashed service is a real problem either way.
"""

import bisect
import math
import os
import signal
import subprocess
import threading
import time

GPIO_LED = 24
LED_STATE_FILE = "/run/schoolair-led-state"
# Raised by the wilting-flower service (SchoolAir/Flower-End-node) for the
# duration of every motor move. pigpiod has ONE wave transmitter for the whole
# Pi, and starting a wave replaces whatever is playing, so while this file
# exists the LED must not send waves: the stepper's step pattern is a wave, and
# cutting it mid-move loses the flower's position (it has no sensor). The LED
# holds a steady glow on plain PWM instead, which pigpiod times independently.
FLOWER_MOVING_FLAG = "/run/schoolair-flower/moving"
# End (Unix time) of the Bluetooth window schoolair-bluetooth opened; the
# Bluetooth service removes it when it stops advertising.
BLE_WINDOW_FILE = "/run/schoolair-ble-window"
# The flower service writes "thinking" here while it holds still for want of a
# valid reading (sensor fault, reading too old), so the LED says "no data"
# instead of breathing "all's well". It has its own file because LED_STATE_FILE
# can't carry it: jobs/ingest.py writes "ok" there after every upload, and its
# ping loop turns "thinking" into "ok" within 15 s, so a request written there
# vanished. The flower rewrites the file on every poll (60 s) while holding and
# removes it once it has a reading; a request older than
# FLOWER_REQUEST_MAX_AGE_S is ignored, so a stopped or crashed flower service
# can't hold the LED at "thinking". It can only turn "ok" into "thinking",
# never hide an error, AP mode or a sensor fault (see _resolve_state).
FLOWER_LED_REQUEST_FILE = "/run/schoolair-flower/led-request"
FLOWER_REQUEST_MAX_AGE_S = 300
# One line of plain text describing the current error, present only while there
# is one. Written here (the one place that knows what the LED would say) and
# shown on the device dashboard (main.py), since AP mode hides "error" on the LED.
DEVICE_ERROR_FILE = "/run/schoolair-device-error"
# The setup hotspot's own address (registration_wizard/config.py AP_IP): wlan0
# holds it only while the AP is up. A client of a school network never gets it,
# as that's the gateway's address in any 192.168.4.0/24 network.
AP_IP = "192.168.4.1"
PWM_FREQ_HZ = 100      # well above flicker-fusion
WAVE_PERIOD_US = 1_000_000 // PWM_FREQ_HZ   # one PWM period; the brightness can change once per period
# Pulse-width resolution = pigpiod's sample rate, which main() reads from the running
# daemon (1us with the `-s 1` in deploy/pigpiod-early.conf; pigpiod's own default is 5us).
# This matters at the dim end: with 5us steps a 10ms slot near L*=5 is 4.4us of on-time,
# so the next step up is +22% — visible stepping; dithering between adjacent steps traded
# that for slot-to-slot flip-flopping (32% deviation), i.e. jitter. At 1us the worst gap
# from the ideal fade is 0.27 L* (well under a visible step) and slots deviate 4%.
WAVE_STEP_US = 1
PEAK_FRAC = 0.1        # full-scale reference duty, before BRIGHTNESS
BRIGHTNESS = 0.8       # global scale on EVERY pattern (all values x0.8, mid-tones included,
                       # not just a lower cap) — live-tuned by eye: 100% read too bright
PEAK_US = round(WAVE_PERIOD_US * PEAK_FRAC * BRIGHTNESS)   # 800us on-time per 10ms period: the cap for every state (8% duty)

# Breathe ("ok") / pulse ("thinking") shape. Defined in PERCEIVED LIGHTNESS, not
# duty cycle: the PWM duty cycle sets the LED's average current, and its light
# output (relative luminance Y) is ~proportional to it — but the eye is roughly
# cube-root: a duty cycle of 18% of full reads as "half as bright" (CIE lightness
# L* = 50), not 50%. So the animation is a raised cosine in L* (spends exactly half
# the cycle above the perceived midpoint), converted to luminance by the CIE 1976
# formula (_lightness_to_luminance) and scaled to the cap. (An earlier integer-step
# table model spent 68% of the cycle above the midpoint: its per-step timing came
# from a log-based weight that ignored the envelope entirely.)
#  - BREATH_SHAPE_EXPONENT: p = cosine ** this. 1.0 = symmetric (50% above the
#    midpoint); >1 spends more of the cycle dim (1.3 -> ~44%, 1.6 -> ~40%).
#  - BREATH_DIM_DITHER_US: below this on-time (per 10ms slot) the fade is dithered.
#    Even at 1us resolution the last few microseconds are big relative jumps (1->2us
#    is +100%, 4->5 +25%), and the curve is nearly flat there, so plain rounding holds
#    each level for 50-300ms: a visibly stepped bottom, worst on the way down (in a
#    dark room the eye sees levels this faint). First-order error diffusion carries
#    the sub-microsecond remainder into the next slot, so the average is exact and the
#    fade is continuous down to dark: the eye-integrated (100ms) error at the bottom
#    falls from 18% rms / 100% worst to 4% / 48%. Above ~1us every slot still carries
#    a pulse (100Hz, width alternating between neighbouring values); only in the last
#    moments before full dark does it thin to sparse 1us pulses. Second-order
#    diffusion was tried and is worse (it fights the can't-be-negative clamp at 0).
#    Not used at 5us resolution, where the same dithering measured as jitter.
OK_CYCLE_S = 5.0
THINKING_CYCLE_S = 1.5
BREATH_SHAPE_EXPONENT = 1.6      # 40% of the cycle above the perceptual midpoint (chosen by eye from 1.0/1.3/1.6)
BREATH_DIM_DITHER_US = 64.0
#    (Raised from 16us at the user's request. It applies identically to the rising and
#    falling halves — the error diffusion runs in time order — and measured no change in
#    the eye-integrated error above ~16us, where plain rounding is already within 1-2%;
#    64us keeps every step in the dithered region below 1.6%. It costs nothing: the wave
#    is the same size.)
#  - BREATH_BLACK_POINT_US: on-times below this are dark and the fade emerges from there
#    (the curve is shifted and rescaled so the peak is unchanged; applies to both the
#    breathe and the thinking pulse). Why: the eye is
#    dark-adapted by the time the LED brightens again after ~1.5s near dark, and then
#    each individual 1us pulse of the sparse zone (mean < 1us per slot, where the
#    LED is emitting single sparks) is visible as a step; on the way down the eye is
#    still light-adapted and they are masked. The rise and fall pulse trains are mirror
#    images, so this is perceptual, and a higher dither threshold cannot fix it: the
#    only lever is spending less time in the sparse zone (390ms at 0; 100ms at 1us;
#    70ms at 2us), at the price of a longer fully-dark stretch (0 / 0.8s / 1.0s of 5s).
BREATH_BLACK_POINT_US = 2.0     # chosen by eye (candidate D of 0 / 1 / 2us): the brightening no longer reads as steps

_VALID_STATES = {"ok", "thinking", "ap", "error", "no_sensor"}

# Independent health check — don't depend on schoolair.service itself to
# report its own breakage. A real live-fire OTA rollback test found this
# exact gap: a crashed main.py never even reaches the code that would
# write "error" to LED_STATE_FILE, so a stale "ok" from before the crash
# just sits there being rendered forever. Runs in its own thread
# (_health_monitor_loop) — shelling out to systemctl is slow on this
# hardware (six spawns took 1.365s combined, which froze the old
# tick-driven animation), so it is a single spawn per check now. A single
# is-active snapshot isn't enough either — the same
# rollback test showed Type=simple marks a service "active" the instant
# its process is spawned, even if it crashes moments later — so this also
# tracks each service's restart count between checks and treats an
# increase as evidence of a crash within that window, even if the service
# happens to be up again by the time it's sampled.
WATCHED_SERVICES = ("sen6x.service", "schoolair.service", "schoolair-netwatch.service")
# How DEVICE_ERROR_FILE names them for whoever reads the device dashboard.
_SERVICE_NAMES = {
    "sen6x.service":              "The sensor service",
    "schoolair.service":          "The air-quality monitoring service",
    "schoolair-netwatch.service": "The network watchdog",
}
HEALTH_CHECK_INTERVAL_S = 30.0
STATE_POLL_S = 1.0        # how often main() checks LED_STATE_FILE for a change (see main())
HEARTBEAT_S = 5.0         # how often main() checks pigpiod is still there
PIGPIOD_WAIT_S = 60.0     # how long main() waits for pigpiod to accept connections at startup
UNHEALTHY_HOLD_S = 30.0    # once flagged, hold the "error" override at least this long
BOOT_GRACE_MAX_S = 600.0   # never suppress health checks for longer than this after boot
BOOT_CHECK_TIMEOUT_S = 20.0  # systemctl can be very slow mid-boot on a Pi Zero W; this runs off the render loop


ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def _is_registered() -> bool:
    """Mirrors jobs/ingest.py's own upload gate (NEW_AUTH_TOKEN in .env).
    Lets the render loop tell an *expected* networking/auth failure during
    the AP-mode setup window — nothing to upload to yet, so every attempt
    "fails" and jobs/ingest.py writes "error" — apart from a real error on
    an already-registered device. See the precedence note in main()."""
    try:
        with open(ENV_FILE) as f:
            for line in f:
                # NEW_AUTH_TOKEN: the old server; DEVICE_ID: the data server (creds 2)
                if line.startswith("NEW_AUTH_TOKEN=") or line.startswith("DEVICE_ID="):
                    if line.split("=", 1)[1].strip():
                        return True
    except OSError:
        pass
    return False


def _read_state() -> str:
    try:
        with open(LED_STATE_FILE) as f:
            s = f.read().strip()
        if s in _VALID_STATES:
            return s
    except OSError:
        pass
    return "thinking"


def _ease(elapsed: float, period: float) -> float:
    """Smooth 0->1->0 breathing envelope over `period` seconds — a raised
    cosine, not a triangle wave. This matters specifically at the peak: a
    linear triangle wave has a sharp corner there (slope flips sign
    instantly), and gamma correction's own slope is steepest right at
    frac=1 — stacking those two produces the fastest-changing point of
    the whole cycle exactly at the peak, which reads as a visible "step"
    right around the top of the breath. A cosine has zero slope exactly
    at both the peak and trough, so there's no corner for gamma to make
    worse — this is what was actually producing the visible step reported
    near the peak of the breathe/pulse patterns."""
    return (1 - math.cos(2 * math.pi * elapsed / period)) / 2


def _read_service_states(services):
    """{unit: (is_active, restart_count)} for all `services` from ONE
    `systemctl show` spawn, or None if the check itself failed. Spawning
    systemctl is by far the most expensive thing this daemon does on a Pi Zero W
    (measured: six spawns per check cost ~8% of the CPU, several times the
    animation itself — which now costs ~0), so this is one spawn per check.
    "active" here matches `systemctl is-active` (also true while reloading)."""
    try:
        out = subprocess.run(
            ["systemctl", "show", *services, "-p", "Id", "-p", "ActiveState", "-p", "NRestarts"],
            capture_output=True, text=True, timeout=BOOT_CHECK_TIMEOUT_S,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    states = {}
    for block in out.strip().split("\n\n"):
        kv = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" not in kv:
            continue
        try:
            restarts = int(kv.get("NRestarts") or 0)
        except ValueError:
            restarts = 0
        states[kv["Id"]] = (kv.get("ActiveState") in ("active", "reloading"), restarts)
    return states


def _boot_in_progress() -> bool:
    """True while systemd is still bringing the system up ("initializing" or
    "starting" — missing the first one made every watched service look
    crashed for the first ~2 min and the LED blinked "error"). This process
    now starts at the very beginning of boot (sysinit.target, so the LED can
    show "thinking" before the slow parts of a boot are done), when the
    watched services simply haven't been started yet — that's "not started
    yet", not "crashed", so the health check must stay quiet until boot
    finishes.

    An inconclusive answer counts as "still booting": on a Pi Zero W under
    boot load, `systemctl` itself can take longer than any short timeout,
    and treating that as "boot is over" armed the health check ~80s early
    (found live: LED blinked "error" because netwatch hadn't started yet).
    Bounded by uptime so a stuck boot job or a broken systemctl can't mask
    real breakage forever."""
    try:
        with open("/proc/uptime") as f:
            if float(f.read().split()[0]) > BOOT_GRACE_MAX_S:
                return False
    except (OSError, ValueError):
        return False
    try:
        out = subprocess.run(
            ["systemctl", "is-system-running"],
            capture_output=True, text=True, timeout=BOOT_CHECK_TIMEOUT_S,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return out in ("initializing", "starting")


def _check_watched_services(last_restarts: dict, problems: "list | None" = None) -> bool:
    """Returns True if anything looks unhealthy right now. Mutates
    last_restarts in place with the freshly observed counts — the first
    call for any given service just seeds its baseline (no prior value to
    compare against yet), so it never flags unhealthy purely for having
    restarted at some point before this process started. If `problems` is
    given, a human-readable line per problem is appended to it."""
    states = _read_service_states(WATCHED_SERVICES)
    if states is None:
        return False  # don't flag unhealthy just because the check itself hiccuped
    unhealthy = False
    problems = [] if problems is None else problems
    for svc in WATCHED_SERVICES:
        is_active, now_restarts = states.get(svc, (False, 0))
        name = _SERVICE_NAMES.get(svc, svc)
        if not is_active:
            print(f"[led] health: {svc} is not active")
            problems.append(f"{name} is not running.")
            unhealthy = True
        elif svc in last_restarts and now_restarts > last_restarts[svc]:
            print(f"[led] health: {svc} restarted ({last_restarts[svc]} -> {now_restarts})")
            problems.append(f"{name} crashed and was restarted.")
            unhealthy = True
        last_restarts[svc] = now_restarts
    return unhealthy


def _health_monitor_loop(shared: dict) -> None:
    """Runs in its own daemon thread. (Originally this had to stay out of the
    render loop: the six systemctl spawns it once made took 1.365s combined on
    this hardware, a visible freeze of a tick-driven animation. The animation
    is now played by pigpiod and has no render loop left to freeze, but spawn
    cost is still the biggest thing this daemon does — hence a single
    `systemctl show` per HEALTH_CHECK_INTERVAL_S.) The main loop only ever
    reads shared["unhealthy_until"], a single float — safe without a lock
    under CPython's GIL for a plain assignment/read."""
    last_restarts: dict = {}
    boot_gate_logged = False
    while True:
        if _boot_in_progress():
            time.sleep(HEALTH_CHECK_INTERVAL_S)
            continue
        if not boot_gate_logged:
            print("[led] boot finished — service health checks armed")
            boot_gate_logged = True
        problems: list = []
        if _check_watched_services(last_restarts, problems):
            shared["reason"] = " ".join(problems)
            shared["unhealthy_until"] = time.monotonic() + UNHEALTHY_HOLD_S
        time.sleep(HEALTH_CHECK_INTERVAL_S)


def _ap_active(fib_trie: str = "/proc/net/fib_trie") -> bool:
    """True while this device holds AP_IP, i.e. the setup hotspot is up.
    A plain read of a /proc file: no process spawn (NetworkManager would need
    nmcli, far too costly to poll on a Pi Zero W)."""
    try:
        with open(fib_trie) as f:
            lines = f.read().splitlines()
    except OSError:
        return False
    for i, line in enumerate(lines[:-1]):
        if line.strip() == f"|-- {AP_IP}" and "/32 host LOCAL" in lines[i + 1]:
            return True
    return False


def _error_reason(health: dict, now_mono: float) -> "str | None":
    """The health-check failure behind an "error" LED, in words, or None.
    Only that source: the other one, "error" in LED_STATE_FILE on a registered
    device, is written by the wizard, whose page already shows the specific
    message itself."""
    if now_mono < health["unhealthy_until"]:
        return health.get("reason") or "A SchoolAir service stopped or crashed."
    return None


def _publish_error(reason: "str | None") -> None:
    """Keep DEVICE_ERROR_FILE in line with `reason` (removed when None)."""
    try:
        if reason is None:
            os.remove(DEVICE_ERROR_FILE)
        else:
            with open(DEVICE_ERROR_FILE, "w") as f:
                f.write(reason + "\n")
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"[led] warning: could not update {DEVICE_ERROR_FILE}: {e}")


def _flower_request(mtime_ns: "int | None", now_wall: float) -> "str | None":
    """The wilting flower's LED request ("thinking"), or None if there is none,
    it's stale, or it says anything else. mtime_ns is the file's, from
    _flower_request_mtime(); passing it in keeps the 1 Hz poll to one stat()."""
    if mtime_ns is None or now_wall - mtime_ns / 1e9 > FLOWER_REQUEST_MAX_AGE_S:
        return None
    try:
        with open(FLOWER_LED_REQUEST_FILE) as f:
            return "thinking" if f.read().strip() == "thinking" else None
    except OSError:
        return None


def _ble_window_open(now_wall: float) -> bool:
    try:
        with open(BLE_WINDOW_FILE) as f:
            return float(f.read().strip()) > now_wall
    except (OSError, ValueError):
        return False


def _flower_request_mtime() -> "int | None":
    try:
        return os.stat(FLOWER_LED_REQUEST_FILE).st_mtime_ns
    except OSError:
        return None


def _resolve_state(health: dict, now_mono: float, raw_state: "str | None" = None,
                   ap_active: bool = False, flower_request: "str | None" = None,
                   ble_window: bool = False) -> str:
    """Precedence, highest to lowest:
      0. AP mode (ap_active): "error" from any source below shows as "ap" — the
         device is waiting for someone to set it up, and the error itself is
         shown on the device dashboard instead (see DEVICE_ERROR_FILE).
      1. Independent health-check failure (health["unhealthy_until"]) — a
         watched service actually crashed. Always wins: that's a real
         internal problem regardless of registration/AP-mode.
      2. Whatever LED_STATE_FILE says, EXCEPT: "error" while the device
         isn't registered yet gets downgraded to "ap". A networking/auth
         failure is *expected* during AP-mode setup (there's nothing to
         reach yet, so a stray sensor-read-and-upload attempt fails every
         time) — it shouldn't look identical to a real upload error on an
         already-registered device. A genuine "no_sensor" still passes
         straight through unchanged — a hardware problem is a hardware
         problem in either mode.
      3. The wilting flower's request (flower_request, see
         FLOWER_LED_REQUEST_FILE): "thinking" replaces "ok" only. Uploading
         fine while the sensor has no valid CO2 is not "all's well".
      Above 2 and 3, below 1: a Bluetooth window (ble_window) shows "ap", the
      double blink, whatever LED_STATE_FILE says."""
    state = raw_state if raw_state is not None else _read_state()
    if state == "ok" and flower_request == "thinking":
        state = "thinking"
    if ble_window:
        state = "ap"
    if state == "error" and not _is_registered():
        state = "ap"
    if now_mono < health["unhealthy_until"]:
        state = "error"
    if state == "error" and ap_active:
        state = "ap"
    return state


def _on_sigterm(signum, frame) -> None:
    """Converts SIGTERM into a normal SystemExit. Python's default SIGTERM
    disposition kills the process outright and never runs a `finally`
    block — so "systemctl stop" (or a restart, which is stop-then-start)
    would leave the LED frozen at whatever duty cycle it happened to be
    mid-breathe, silently looking "on" for a daemon that's actually dead.
    Routing it through SystemExit lets main()'s finally block turn the
    LED off before the process actually exits."""
    raise SystemExit(0)


def _connect_pigpiod(pigpio, timeout_s: float = PIGPIOD_WAIT_S, poll_s: float = 0.5):
    """Connects to pigpiod, retrying for up to timeout_s. pigpiod.service
    declares no ordering of its own, so at boot it can still be starting
    when this process is — giving up on the first refusal would cost a full
    RestartSec (plus a Python cold start) before the LED ever lit. Polling
    here means the LED starts within ~poll_s of pigpiod being ready. Also
    covers a first boot where pigpiod is still being installed. Returns the
    connected pigpio.pi, or None if it never came up."""
    deadline = time.monotonic() + timeout_s
    while True:
        pi = pigpio.pi()
        if pi.connected:
            return pi
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_s)


def _state_file_mtime():
    try:
        return os.stat(LED_STATE_FILE).st_mtime_ns
    except OSError:
        return None


def _lightness_to_luminance(p: float) -> float:
    """Perceived lightness fraction p (0..1 = CIE L* / 100) -> relative luminance
    Y (0..1), the CIE 1976 inverse: Y = ((L*+16)/116)^3, with a linear toe below
    L* = 8. p = 0.5 (perceptual midpoint) is Y = 0.184."""
    lightness = 100.0 * max(0.0, min(1.0, p))
    if lightness <= 8.0:
        return lightness / 903.3
    return ((lightness + 16.0) / 116.0) ** 3


def _luminance_to_lightness(y: float) -> float:
    """CIE 1976 lightness L* (0..100) of relative luminance y (0..1)."""
    return 903.3 * y if y <= 0.008856 else 116.0 * y ** (1.0 / 3.0) - 16.0


def _breath_on_us(t_us: float, cycle_s: float, shape: float = None, black_point_us: float = None) -> float:
    """On-time (us, fractional) per PWM period at t_us into a breath: raised
    cosine in perceived lightness -> luminance -> scaled to the cap, then
    (optionally) shifted so everything below the black point is dark."""
    shape = BREATH_SHAPE_EXPONENT if shape is None else shape
    black = BREATH_BLACK_POINT_US if black_point_us is None else black_point_us
    p = _ease(t_us / 1e6, cycle_s) ** shape
    on_us = PEAK_US * _lightness_to_luminance(p)
    if black > 0:
        on_us = max(0.0, on_us - black) * PEAK_US / (PEAK_US - black)
    return on_us


def _pattern_segments_us(on_us_at, cycle_s: float, dither_below_us: float = 0.0):
    """Turns an on-time function into the pulse list for ONE repeat of a
    pattern: [(level, delay_us), ...], level 1 = pin high. `on_us_at(t_us)`
    returns the wanted on-time (microseconds) per PWM period at t_us into the
    cycle, and is sampled once per PWM period (10ms) — each period is `on` then
    `off` for the rest, i.e. real 100Hz PWM — quantised to WAVE_STEP_US.
    Where the wanted on-time is below `dither_below_us` the rounding error is
    carried into the next period (first-order error diffusion), so slowly
    changing dim levels are right on average instead of sticking on one step.
    Adjacent same-level segments are merged (a long dark stretch is a single
    pulse, not hundreds), keeping waves small."""
    n_periods = max(1, round(cycle_s * 1_000_000 / WAVE_PERIOD_US))
    segments: list = []
    carry = 0.0   # quantisation error carried between periods (dithered region only)

    def add(level: int, us: int) -> None:
        if us <= 0:
            return
        if segments and segments[-1][0] == level:
            segments[-1] = (level, segments[-1][1] + us)
        else:
            segments.append((level, us))

    for i in range(n_periods):
        want = on_us_at(i * WAVE_PERIOD_US)
        dithering = want < dither_below_us
        if dithering:
            want -= carry
        on_us = max(0, min(WAVE_PERIOD_US, WAVE_STEP_US * round(want / WAVE_STEP_US)))
        carry = (on_us - want) if dithering else 0.0
        add(1, on_us)
        add(0, WAVE_PERIOD_US - on_us)
    return segments


def _breath_segments(cycle_s: float, shape: float = None, dither_below_us: float = None,
                     black_point_us: float = None):
    shape = BREATH_SHAPE_EXPONENT if shape is None else shape
    if dither_below_us is None:
        # only worthwhile once pulses are fine enough (see BREATH_DIM_DITHER_US)
        dither_below_us = BREATH_DIM_DITHER_US if WAVE_STEP_US == 1 else 0.0
    return _pattern_segments_us(
        lambda t_us: _breath_on_us(t_us, cycle_s, shape, black_point_us), cycle_s, dither_below_us)


def _state_segments(state: str):
    """The repeating pulse pattern for a state. Blink timings are those of the
    original renderer; brightness is capped at PEAK_US (BRIGHTNESS x 10% duty)."""
    if state == "ok":
        return _breath_segments(OK_CYCLE_S)          # slow breathe
    if state == "thinking":
        return _breath_segments(THINKING_CYCLE_S)    # sharp, fast pulse
    if state == "ap":
        # double blink: on 0-100ms, off 100-250ms, on 250-350ms,
        # then off until the next pair starts 2s later (2.35s cycle)
        return _pattern_segments_us(
            lambda t_us: PEAK_US if (t_us < 100_000 or 250_000 <= t_us < 350_000) else 0, 2.35)
    if state == "error":
        # single blink every 1s: on 100ms, off 900ms
        return _pattern_segments_us(lambda t_us: PEAK_US if t_us < 100_000 else 0, 1.0)
    if state == "no_sensor":
        # solid on (at the global cap): a single PWM period, repeated
        return _pattern_segments_us(lambda t_us: PEAK_US, WAVE_PERIOD_US / 1e6)
    raise ValueError(f"unknown LED state: {state!r}")


def _detect_step_us(pi) -> int:
    """pulse-width resolution of the running pigpiod, in microseconds: the PWM
    range it reports at PWM_FREQ_HZ is the number of sample ticks per period."""
    pi.set_PWM_frequency(GPIO_LED, PWM_FREQ_HZ)
    real_range = pi.get_PWM_real_range(GPIO_LED)
    return max(1, round(WAVE_PERIOD_US / real_range))


# Returned by _send_pattern when the flower raised its moving flag while the
# wave was being built: nothing was sent, the flower's step pattern is playing.
FLOWER_HAS_WAVES = object()


def _send_pattern(pi, pigpio, segments, prev_wave_id):
    """Hands a pattern to pigpiod and starts it repeating, replacing whatever
    was playing, with no gap. Returns the new wave id, or None if pigpiod
    refused it (caller falls back to a steady glow — never a dark LED), or
    FLOWER_HAS_WAVES if the flower took the transmitter meanwhile.

    Building a breathing pattern is thousands of pulses over pigpiod's socket,
    a second or more on a Pi Zero W. The main loop checked the flower's flag
    before calling here; the flag is checked again right before the send, so a
    flag raised during the build is honoured. Found live on 2026-09-30 19:15:
    the flag came up 2 s before this loop noticed it, the send landed on top
    of the flower's homing chain, and the flower aborted and re-homed blind.

    Order matters (both found live on a Pi Zero W):
      - pigpiod ignores a wave on a pin that still has a PWM duty cycle set —
        e.g. the dim "on" that schoolair-led.service's ExecStartPre leaves
        behind — so PWM is zeroed immediately before the wave starts.
      - the new wave is created and started BEFORE the old one is deleted;
        starting a wave replaces the running one in place."""
    if _flower_moving():
        return FLOWER_HAS_WAVES
    mask = 1 << GPIO_LED
    pulses = [pigpio.pulse(mask if level else 0, 0 if level else mask, us) for level, us in segments]
    if pi.wave_add_generic(pulses) < 0:
        return None
    wave_id = pi.wave_create()
    if wave_id < 0:
        return None
    if _flower_moving():                 # raised during the build: the flower's wave is playing now
        pi.wave_delete(wave_id)
        return FLOWER_HAS_WAVES
    pi.set_PWM_dutycycle(GPIO_LED, 0)
    if pi.wave_send_repeat(wave_id) < 0:
        pi.wave_delete(wave_id)
        return None
    if prev_wave_id is not None:
        pi.wave_delete(prev_wave_id)
    return wave_id


def _steady_glow(pi) -> None:
    """Last-resort display if a wave can't be created: plain PWM at the cap.
    wave_tx_stop would cut a flower move, so it is skipped while one is on."""
    if not _flower_moving():
        pi.wave_tx_stop()
    _hold_pwm(pi)


def _hold_pwm(pi) -> None:
    """Steady glow at the cap on pigpiod's PWM, which runs independently of the
    wave transmitter. Deliberately never calls wave_tx_stop or wave_clear: this
    is what the LED shows while the flower owns the waves (see FLOWER_MOVING_FLAG),
    and either call would cut the flower's move."""
    pi.set_PWM_frequency(GPIO_LED, PWM_FREQ_HZ)
    real_range = pi.get_PWM_real_range(GPIO_LED)
    pi.set_PWM_range(GPIO_LED, real_range)
    pi.set_PWM_dutycycle(GPIO_LED, round(real_range * PEAK_US / WAVE_PERIOD_US))


def _flower_moving() -> bool:
    return os.path.exists(FLOWER_MOVING_FLAG)


def _shutdown_led(pi) -> None:
    """Best effort — pigpiod may already be gone. A wave keeps playing after
    its client dies (verified: kill -9 of the client leaves it running), so
    this must run on the way out or the LED stays frozen on its last pattern."""
    try:
        if not _flower_moving():          # the playing wave is the flower's, not ours
            pi.wave_tx_stop()
            pi.wave_clear()
        pi.set_PWM_dutycycle(GPIO_LED, 0)
        pi.write(GPIO_LED, 0)
        pi.stop()
    except Exception:
        pass


def main() -> None:
    import pigpio  # deferred: Pi-only, keeps this module importable/testable elsewhere

    # Outdoor units never get pigpiod installed (see schoolair-pigpio-setup.service)
    # — bail out quietly rather than spinning on failed pigpiod connections.
    try:
        with open("/etc/schoolair-unit-type") as f:
            if f.read().strip() != "indoor":
                print("[led] not an indoor unit — nothing to drive, exiting")
                return
    except OSError:
        print("[led] /etc/schoolair-unit-type missing — exiting")
        return

    # Create the state file world-writable so jobs/ingest.py (runs as
    # `admin`) and wizard.py/netwatch.sh (run as `root`) can all write to
    # it regardless of which one gets there first — /run itself is root
    # 755, so a non-root writer can only succeed if the file already
    # exists with permissive mode.
    #
    # Always reset to "thinking" here, even if the file already exists —
    # this process starting is the definitive "nothing rendered yet"
    # moment. Without this, another writer (e.g. jobs/ingest.py's no-token
    # branch) can win a startup race and leave a stale/wrong value as the
    # very first thing ever displayed.
    try:
        with open(LED_STATE_FILE, "w") as f:
            f.write("thinking")
        os.chmod(LED_STATE_FILE, 0o666)
    except OSError as e:
        print(f"[led] warning: could not prepare {LED_STATE_FILE}: {e}")

    pi = _connect_pigpiod(pigpio)
    if pi is None:
        raise SystemExit("[led] could not connect to pigpiod")
    global WAVE_STEP_US
    WAVE_STEP_US = _detect_step_us(pi)
    print(f"[led] pigpiod ready — GPIO{GPIO_LED}, {PWM_FREQ_HZ}Hz, {WAVE_STEP_US}us pulse resolution"
          + ("" if WAVE_STEP_US == 1 else " (pigpiod is not running with -s 1: the dim end will look stepped)"))
    pi.set_mode(GPIO_LED, pigpio.OUTPUT)
    print(f"[led] breathe: perceptual (CIE L*) cosine, {OK_CYCLE_S}s; pulse {THINKING_CYCLE_S}s; "
          f"brightness x{BRIGHTNESS} (cap {PEAK_US}us of {WAVE_PERIOD_US}us), shape {BREATH_SHAPE_EXPONENT}")

    health = {"unhealthy_until": 0.0, "reason": ""}
    _publish_error(None)  # nothing known yet; never show a previous run's error
    threading.Thread(target=_health_monitor_loop, args=(health,), daemon=True).start()

    signal.signal(signal.SIGTERM, _on_sigterm)

    last_state = None
    wave_id = None
    yielding = False   # True while the flower service owns the wave transmitter
    # Nothing here needs to be fast: the animation is played by pigpiod, so a
    # state change showing up within a second is plenty. Even so, the cheapest
    # way to check is os.stat() on the (tmpfs, i.e. RAM) state file — 56us versus
    # 621us to open/read/close it, measured on a Pi Zero W — and only re-read it
    # when its mtime changed. (An environment variable can't do this job: a
    # process's environment can't be changed from outside.)
    raw_state = _read_state()
    state_mtime = _state_file_mtime()
    flower_mtime = _flower_request_mtime()   # same stat-then-read-on-change idea
    flower_request = _flower_request(flower_mtime, time.time())
    last_heartbeat = time.monotonic()
    ap_active = _ap_active()
    last_reason = None

    try:
        while True:
            now_mono = time.monotonic()
            mtime = _state_file_mtime()
            if mtime != state_mtime:
                raw_state = _read_state()
                state_mtime = mtime
            fmtime = _flower_request_mtime()
            if fmtime != flower_mtime:
                flower_request = _flower_request(fmtime, time.time())
                flower_mtime = fmtime
            elif flower_request and time.time() - flower_mtime / 1e9 > FLOWER_REQUEST_MAX_AGE_S:
                flower_request = None            # not refreshed: the flower has stopped asking
            ble_window = _ble_window_open(time.time())
            state = _resolve_state(health, now_mono, raw_state, ap_active, flower_request, ble_window)
            reason = _error_reason(health, now_mono)
            if reason != last_reason:
                _publish_error(reason)
                last_reason = reason
            moving = _flower_moving()
            if moving and not yielding:
                # The flower is about to send its step pattern (it raises the flag,
                # then waits ~1.5s for us). Its wave_clear will delete our wave, so
                # forget the id; show a steady glow on PWM until it is done.
                _hold_pwm(pi)
                wave_id = None
                yielding = True
                print("[led] flower moving — steady glow, waves are the flower's until it finishes")
            elif yielding and not moving:
                yielding = False
                last_state = None      # force a resend of the current pattern below
                print("[led] flower done — resuming patterns")
            if state != last_state and not yielding:
                segments = _state_segments(state)
                new_wave = _send_pattern(pi, pigpio, segments, wave_id)
                if new_wave is FLOWER_HAS_WAVES:
                    # The flower took the transmitter while the wave was being
                    # built. last_state stays as it was, so the pattern is sent
                    # once the flag is gone (the "flower done" branch above
                    # forces a resend); the next poll sees the flag and yields.
                    print(f"[led] flower started moving while the {state!r} wave was being built — not sent")
                else:
                    if new_wave is None:
                        print(f"[led] WARNING: pigpiod refused the {state!r} wave — showing a steady glow")
                        _steady_glow(pi)
                        wave_id = None
                    else:
                        wave_id = new_wave
                    print(f"[led] state {last_state} -> {state} "
                          f"(state file: {_read_state()}, flower request: {flower_request}, health override: "
                          f"{now_mono < health['unhealthy_until']}, AP: {ap_active}, Bluetooth window: {ble_window}; "
                          f"{len(segments)} pulses, {sum(us for _, us in segments) / 1e6:.2f}s cycle)")
                    last_state = state
            # Heartbeat: raises if pigpiod has gone away (crashed/restarted —
            # either way the wave died with it), so systemd restarts us and a
            # fresh wave is sent, instead of leaving the LED dark.
            if now_mono - last_heartbeat >= HEARTBEAT_S:
                pi.get_current_tick()
                last_heartbeat = now_mono
                # Checked at heartbeat pace, not every poll: netwatch already
                # writes "ap" to the state file the moment it brings the AP up,
                # so this only decides how soon a later "error" is hidden.
                ap_active = _ap_active()
            time.sleep(STATE_POLL_S)
    finally:
        _publish_error(None)
        _shutdown_led(pi)


if __name__ == "__main__":
    main()
