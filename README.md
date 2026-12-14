# schoolair-pi

Raspberry Pi gateway for the SchoolAir platform. Handles device registration,
sensor reading and data ingestion to the central server. Alerts are decided
server side from the uploaded readings (the unit raised its own until 2.3.38).

---

## Quick start — fresh Pi

1. Flash **Raspberry Pi OS Lite** (Trixie) with Raspberry Pi Imager: the 32-bit
   build for a Pi Zero W, 64-bit for newer boards. In Imager's customisation:
   username `admin`, your Wi-Fi, SSH on.
2. Connect the sensor, boot, SSH in and run:

```bash
curl -sSL https://raw.githubusercontent.com/SchoolAir/schoolair-endnode/main/schoolair_setup.sh | sudo bash
sudo reboot
```

This clones the repo to `/home/admin/schoolair/`, installs dependencies (the
telemetry service gets its own venv, `.venv`, from `requirements.txt`), builds
the SEN6x binaries, detects whether this is an indoor or outdoor unit,
configures a Wi-Fi hotspot for first-boot registration, and enables all
systemd services. It takes about 15 minutes on a Pi Zero W. Idempotent —
safe to re-run. Indoor units install pigpiod by themselves after the reboot,
once they are online.

To use a different admin username:

```bash
curl -sSL ... | sudo ADMIN_USER=pi bash
```

### OTA updates — already-deployed Pis

**Since 2.3.44, stable flowers update themselves at night from GitHub**
(`nightly_update.py`, run hourly by `schoolair-nightly-update.timer`), registered
or not. Oded's server, which set `SCHOOLAIR_MIN_VERSION`, is gone. To release:

1. Bump `VERSION` in `jobs/ingest.py`, and set `rollout.json` to the same version
   with today's date: `{"version": "2.4.0", "start": "2026-12-20", "days": 7, "paused": false}`.
2. Merge to `main`. Each flower updates on its own day of the 7
   (`start` + hash(unit id) % 7), in its own hour between 01:00 and 05:00 local time
   (`/etc/schoolair-timezone`, else Europe/Madrid).
3. Something wrong? Set `"paused": true` in `rollout.json` on `main`: flowers that
   haven't updated yet stop at once.

A flower switched off at night that has been due for 7 days updates at its next
check outside school hours (weekends, weekdays before 07:00 or from 17:00).
An unregistered flower can't confirm an update by uploading, so its rollback
watchdog confirms it on the flower itself: healthy services and a fresh reading.

The server route below still works where a server sends `update_available`.

Once a Pi is registered and in the field, the server can push an update without
physical access. Set `SCHOOLAIR_MIN_VERSION` on the server to the new target
version — every Pi will self-update within its next drain cycle (≤ 30 min during
school hours, ≤ 2 h outside them).

**What happens on the Pi:**

1. The drain loop receives `"update_available": true` in the ingest response.
2. It calls `sudo /usr/local/bin/schoolair-update` (pre-approved via sudoers).
3. The wrapper downloads the current `schoolair_setup.sh` from GitHub and runs
   it with `--update`, skipping host-config steps (hostname, apt, I2C, networking).
4. Updated code is deployed, pip deps installed, C binary recompiled if changed,
   and `sen6x.service` + `schoolair.service` are restarted.
5. `.env` and all hardware configuration are left untouched.

**To trigger a fleet update:**

```bash
# 1. Bump VERSION in jobs/ingest.py (e.g. "2.1.0")
# 2. Merge to the main branch
# 3. Set on the server and restart:
SCHOOLAIR_MIN_VERSION=2.1.0
```

**Channels.** Each unit follows a channel, written in `/etc/schoolair-channel`:

| Channel | Units | Installs from | Updated when |
|---|---|---|---|
| `stable` (default, file absent) | schools | `main` | its night on `rollout.json`'s schedule (above), or a server's `update_available` |
| `dev` | the bench unit | `dev` | `schoolair-dev-update` finds a newer `VERSION` on the `dev` branch: it runs from `schoolair-dev-update.timer` every hour and installs it, without anyone running the update by hand |

Both use the same `schoolair-update` and the same 40-minute rollback watchdog.
A dev update waits for any flower move to finish first, and a version that was
rolled back is recorded in `/var/lib/schoolair/dev-update-rolled-back` and not
tried again. To put a unit on dev: `echo dev | sudo tee /etc/schoolair-channel`.
A fresh setup ignores the channel file and installs `main` unless told otherwise,
so a new dev unit is set up with:

