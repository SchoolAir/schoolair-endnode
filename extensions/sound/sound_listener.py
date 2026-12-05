#!/usr/bin/env python3
"""sound_listener.py: loose sound commands for the SchoolAir Flower (experiment).

Listens to the USB microphone and prints EVENTS, never audio:
  clap x N   short sharp sounds (1-4 in a row within 1.2 s)
  knock x N  short sharp sounds with a dull, low tone (a knock on the dock)
  whistle    a steady single pitch held for 0.4 s or more (with its frequency)
  hiss       a long rough noise with no pitch (a "shhh", or blowing)
  loud       a long loud sound that is none of the above (talking, music)

Privacy: the sound is analysed 20 ms at a time in memory and thrown away.
Nothing is recorded, stored or sent; only the event lines above are kept
(in the journal, and the last one in /run/schoolair-sound/sound_event.json).

Plain Python, no numpy, so it runs on a stock image. 8 kHz mono is enough:
whistles sit at 1-3 kHz, and claps and knocks are judged by loudness and
zero crossings (a rough stand-in for pitch: crossings per second / 2 = Hz).
"""

import array
import json
import math
import os
import subprocess
import sys
import time
import threading
import urllib.request   # imported up front: the first import took ~7 s on a Pi Zero

DEVICE = os.environ.get("SOUND_DEVICE", "plughw:CARD=Device,DEV=0")   # the USB mic, by name (its card number changes: 1 before the 2026-12-01 reflash, 0 now)
RATE = 8000
FRAME = 160                      # 20 ms
EVENT_FILE = "/run/schoolair-sound/sound_event.json"   # RuntimeDirectory of schoolair-sound.service

# Thresholds in dB above the room's background level (tuned on the bench)
ONSET_DB = 18        # a clap/knock must jump this far above the background...
JUMP_DB = 10         # ...and this much above the previous 20 ms
SHORT_MS = 160       # a clap/knock is over within this
SUSTAIN_DB = 12      # a held sound (whistle/hiss/loud) stays this far above
SUSTAIN_MS = 400     # ...for at least this long
DECAY_DB = 15        # a sound has ended once it falls this far below its own peak
                     # (ignores a clap's echo in a quiet room: bench 2026-12-01)
GROUP_S = 1.0        # claps closer than this are counted together (1.2 felt slow; 0.8 split slow claps)
CMD_MIN_DB = 40      # every clap of a command must be this loud: real claps measured 42-60 dB,
                     # false ones (voices, knocks) 18-38 dB (bench + test, 2026-12-01)
KNOCK_HZ = 700       # below this "pitch" a short sound is a knock, above a clap