```bash
echo dev | sudo tee /etc/schoolair-channel
curl -sSL https://raw.githubusercontent.com/SchoolAir/schoolair-endnode/dev/schoolair_setup.sh | sudo REPO_BRANCH=dev bash
```
The channel is sent in the `X-Schoolair-Channel` header with every upload.

**To update a single Pi manually:**

```bash
sudo schoolair-update
```

The DB column `devices.firmware_version` is updated on every ingest so you can
query which Pi is running which version.

---

## How it works

### Service topology

Six systemd services run on every Pi:

```
sen6x.service            One-shot — runs `sen6x_read --init` at boot. Starts
                         continuous measurement and waits for the first valid
                         sample (fast if sensor already running, up to 75 s
                         cold). schoolair.service depends on it completing.

schoolair-first-boot     One-shot — assigns a unique hostname to cloned images
  .service               (schoolair-YYMDD-XXXX). No-op if already set.

schoolair-launcher       One-shot — waits up to 60 s for a client WiFi
  .service               connection. Connected + AUTH_TOKEN → exits (normal
                         operation). Connected, no token → starts wizard.
                         No connection → brings up AP hotspot + starts wizard.

schoolair-wizard         Browser-based registration + Wi-Fi setup (Microdot,
  .service               port 80). Started on demand. Stops itself after a
                         successful registration; idle-timeout stops it on LAN.

schoolair-ble            Bluetooth registration (Improv Wi-Fi over BLE).
  .service               Pulled in by the wizard and stops with it; exits at
                         once on a registered device.

schoolair.service        Main telemetry process (see below). Starts after the
                         launcher exits. Restarts automatically on failure.

schoolair-netwatch       Persistent — monitors WiFi after boot. On uplink loss
  .service               for 2 min, brings up the AP hotspot and wizard. While
                         in AP mode with saved networks, probes for those
                         networks every 5 min (briefly closing the AP during
                         each probe). Closes AP and restarts telemetry on
                         reconnect.
```

### Latest reading file

Every sample the telemetry process takes (every 15 s, `SAMPLE_INTERVAL`) is
written, atomically, to `/run/schoolair/latest.json`. A metric the sensor had no
valid value for is `null`:

```json
{"data": {"sen6x": {"co2": 742, "pm25": 0.8, "temp": 28.5, ...}}, "recorded_at": "2026-09-28T21:31:43+00:00"}
```

If a read fails altogether, the file says so instead of keeping the last good
reading, so a consumer can react at once rather than wait for the reading to go
stale:

```json
{"data": null, "recorded_at": "2026-09-29T21:40:00+00:00", "error": "Sensor script failed: ..."}
```

This is the interface for other services on the same Pi that need the current
reading without opening `queue.db` (whose rows disappear as they upload) or
talking to the sensor. It lives on tmpfs, so it costs no SD-card writes and is
simply absent until the first reading after boot. The first consumer is the
**wilting-flower actuator** (`schoolair-flower.service`, repository
`SchoolAir/Flower-End-node`): a separate service that reads this file once a
minute and drives a stepper so a silk flower stands or droops with CO₂ and
PM2.5. That service owns the flower mechanics; this one owns the data. Neither
imports the other, and removing either leaves the other working.

### Sharing pigpiod with the flower

pigpiod has a single wave transmitter, and starting a wave replaces the one
playing. The status LED breathes with waves; the wilting-flower service drives
its stepper with waves too, and it has no position sensor, so a wave that cuts a
move mid-way loses the flower's position. The two agree on one file:
`/run/schoolair-flower/moving`, which the flower service creates before every
move and removes after it. While it exists `led_status.py` sends no waves and
holds a steady glow on plain PWM (timed independently by pigpiod); when it goes,
the LED resends its current pattern. The unit's `ExecStopPost` and the daemon's
own cleanup skip `wave_tx_stop`/`wave_clear` while the flag exists, for the same
reason. The flower side waits 1.5 s after raising the flag, watches
`wave_tx_at()` during the move, and treats a replaced or overdue wave as an
interruption (position unknown, re-home).

The flower can also ask the LED for "thinking" when it is holding still because
it has no valid reading (a sensor fault, or a reading too old). It writes the
word to `/run/schoolair-flower/led-request`, refreshes it every poll while it
holds, and deletes it when it has a reading again. That request can only turn
"ok" into "thinking"; errors, AP mode and "no_sensor" still show. A request not
refreshed for 5 minutes is ignored. It has its own file because the shared
`/run/schoolair-led-state` is rewritten to "ok" by every upload.