def frames():
    """Yield 20 ms frames of signed 16-bit samples from arecord."""
    cmd = ["arecord", "-q", "-D", DEVICE, "-f", "S16_LE", "-c", "1",
           "-r", str(RATE), "-t", "raw"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    need = FRAME * 2
    try:
        while True:
            buf = proc.stdout.read(need)
            if len(buf) < need:
                raise SystemExit("microphone stopped (arecord ended)")
            a = array.array("h")
            a.frombytes(buf)
            yield a
    finally:
        proc.kill()
        proc.wait()


# ── Clap actions (Martin, 2026-12-01) ─────────────────────────────────────────
# 2 claps: pause the flower and drive it all the way down (working_min_mm).
# 3 claps: resume normal service.
# The drive down is one continuous move and cannot be interrupted (Martin,
# 2026-12-01: 2 mm steps that could be stopped did not look good).
# One rule: the motor never gets commands from two programs at once. So the
# flower service is stopped BEFORE the drive, and only started again after the
# drive has ended. The drive runs in this process (no new program to start, so
# it sets off about 2 s sooner), and the mic hears nothing while it runs.

FLOWER = "/home/admin/flower"
MOVING_FLAG = "/run/schoolair-flower/moving"   # raised by the flower for every move
MUTE_AFTER_S = 1.0                             # ...and a little after it ends
ACTIONS_ON = os.environ.get("SOUND_ACTIONS", "1") == "1"
# Commands are bi-tone whistles since 2026-12-02 (Martin): claps and knocks
# were too easily faked by voices and noise, so they are logged only unless
# SOUND_CLAP_ACTIONS=1.
CLAP_ACTIONS_ON = os.environ.get("SOUND_CLAP_ACTIONS", "0") == "1"
BITONE_GAP_S = 1.0     # most silence allowed between the two notes
BITONE_STEP = 1.15     # the second note must be 15 % higher or lower (Martin's: 20-25 %)
last_whistle = None    # (end time, hz, ms) of the last whistle, waiting for its pair
# Three plain whistles in a row toggle a Shelly's lights (Martin, 2026-12-02).
# SOUND_LIGHTS="host:ch,ch" e.g. "<shelly ip>:0,1"; unset = off (set per unit).
LIGHTS = os.environ.get("SOUND_LIGHTS", "")
PIP_MIN_MS = 100      # a short whistle must last at least this (20-80 ms blips were noise)
# After toggling, say so on an NR Horn speaker (Martin, 2026-12-02):
# SOUND_SPEAK="http://<node-red>:1880/action|<speaker id>|<volume>"; unset = silent.
SPEAK = os.environ.get("SOUND_SPEAK", "")
# ...or play a library clip instead (Martin, 2026-12-02: Beethoven's 5th, 4 s):
# SOUND_CLIP="http://<node-red>:1880|<speaker name>|<nvr>|<volume>|<library file>"
CLIP = os.environ.get("SOUND_CLIP", "")
TRIPLE_GAP_S = 1.5     # most silence allowed between whistles in the run
whistle_run = []       # (end time, hz) of the current run of same-pitch whistles
TRIPLE_PITCH = 1.10    # every whistle in a triple within 10 % of the first (a bi-tone jumps 20-40 %)
QUIET_AFTER_S = 2.0    # after a command, ignore whistles this long (stragglers)
last_command = 0.0
own_move = threading.Event()     # set while this program drives the motor
worker = None                    # the action thread, one at a time


def run(cmd, timeout=180):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip().splitlines()[-1:] or [""]


def flower_active():
    return subprocess.run(["systemctl", "is-active", "--quiet", "schoolair-flower"]).returncode == 0


def action_down():
    code, out = run(["sudo", "systemctl", "stop", "schoolair-flower"], timeout=60)
    if code != 0 or flower_active():
        emit("action_failed", action="down", step="stop service", detail=out[0])
        return
    with open(os.path.join(FLOWER, "calibration.json")) as f:
        cal = json.load(f)
    # A service stopped mid-move may not know where it is: then leave it paused;
    # a triple clap resumes, and the service re-homes itself.
    if cal.get("position_state") != "known":
        emit("action_failed", action="down", step="position not known",
             detail="flower paused; whistle low-then-high to resume (it will re-home)")
        return
    if FLOWER not in sys.path:
        sys.path.insert(0, FLOWER)
    import flower_service as fs
    own_move.set()
    fl = fs.Flower()
    low = float(fl.cal["working_min_mm"])
    try:
        fl.goto(low)                     # one continuous move
    finally:
        fl.st.release()
        fl.st.pi.stop()
        own_move.clear()
    emit("action", action="down", to_mm=fl.pos, ok=True)


def action_resume():
    if flower_active():
        emit("action", action="resume", ok=True, detail="already running")
        return
    code, out = run(["sudo", "systemctl", "start", "schoolair-flower"], timeout=60)
    emit("action", action="resume", ok=code == 0, detail=out[0])


def action_lights():
    """Toggle the Shelly channels in SOUND_LIGHTS together, following the first one."""

    def get(url):                        # a quick first try, then one patient retry:
        for wait in (1.5, 4):            # Wi-Fi sometimes drops a request (6.8 s, 2026-12-02)
            try:
                t0 = time.time()
                with urllib.request.urlopen(url, timeout=wait) as r:
                    return r.read()
            except OSError as e:
                if wait == 4:
                    raise
                emit("lights_retry", after_s=round(time.time() - t0, 1), detail=str(e)[:80])

    t0 = time.time()
    host, chans = LIGHTS.split(":")
    chans = [int(c) for c in chans.split(",")]
    base = "http://%s/rpc/Switch." % host
    on = json.loads(get(base + "GetStatus?id=%d" % chans[0]))["output"]
    for c in chans:
        get(base + "Set?id=%d&on=%s" % (c, "false" if on else "true"))
    emit("action", action="lights", ok=True, detail="%s %s -> %s" % (host, chans, "off" if on else "on"),
         took_s=round(time.time() - t0, 2))
    if CLIP:
        threading.Thread(target=play_clip, daemon=True).start()   # lights never wait
    elif SPEAK:
        threading.Thread(target=say, args=("Turning %s the lights" % ("off" if on else "on"),),
                         daemon=True).start()     # the lights never wait for the voice


def play_clip():
    """Ask NR Horn to play one library clip once on one speaker. Never raises."""
    try:
        base, device, nvr, volume, clip = CLIP.split("|")
        body = json.dumps({"device": device, "nvr": nvr, "kind": "playlist", "files": [clip],
                           "once": True, "label": "SchoolAir Flower", "volume": int(volume)}).encode()
        req = urllib.request.Request(base + "/stream/start", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            emit("chime", clip=clip, ok=r.status == 200)
    except Exception as e:
        emit("chime", clip=CLIP.split("|")[-1], ok=False, detail=str(e)[:200])


def say(text):
    """Ask NR Horn (Node-RED) to speak text on one speaker. Never raises."""
    try:
        url, speaker, volume = SPEAK.split("|")
        body = json.dumps({"action": "say", "deviceIds": [speaker], "text": text,
                           "value": int(volume), "name": "SchoolAir Flower"}).encode()
        req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            emit("said", text=text, ok=r.status == 200)
    except Exception as e:
        emit("said", text=text, ok=False, detail=str(e)[:200])


CLAP_ACTIONS = {2: action_down, 3: action_resume}


def on_whistle(now, hz, ms, short=False):
    """Whistle commands. Three plain whistles in a row = toggle the lights.
    Two notes a step apart = bi-tone: high then lower = down, low then higher = resume."""
    global last_whistle, whistle_run, last_command
    start = now - ms / 1000
    if start - last_command < QUIET_AFTER_S:
        return                               # tail of the last command: ignore
    if whistle_run and (start - whistle_run[-1][0] > TRIPLE_GAP_S
                        or not 1 / TRIPLE_PITCH <= hz / whistle_run[0][1] <= TRIPLE_PITCH):
        whistle_run = []                     # a pause or a pitch jump: a new run starts
    whistle_run.append((now, hz))
    if len(whistle_run) == 3:                # third same-pitch whistle in a row
        whistle_run, last_whistle, last_command = [], None, now
        emit("triple_whistle")
        if ACTIONS_ON and LIGHTS:
            command(action_lights, "triple")
        return
    if short:                                # short pips count for the lights only,
        last_whistle = None                  # never for a bi-tone that moves the motor
        return                               # (two noise blips drove TEST down, 2026-12-02)
    prev, last_whistle = last_whistle, (now, hz, ms)
    if not prev or start - prev[0] > BITONE_GAP_S:
        return                               # first note (or too long a pause)
    ratio = hz / prev[1]
    if ratio >= BITONE_STEP:
        shape, action = "rising", action_resume
    elif ratio <= 1 / BITONE_STEP:
        shape, action = "falling", action_down
    else:
        return                               # same note twice: maybe a triple coming
    last_whistle, whistle_run, last_command = None, [], now   # this pair is used up
    emit("bitone", shape=shape, hz=[round(prev[1]), round(hz)])
    if ACTIONS_ON:
        command(action, shape)


def command(n, label=None):
    """Start an action, one at a time. n is a clap count or an action function."""
    global worker
    if worker and worker.is_alive():
        emit("command", heard=label or n, does="ignored: busy")
        return
    action = n if callable(n) else CLAP_ACTIONS.get(n)
    if not action:
        return

    def go():
        try:
            action()
        except Exception as e:           # never let an action kill the listener
            own_move.clear()
            emit("action_failed", action=action.__name__, detail=str(e)[:200])

    worker = threading.Thread(target=go, daemon=True)
    worker.start()


def measure(a):
    """Loudness (dBFS), zero-crossing pitch estimate (Hz) and periodicity of one frame."""
    mean = sum(a) / len(a)
    sq = 0.0
    crossings = 0
    prev = a[0] - mean
    for s in a:
        v = s - mean
        sq += v * v
        if (v >= 0) != (prev >= 0):
            crossings += 1
        prev = v
    rms = math.sqrt(sq / len(a)) or 1.0
    db = 20 * math.log10(rms / 32768)
    hz = crossings * RATE / (2 * len(a))
    # Periodicity: how well the frame matches itself one period later.
    # Near 1 for a whistle (a pure tone), near 0 for noise like "shhh".
    lag = max(1, round(RATE / hz)) if hz > 0 else 1
    acc = 0.0
    for i in range(len(a) - lag):
        acc += (a[i] - mean) * (a[i + lag] - mean)
    per = acc / sq if sq else 0.0
    return db, hz, per


def emit(kind, **info):
    ev = {"t": time.strftime("%H:%M:%S"), "event": kind, **info}
    print(json.dumps(ev), flush=True)
    try:
        tmp = EVENT_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(ev, f)
        os.replace(tmp, EVENT_FILE)
    except OSError:
        pass


def main():
    # Stopping the listener in the middle of its own drive would lose the
    # flower's position (and force a re-home with the grind on the stop: bench
    # 2026-12-01 19:28). So on SIGTERM, let a running drive finish first.
    import signal

    def stop(*_):
        if worker and worker.is_alive():
            emit("stopping", detail="waiting for the drive to finish")
            worker.join(timeout=150)
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    listen(None)


def listen(floor):
    """Listen for ever; clap groups start actions in a thread (command())."""
    prev_db = -90.0
    burst = None                 # frames of the sound in progress: [(db, hz, periodicity)]
    group = []                   # recent short sounds: [(time, kind, dB above background)]
    tail = False                 # a fading echo is still above the background
    muted_until = 0.0            # audio time until which we ignore sound (motor moving)
    last_status = 0.0
    t = 0.0                      # audio time (s): counts frames, so timing follows the sound itself
    print(json.dumps({"t": time.strftime("%H:%M:%S"), "event": "listening",
                      "device": DEVICE, "actions": ACTIONS_ON}), flush=True)

    for a in frames():
        db, hz, per = measure(a)
        t += FRAME / RATE
        now = t

        # The motor clicks like knocks: hear nothing while the flower moves,
        # whoever drives it (the flower service, or our own drive down).
        if own_move.is_set() or os.path.exists(MOVING_FLAG):
            muted_until = now + MUTE_AFTER_S
        if now < muted_until:
            burst, tail = None, False
            group.clear()
            prev_db = db
            continue

        if floor is None:
            floor = db
        if burst is None and db < floor + 6:
            floor += (db - floor) * 0.02         # learn the room, slowly

        sharp = db > floor + ONSET_DB and db - prev_db > JUMP_DB
        if tail and db < floor + SUSTAIN_DB - 4:
            tail = False                         # the echo has died away

        if burst is None:
            if sharp:
                burst = [(db, hz, per)]               # sharp start: maybe a clap
                tail = False
            elif db > floor + SUSTAIN_DB and not tail:
                burst = [(db, hz, per)]               # soft start: maybe a whistle
        else:
            peak = max(b[0] for b in burst)
            if sharp and burst[-1][0] < peak - 6:
                # a new crack while the last sound is already fading: a second clap
                classify(burst, floor, now, group)
                burst = [(db, hz, per)]
            elif db > floor + SUSTAIN_DB - 4 and db > peak - DECAY_DB:
                burst.append((db, hz, per))
            else:
                classify(burst, floor, now, group)
                burst = None
                tail = db > floor + SUSTAIN_DB - 4   # still echoing: no soft starts
            if burst and len(burst) * 20 > 3000:  # cap one sound at 3 s
                classify(burst, floor, now, group)
                burst = None

        # close a clap/knock group once it's been quiet long enough
        if group and now - group[-1][0] > GROUP_S:
            kinds = [g[1] for g in group]
            kind = max(set(kinds), key=kinds.count)
            n = len(group)
            dbs = [g[2] for g in group]
            emit(kind, count=n, db=dbs, hz=[g[3] for g in group], per=[g[4] for g in group])
            group.clear()
            # claps only (knocks are mostly the motor or a keyboard), and every
            # clap loud enough (quiet "claps" were voices and knocks: 2026-12-01)
            if ACTIONS_ON and CLAP_ACTIONS_ON and kind == "clap" and min(dbs) >= CMD_MIN_DB:
                command(n)

        if now - last_status > 60:               # proof of life, once a minute
            print(json.dumps({"t": time.strftime("%H:%M:%S"), "event": "background",
                              "db": round(floor, 1)}), flush=True)
            last_status = now
        prev_db = db


def classify(burst, floor, now, group):
    ms = len(burst) * 20
    peak = max(b[0] for b in burst)
    if ms < SUSTAIN_MS:
        # Short sounds: a whistle "pip" has one clear pitch; claps are noise.
        pitch = sum(b[1] for b in burst) / len(burst)
        spread = math.sqrt(sum((b[1] - pitch) ** 2 for b in burst) / len(burst))
        per = sum(b[2] for b in burst) / len(burst)
        if ms >= PIP_MIN_MS and 1000 < pitch < 3800 and spread < pitch * 0.1 and per > 0.5:
            emit("whistle", hz=round(pitch), ms=ms, short=True)
            on_whistle(now, pitch, ms, short=True)
        elif ms <= SHORT_MS and peak > floor + ONSET_DB:
            group.append((now, "knock" if pitch < KNOCK_HZ else "clap", round(peak - floor),
                          round(pitch), round(per, 2)))
        return                                   # otherwise too short to be a held sound
    core = burst[2:-2] or burst
    hzs = [b[1] for b in core]
    mean = sum(hzs) / len(hzs)
    spread = math.sqrt(sum((h - mean) ** 2 for h in hzs) / len(hzs))
    per = sum(b[2] for b in core) / len(core)
    if 600 < mean < 3800 and spread < mean * 0.08 and per > 0.5:
        emit("whistle", hz=round(mean), ms=ms)
        on_whistle(now, mean, ms)
    elif mean > 1200 and per < 0.3:
        emit("hiss", ms=ms, db_above=round(peak - floor))
    else:
        emit("loud", ms=ms, db_above=round(peak - floor), hz=round(mean))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