### Hardware detection

A unit works out what it is from what is connected to it, so one image and one
setup serve every model. Nothing is configured by hand, and no jumpers are used.

| Part | How it is found | Result |
|---|---|---|
| Sensor: SEN63C or SEN65 | `detect_unit_type.sh` asks the sensor for its product name over I2C (via `sen6x_read`) | `/etc/schoolair-unit-type`: `indoor` (SEN63C) or `outdoor` (SEN65) |
| Wilting flower | `detect_flower.sh` looks for the stepper's ULN2003 driver board on GPIO17/27/22/23 (below) | `/etc/schoolair-flower-fitted` present or absent |
| Status light | Not detected: assumed present on every indoor unit without a flower (below) | `schoolair-led.service` drives GPIO24 |

**Flower.** Each ULN2003 input has about 13 kΩ to ground. With the Pi's pull-up
on, a pin wired to the board reads low (about 0.7 V, too little to move the
motor) and an open pin reads high. If all four read low, the marker is created.
If all four read high, it is removed. A mix means a loose jumper wire: the
script logs which pins and leaves the marker as it was. Each pin is read with
the pull-down first: high even then means a power wire is on it.

**Wiring faults.** A mix or a power wire is a wiring fault, named by the
driver input and its header pin (`IN4-open`: motor wire IN4 is not on pin 16;
`IN2-power`: a power wire is on pin 13). It keeps the flower still: the
service's drop-in won't start it while `/run/schoolair-motor-wiring-fault`
exists, because a motor on the wrong wires grinds, turns one way only and can
push the carriage off (APV8D, 2026-12-13). A check with the wires right removes
the file; restart the unit (or run `sudo schoolair-redetect`) after fixing them.
No SEN6x answering is the fault `sensor`. The faults go into the hardware
record (`"wiring"`) and out with every check-in (`X-Wiring`: `ok`, the codes
comma-separated, or nothing before the first check), on MQTT (`wiring`, and
`flower_state` = `wiring fault`) and to the Bluetooth setup page (`wiring` in
the status). `hardware_record.py wiring` prints them in words. What the unit
can't tell: motor wires in reverse order (the motor turns backwards; only a
person watching the first move can see it). The motor itself, behind
the board's socket, can't be seen. The pins are never probed while the flower
service holds them (it drives them as outputs, and an input mid-move would lose
the position). The old GPIO26 strap is no longer read.

**Status light.** Today's light is a plain two-leg LED on GPIO24, and it is
assumed to be there. It can't be detected as wired: with either pull, a plain
LED reads the same as an open pin, and the Pi has no analog input to tell the
difference. Driving GPIO24 with no LED on it is harmless and costs one pin that
nothing else needs. The plan is for the plain LED to stay the fallback:
- If a richer status light (for example a WS2812 smart LED) or a screen is added
  later, it gets its own check here. The plain LED is driven only when neither
  is found.
- If one is ever needed, a plain LED can be made detectable without an extra
  pin. Put a 10 kΩ resistor across its legs, in the LED's own lead: the
  pull-up test then reads low only while the LED is plugged in, just like the
  flower's board.

**When it runs.** The sensor type is detected at a clone's first boot and on
every setup/update. A unit whose sensor didn't answer then (set up before the
sensor was fitted) gets its type later, from the boot hardware check, a
re-check (`schoolair-redetect`), an update, or the telemetry service as soon as
the sensor answers while the unit runs (it then runs the re-check itself),
whichever sees the sensor first;
an indoor unit then looks for its flower and starts it. A known type is never
changed. The flower is checked:
- at every boot, before the flower starts (`schoolair-detect-hardware.service`).
  This catches a flower fitted or taken out between boots;
- at a clone's first boot, and on every setup/update. While the flower service
  runs it owns the pins, so an update only catches a newly fitted flower;
- on request, by hand: `sudo schoolair-redetect` waits for any move, stops the
  flower, probes, and starts it again if the board is still there (it re-homes);
- on request, from the server: `"redetect": "<id>"` in an ingest response runs
  the same command. The unit runs each id once and reports it back in the
  `X-Schoolair-Redetect-Done` header.

**Hardware record.** Every check also goes to `/var/lib/schoolair/hardware.json`
(`hardware_record.py`), which keeps a history the marker files don't:
- one entry per part (`SEN63C`, `SEN65`, `flower`, `status_led`, and the
  auxiliary I2C sensors such as `mgs_v2` and `o3`), with `first_seen` and
  `last_seen`;
- a part that goes away keeps its entry: `present` turns false, `last_seen`
  stays its last confirmation, and `missing_since` / `last_missed` give the
  first and the latest check that didn't find it. If it comes back, that
  absence moves to `last_gap`. A SEN6x swap therefore shows the old model
  missing and the new one first seen;
- `"how": "assumed"` (with a `basis`) marks a part that is taken to be there
  rather than detected: today the status light on indoor units;
- `checks` gives the last check of each kind, and `first_check` /
  `last_check` the first and latest check overall.

The SEN6x and the status light are checked at every boot
(`schoolair-hardware-check.service`, after `sen6x.service`), on every
setup/update and by `schoolair-redetect`. The telemetry service also confirms
the SEN6x as it reads it (every 6 h, or at once if the model changes or the
sensor stops answering for 10 min) and records the auxiliary sensors it finds at
start. The Bluetooth registration reads the record to tell the page which
sensor the unit has. A check that can't tell (sensor not ready, pins in use)
changes nothing, and `prepare_image.sh` removes the record from golden images.
`python3 ~/schoolair/hardware_record.py show` prints it.

Every request to the server carries `X-Schoolair-Hardware`: `indoor+flower`,
`indoor`, `outdoor` or `unknown`. `prepare_image.sh` removes the flower marker
from golden images, so each clone checks its own hardware.

### Installing the flower

The flower's code is developed in `SchoolAir/Flower-End-node`, which is
private, and units have no GitHub credentials. So the files a unit needs are
bundled here, in `flower/`, at one pinned commit. `flower/SOURCE` records that
commit and a checksum per file. Setup and every OTA update install them on
indoor units into `~/flower`, offline, backing up what they replace so a
rollback restores the previous flower too. `calibration.json` is created once
and never replaced. A commit that is already installed is skipped.

To ship a new flower version: test it on a bench unit, then, on a machine with
access to `Flower-End-node`, run `scripts/vendor_flower.sh <commit>`, run the
tests, and commit `flower/`. Don't edit the files in `flower/` by hand; a test
fails if they no longer match `flower/SOURCE`.

The service is installed and enabled on every indoor unit. A drop-in
(`deploy/schoolair-flower-fitted.conf`) lets it start only when both of these
are true:

- **A flower is fitted** (`/etc/schoolair-flower-fitted`, set by
  `detect_flower.sh`; see [Hardware detection](#hardware-detection)).
- **pigpiod is installed** (`/var/lib/schoolair-pigpio-installed`). On a new
  unit that happens only once the network is up. `schoolair-pigpio-setup.service`
  then starts the flower.

Updates restart pigpiod only when its drop-in changed, and restart the flower
only when its pin changed. Both first wait for any move in progress to finish
(`wait_for_flower_move`).

### Telemetry process

`main.py` runs two concurrent coroutines:

- **Logs stay on the card.** The journal is persistent (64 MB cap, synced
  every minute), so after a reboot `journalctl -b -1` reads the previous boot
  and `journalctl --list-boots` lists them. Before 2.3.21 it lived in RAM.
- **Starts without a network.** `schoolair.service` waits only for the sensor,
  not for Wi-Fi: readings and `latest.json` begin within about a minute of
  power-up wherever the unit is, and uploads queue in SQLite until a network
  appears.
- **Ingest loop** — samples the sensor every 15 s and publishes each sample
  locally (see *Latest reading file*). On a clock-aligned schedule (5 min during
  the active window, 15 min outside it) the mean of that interval's samples
  becomes one reading, which is uploaded at once or kept in SQLite and drained
  to the server in batches. SEN6x "no valid value" codes (CO2 32766/32767,
  PM 6553.5, …) are recorded as `null` and left out of the mean.

- **Microdot server** — lightweight local web server (port 8080). Serves the
  real-time dashboard at `/` and pushes live sensor state over WebSocket at
  `/ws`. nginx on port 80 proxies to this once the device is registered.

### Buffer strategy

The ingest loop is RAM-first: up to 500 readings are held in memory. SQLite is
only written when the server is unreachable **and** the RAM buffer is full. On
reconnect the next drain sends both the SQLite backlog and the current RAM
buffer in a single batch. On clean shutdown (`systemctl stop`, `sudo reboot`)
the unsent reading is flushed to SQLite before exit.

### Drain timing

Drains are event-driven: the read loop triggers a drain whenever the time since
the last drain would exceed the configured interval if the current read were
skipped. This guarantees drains happen *within* the configured window (25–30 min
active, 105–120 min idle) without a separate polling timer.

---

## First boot — registration

On first boot the launcher detects no `AUTH_TOKEN` and starts the wizard.
Connect to the `SchoolAir_Setup` Wi-Fi hotspot or navigate to
`http://schoolair-register.local` on the same network. The wizard guides you
through:

1. Device registration with the SchoolAir server
2. Wi-Fi configuration (connects the Pi to the school network)

After registration the wizard writes `AUTH_TOKEN` to `.env`, restarts
`schoolair.service`, and exits. nginx activates to proxy port 80 → port 8080.

**Filling the card.** A card written from a golden image grows its root to fill
the card on its first boot: the initramfs grows the partition (`resize` in
`cmdline.txt`, which `prepare_image.sh` puts back) and `rpi-resize.service` the
filesystem. Cards from images up to image-20261207b missed the first half and
stayed at ~3.4 GB; from 2.3.47 `grow_root.sh` (every boot, and on each update)
grows the partition and filesystem online when the card isn't filled. Log:
`journalctl -u schoolair-grow-root`; the old partition table is kept in
`/var/backups/schoolair-partitions-*.sfdisk`.

### From the card's setup file

Every card holds the same image; one small file per unit on the boot partition
(FAT, writable from any computer) says what makes it that unit. The school
portal (schoolair.org/install) writes it, or has the person drag it onto the
card, and the SchoolAir Installer writes it with the image:

```json
/boot/firmware/schoolair_config.json
{"one_time_key": "<single-use registration token>",
 "building": "Main Campus", "room": "Room 12",
 "wifi_name": "SchoolNet", "wifi_password": "...",
 "wifi_country": "ES", "hostname": "schoolair-26B18-40ed", "environment": "indoor"}
```

Any `schoolair_config*.json` is read (a browser saves a second download as
`schoolair_config (1).json`); the last three fields are optional extras.
The earlier form, `/boot/firmware/schoolair.json` with `"version": 1`, still
works. `schoolair-card-config.service` runs `registration_wizard/card_config.py`
once, after first-boot and before the launcher:

1. reads the file and deletes it at once (it holds the Wi-Fi password and the
   key); with several, the newest is used and all are deleted;
2. sets the hostname (`set_hostname.sh`), the Wi-Fi country and network
   (saved as the wizard saves them);
3. with a key, registers the unit as the room in the building, as
   `ssh_register.py` does (`via: "card"`).

What was applied, without the secrets, is kept in
`/var/lib/schoolair/card-config.json`. Without a key, or if registration fails,
the launcher finds no token and opens the hotspot and Bluetooth as usual.

### The card's label

`registration_wizard/card_label.py` keeps `/boot/firmware/schoolair-unit.json`
on the boot partition: the SchoolAir version, hostname, CPU serial and short
ID, whether the unit reads `schoolair_config.json`, and whether it is
registered, with the asset and site it was registered as. No tokens or Wi-Fi
passwords. Any computer can read it, so the SchoolAir Installer can tell a
SchoolAir card (registered or not) from an empty card or plain Raspberry Pi OS
before offering to erase it. `schoolair-card-label.service` refreshes it at
every start, the wizard after each registration, and `prepare_image.sh` leaves
a `"new": true` label on the golden image.

The hostname in a setup file is applied only if it follows SchoolAir's own
pattern (`schoolair-YYMDD-XXXX`), so units stay recognisable in a network scan.

### Over Bluetooth

While the wizard runs, `schoolair-ble.service` also advertises the device as
`SchoolAir-<ID>` (a 5-character ID from the CPU serial —
`device_identity.short_id()`). The registration web page connects over Web
Bluetooth, writes the registration token and device name to the SchoolAir
service, then sends the Wi-Fi details over Improv Wi-Fi. The device joins the
network, registers exactly as the wizard does, and reports each step back
(wrong password, no internet, token rejected, done) without the phone ever
joining the hotspot. On a failure the hotspot comes back, so both paths stay
usable. Writes need an encrypted link: the phone shows a pairing prompt once.

A registered device that loses its network advertises too, whenever netwatch
brings the AP up (see below). The page then sees `"registered": true` in the
first Status value and only reconnects it to Wi-Fi: the token is validated but
not used up, and the registration is left as it is. A registered device that is
online doesn't advertise, unless Bluetooth was opened on request.

**On request.** `sudo schoolair-bluetooth MINUTES` opens Bluetooth registration
for 1-60 minutes, even on a registered unit that is online. The LED
double-blinks meanwhile; asking again moves the end, and a registration in
progress is finished before it closes. The server asks for it with
`"bluetooth": {"id": "<id>", "minutes": N}` in an ingest response (sent with
`scripts/unit-request bluetooth <unit>` in schoolair-server). The unit runs each
id once and reports it back in the `X-Schoolair-Bluetooth-Done` header. Only the
server can ask: the request arrives in the reply to the unit's own HTTPS upload,
and the unit opens no port. It is picked up with the next upload, within 5
minutes during the active window and 15 outside it.

Guards against someone nearby tying a unit up: a phone that stays silent for
2 minutes (the page reads Status every 30 s while open) or stays connected
for 15 minutes is disconnected, never mid-attempt; after 5 failed attempts in a
row the device stops advertising and refuses writes for 5 minutes. Wi-Fi
passwords are never logged, and the wizard shell-quotes the SSID and password
it hands to `nmcli`.

**Finished credentials (creds 2, from 2.3.46).** The first Status value says
`"creds": 2`: the device takes `{"device_id", "token", "nickname"?}` in the
Registration write. That is what schoolair.org/install sends after it has
registered the flower for the school in Supabase (`register-unit`), so the
flower registers nothing itself. Once on Wi-Fi it checks in with Supabase
(`unit-check-in`) with those credentials, and only then saves them: `DEVICE_ID`
and `AUTH_TOKEN` in `.env` (made 0600), the room name as `asset_name` in
`status.json`. A refused check-in (401) reports `registration_rejected`; no
answer reports `no_internet`; nothing is saved on either. From then on the
flower uploads its readings to `https://data.schoolair.org/apiV0/measurements/<device_id>`
and checks in at every start and every 15 minutes, applying a new config
whole (schedule, update now, re-check, Bluetooth, MQTT). To reconnect such a
flower to Wi-Fi the page sends the same pair. Code: `data_server.py`; the
contract is in the schoolair repo, `docs/unit-check-in.md`. Flowers registered
the old way (one-time key, `NEW_AUTH_TOKEN`) are unchanged.

Protocol layer: `registration_wizard/improv.py`; SchoolAir payloads:
`ble_flow.py`; BlueZ GATT server and flow: `ble_provision.py`.

---

## WiFi loss recovery

The `schoolair-netwatch` service handles network loss **after boot** without
requiring a reboot.

```
uplink lost
    │
    ▼ (2-minute grace period — ignores brief blips)
    │
    ▼
AP + wizard (+ Bluetooth) started
    │
    ├── user connects to SchoolAir_AP, or to the device over Bluetooth, and reconfigures WiFi
    │       └── uplink restored → AP closed → telemetry restarted
    │
    └── no manual action taken
            │
            ▼ (every 5 minutes, if saved networks exist AND no client on AP or Bluetooth)
            briefly close AP → try each saved network profile → reopen AP if failed
            │
            └── saved network available → AP closed → telemetry restarted
```

**Grace period (2 min):** Brief WiFi blips — DHCP renewal, AP restart — don't
trigger the fallback.

**Reconnect probe:** While the AP is up, the watchdog checks every 5 minutes
whether any of the Pi's saved WiFi profiles are now reachable. The AP drops for
about 10 seconds during each probe. If a client is currently connected to the
AP hotspot, a phone is connected over Bluetooth, or a registration is running,
that probe cycle is skipped so as not to interrupt an active wizard session.

**Timing overrides** (useful when testing):

| Env var              | Default | Meaning |
|----------------------|---------|---------|
| `NETWATCH_POLL`      | `30` s  | Connectivity check interval |
| `NETWATCH_GRACE`     | `120` s | Uplink-loss grace period before AP mode |
| `NETWATCH_RECONNECT` | `300` s | Interval between reconnect probes in AP mode |

---

## Remote access

Martin, 2026-12-10: every flower can be reached by SchoolAir staff wherever it is, so faults
at a school can be fixed without a visit.

- **How:** each update installs [Tailscale](https://tailscale.com) (setup step 15e, from
  Tailscale's signed package source; its key ships in `deploy/`). The flower dials *out* to the
  team's private network, so most school routers need no change. A network that blocks
  Tailscale altogether (BFIS, 2026-12-11) leaves the flower "offline" until the school allows it.
- **Joining:** each check-in reports `remote` (`schoolair-remote status`: joined, wanted, offline, off,
  missing; offline = logged in before but Tailscale is unreachable, so no new key is asked for). For "wanted", Supabase answers with a single-use key that expires in 10 minutes
  (unit-check-in, docs/unit-check-in.md in the schoolair repo). The flower joins as
  `flower-<unit code>` with the tag `tag:flower`. No key is ever stored on the card or in this
  repo.
- **SSH after joining:** only the team's keys (`deploy/remote_access_keys`), never a password,
  and only from the private network (`100.64.0.0/10`), not from the school's LAN. Until a flower
  has joined, its SSH stays as it was, so a failed join never locks anyone out. Staff testbeds
  (bench, TEST, Edu1) keep key-only SSH from the LAN too: `/var/lib/schoolair/remote-keep-lan`,
  made by hand, never on a school unit (`prepare_image.sh` removes it).
- **Off-switch:** per flower, staff set `remote_access: false` in its check-in config; it
  leaves the network and stays off until set back to `true`. For all flowers, remove the
  Tailscale secrets in Supabase (no new joins) and remove devices in the Tailscale console.
- **Golden image:** `prepare_image.sh` clears the source's Tailscale identity last, so each
  clone joins as itself.

## Local development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt   # the runtime packages plus pytest

cp .env.example .env
# Edit .env: optionally set DEVICE_NICKNAME
```

Run with the mock sensor (no Pi hardware needed):

```bash
MOCK_SENSOR_SCRIPT=./scripts/mock-sensor.sh python main.py
```

Run with the real sensor bridge (Pi only):

```bash
python main.py   # uses read-sensor.sh by default via MOCK_SENSOR_SCRIPT in .env
```

For one-off sensor checks:

```bash
bash scripts/preview.sh
```

---

## Configuration

`config/settings.json` controls the active window — the period during which the
Pi reads and drains at the higher cadence (school hours).

```json
{
    "active_window": { "start": "07:00", "end": "16:00" }
}
```

- Window boundaries must be on a 15-minute mark (`:00`, `:15`, `:30`, `:45`).
- Maximum window length is 9 hours.
- `incident` (optional block): while the air is changing fast, the sensor is
  read every `sample_seconds` (10) instead of every 15 s, so the wilting
  flower can follow within seconds. An incident starts when PM2.5 more than
  doubles (`pm25_jump_factor` 2) or rises across `pm25_threshold` (15 µg/m³),
  or CO2 rises by `co2_jump_ppm` (100) between two readings or across `co2_threshold`
  (1000 ppm). It ends after `steady_minutes` (5) with every reading within
  ±`steady_pm25` (2) and ±`steady_co2` (50) of the window's mean. Only
  `latest.json` sees the extra readings: the upload mean keeps one reading a
  minute, so uploads are unchanged. `"enabled": false` switches it off. See
  `jobs/incident.py`.
- `demo` (optional block): **for demonstrations only.** While the file
  `/run/schoolair/demo` exists (`touch /run/schoolair/demo` as admin, no
  restart needed) the sensor is read every `sample_seconds` (3) whatever the
  incident detector says, so the flower reacts while people watch. `rm` the
  file to end it; it ends by itself after `max_minutes` (120, from the file's
  mtime, so a new `touch` extends it) and at reboot. Uploads are unchanged.
  Each switch is logged, `latest.json` carries `"mode": "demo"`, and the local
  dashboard shows it. Uploads taken while demo mode was on carry
  `data.mode = "demo"` (absent otherwise), so the server can leave them out,
  and MQTT sends `mode` (normal / incident / demo). A unit on permanent display
  sets `"always": true`: the firmware then keeps the file there itself (after
  a reboot or an `rm`) and it never expires. See `jobs/demo.py`.
- `temp_offset_c` (default `0`): this unit's temperature correction in °C,
  for a sensor warmed by its enclosure. Measure the unit against a room
  thermometer and enter the difference, e.g. `-4.7` if it reads 4.7 °C high.
  Then `sudo systemctl restart schoolair`. The SEN6x applies the offset itself,
  so its humidity reading is corrected too. The offset is lost whenever the
  sensor resets, so the telemetry service sends it at every start and after
  every sensor re-init. Updates keep `settings.json`, so it is set once per
  unit.
- Read and drain intervals are fixed in source (`jobs/ingest.py`) and
  overridable via env vars for testing:

| Env var                  | Default   | Meaning                        |
|--------------------------|-----------|--------------------------------|
| `SAMPLE_INTERVAL`        | `15` s    | local sensor read and `latest.json` cadence (60 s before 2.3.20) |
| `READ_INTERVAL_ACTIVE`   | `300` s   | 5 min — upload cadence inside the window (mean of its samples) |
| `READ_INTERVAL_IDLE`     | `900` s   | 15 min — upload cadence outside the window (mean of its samples) |
| `DRAIN_INTERVAL_ACTIVE`  | `1800` s  | 30 min — max time between drains inside the window |
| `DRAIN_INTERVAL_IDLE`    | `7200` s  | 2 hr — max time between drains outside the window  |

---

## Environment variables

See `.env.example` for the full list. Key ones:

| Variable              | Default                   | Description |
|-----------------------|---------------------------|-------------|
| `AUTH_TOKEN`          | (empty)                   | Device auth token; written by the wizard on first boot |
| `MOCK_SENSOR_SCRIPT`  | `./read-sensor.sh`        | Sensor script; replace with `./scripts/mock-sensor.sh` for development |
| `DEVICE_NICKNAME`     | (hostname)                | Display name shown on the dashboard |
| `PORT`                | `8080`                    | Local Microdot server port |
| `BUFFER_CAPACITY`     | `500`                     | RAM buffer size (readings) before SQLite overflow |
| `LATEST_READING_FILE` | `/run/schoolair/latest.json` | Where each new reading is published for other local services (see below) |

---

## Testing

110 tests. All pass on a laptop except one hardware test that requires a real
SEN6x sensor connected via I2C on a Pi.

```bash
cd schoolair/        # repo root
pytest -m "not hardware"    # laptop-safe (102 tests)
pytest                      # full suite — Pi only

# Bluetooth registration against the local BlueZ (advertises from hci0 briefly)
SCHOOLAIR_BLE_SYSTEM_TEST=1 pytest tests/registration_wizard/test_ble_bluez_system.py
```

See `tests/README.md` for a breakdown by module.

---

## File structure

```
schoolair-pi/
├── config/
│   └── settings.json          Active window configuration
│
├── db/
│   └── queue.py               SQLite offline buffer for readings
│
├── deploy/
│   ├── sen6x.service          SEN6x one-shot initialisation service
│   ├── schoolair-first-boot   One-shot hostname assignment
│   │   .service
│   ├── schoolair-launcher     Boot-time network check → start wizard or proceed
│   │   .service
│   ├── schoolair-netwatch     Persistent WiFi watchdog — AP fallback + reconnect
│   │   .service               probes (see "WiFi loss recovery")
│   ├── schoolair-wizard       Browser registration + Wi-Fi setup
│   │   .service
│   ├── schoolair.service      Main telemetry service
│   └── schoolair-dev          Development (user) service template
│       .service.example
│
├── i2c/sen6x/                 SEN6x C binaries source (sen6x_d, sen6x_read) and Makefile
│
├── jobs/
│   ├── aggregate.py           Hourly folding of old readings to reduce DB size
│   └── ingest.py              Read loop, sampling, upload and backlog drain
│
├── registration_wizard/
│   ├── launcher.sh            Boot-time decision: start wizard or not
│   ├── netwatch.sh            Persistent WiFi watchdog daemon
│   ├── wizard.py              Microdot browser portal (registration + Wi-Fi)
│   ├── ble_provision.py       Bluetooth registration (BlueZ GATT server)
│   ├── ble_flow.py            SchoolAir BLE payloads (token, status)
│   └── improv.py              Improv Wi-Fi protocol framing
│
├── scripts/
│   ├── mock-sensor.sh         Fake sensor output for local development
│   ├── preview.sh             One-shot sensor read to terminal
│   └── populate_queue.py      Debug util — fill the local SQLite queue
│
├── services/
│   ├── sensor.py              Runs sensor script, parses nested JSON output
│   └── trigger.py             Retired — previously SIGUSR1 daemon trigger
│
├── static/
│   └── dashboard.html         Real-time Alpine.js dashboard (served at /)
│
├── tests/                     103 tests across 7 modules
│
├── main.py                    Entrypoint — ingest loop + Microdot server
├── read-sensor.sh             Invokes sen6x_read; sensor.py captures its stdout
├── schoolair_setup.sh         Unified installer + OTA updater (pass --update for field upgrades)
├── schoolair-update           Thin OTA wrapper → /usr/local/bin/ (root-owned, sudoers-approved)
├── state.py                   Shared in-memory sensor state for the dashboard
├── pyproject.toml             Project + pytest config
├── requirements.txt           Python packages installed on the unit
└── requirements-dev.txt       plus the test tools (laptop only)
```
