# What a unit asks of the server

Every call the firmware (2.3.37) makes to a SchoolAir server, what it sends and
what it reads back. Written 2026-12-01 because schoolair-server (Oded, AWS) is
deprecated: the schoolair Supabase project takes over, and must answer these
calls the same way, or the firmware must change with it.

Nothing here comes from the server's code. It is what the unit sends and the
reply fields it actually reads; anything else in a reply is ignored.

## Where the address lives

| Setting | Where | Used for |
|---|---|---|
| `NEW_SERVER_BASE_URL` = `https://dashboard.schoolair.org` | `registration_wizard/config.py` (code, not .env) | registration, token check, invite status, Bluetooth internet check |
| `HEARTBEAT_URL`, `VALIDATE_URL` | same file, full URLs on the same host | register, validate-token |
| `NEW_SERVER_URL` | `.env`, **written by the wizard at registration** (= `NEW_SERVER_BASE_URL`) | upload, validate, alerts |
| `NEW_INGEST_URL` | `.env`, optional | overrides `{NEW_SERVER_URL}/aqc/v1/ingest` |
| `NEW_AUTH_TOKEN` | `.env`, written at registration (the register reply's `auth_token`) | Bearer token on every call after registration |
| `SERVER_URL`, `INGEST_URL`, `AUTH_TOKEN` | `.env` | legacy RMIT server `data.schoolair.org` (mirror, below) |

So there are two places: the code constant for registration, and `.env` for
everything afterwards. A unit registered today keeps talking to
`dashboard.schoolair.org` until its `.env` changes. `schoolair_setup.sh` already
did one such move on update (54.252.165.86:3000 → dashboard.schoolair.org,
`NEW_SERVER_URL migrated`).

Firmware updates themselves (`schoolair-update`, `schoolair-dev-update`) come
from GitHub, not from the server; the server only says *when* (`min_version`).

## The device's identity headers (every call after registration)

```
Authorization:          Bearer <NEW_AUTH_TOKEN>
Content-Type:           application/json
X-Schoolair-Version:    2.3.37
X-Schoolair-Channel:    dev | stable
X-Schoolair-Hardware:   indoor+flower | indoor | outdoor | unknown
X-Device-Mac:           wlan0 MAC          (left out if unknown)
X-Device-Cpu-Serial:    Pi CPU serial      (left out if unknown)
X-Schoolair-Redetect-Done:  <id>           (only after a re-check ran)
X-Schoolair-Bluetooth-Done: <id>           (only after Bluetooth was opened)
```

The old server binds the token to the MAC (401 without a matching
`X-Device-Mac`) and to the CPU serial when it is on file. The unit id used for
MQTT (`mqtt_publish.public_id`) is derived from the CPU serial:
sha256(serial.strip().lower()), first 7 bytes big-endian, >> 6, 10 Crockford
base32 characters (0123456789ABCDEFGHJKMNPQRSTVWXYZ).

## 1. Register (once, from the wizard)

`POST {NEW_SERVER_BASE_URL}/aqc/v1/register`: hotspot page, Bluetooth (Improv),
SD card file (`card_config.py`) and SSH (`ssh_register.py`) all end here,
through `wizard.register_and_save` (the hotspot page builds the same body inline).

Headers: `Authorization: Bearer <registration token from the invite>`.

```json
{"mac_address": "b8:27:eb:..", "cpu_serial": "0000000003..",
 "nickname": "Room 12", "migrate": false,
 "new_asset": {"nickname": "Room 12", "type": "indoor|outdoor", "site_name": "Main building" | null},
 "mqtt_public": true}
```
`mqtt_public` only when the card/installer said so (true or false); the hotspot
page never sends it (no checkbox there yet).

Reply read: `200` and `{"auth_token": "..."}` → saved as `NEW_AUTH_TOKEN`.
401/403 → "Token rejected". Timeout 15 s. The body is logged with secrets
blanked.

## 2. Check a registration token (before registering)

`POST {NEW_SERVER_BASE_URL}/aqc/v1/validate-token`,
`Authorization: Bearer <registration token>`,
body `{"mac_address": .., "cpu_serial": ..}`.

Reply read: status only. 200 ok; 401/403 rejected; **404 counts as ok**
(endpoint not deployed: register catches a bad token).

## 3. Invite status (SSH registration only)

`POST {NEW_SERVER_BASE_URL}/aqc/v1/invite-status`, no auth,
body `{"tokens": ["..", ".."]}` (the tokens of one invite link).

Reply read: `{"tokens": [{"state": "unused" | ..}, ..]}` in the same order;
on error `{"error": "message"}`.

## 4. Internet check (Bluetooth registration)

`GET {NEW_SERVER_BASE_URL}/health`, no auth. Only the status matters: 200 = online.
The same base URL is handed to the phone at the end of Improv provisioning.

## 5. Upload: live readings and backlog

`POST {NEW_SERVER_URL}/aqc/v1/ingest` (or `NEW_INGEST_URL`), identity headers.

When: one live reading per upload boundary: every 5 min inside the active
window (default 07:00–16:00, set by the server's `schedule`), every 15 min
outside it, on clock boundaries shifted by an offset (`UPLOAD_OFFSET` in .env,
otherwise a random 0–120 s kept in config/settings.json; nothing writes
`UPLOAD_OFFSET` today). Timeout 3 s live, 10 s backlog. Each reading is the mean
of 15 s samples.

```json
{"readings": [{"recorded_at": "2026-12-01T10:05:00+00:00",
               "data": {"sen6x": {...}, "mode": "demo"},
               "is_aggregated": false, "severity": 0}],
 "backlog_readings": 42,
 "bytes_per_reading": 310,
 "wifi_acks": [{"credential_id": 7, "success": true}],
 "hardware": {...}}
```
- `readings`: 1 live reading, or a backlog batch (oldest first; older rows
  aggregated hourly, `is_aggregated: true`). Only `data` survives the offline
  queue, so labels like `mode: "demo"` live inside `data`. A unit whose SEN6x
  has not answered sends `{"unit": {"sensor": null}}` so it still hears replies.
- `backlog_readings`: rows still queued after this batch.
  `bytes_per_reading` only when that is > 0.
- `wifi_acks`, `hardware`: only when there is something new.

Failure: no reply / non-2xx → the reading is queued in SQLite and sent later;
401 and other errors are still checked for `min_version`.

Reply fields read (all optional):

| Field | Effect |
|---|---|
| `credit_bytes`, `recommended_delay_seconds` | backlog budget: batch size = credit / bytes_per_reading, pause between batches; 0 credit = no draining |
| `criteria` | `[{metric, threshold, condition, severity}]`, saved when changed; drives alerts |
| `schedule` | `{"active_start": "07:00", "active_end": "16:00"}` |
| `min_version`, `update_now` | older than min_version → update from GitHub (stable units wait for 01–05 local unless `update_now: true`) |
| `redetect` | `"<id>"`: run a hardware re-check once; repeat until the header says done |
| `bluetooth` | `{"id": "<id>", "minutes": 1–60}`: open Bluetooth registration; **only honoured over https** |
| `wifi_push` | `[{"credential_id", "ssid", "password"}]`: add Wi-Fi networks; acked in the next upload's `wifi_acks` |
| `mqtt` | `{"brokers": [{id, name, host, port, tls, lan_only, username, password, topic_prefix}]}`: absent = no news, `[]` = off (mqtt_server_config.py) |

After a good reply, queued alerts are sent (below).

## 6. Validate (connectivity ping)

`GET {NEW_SERVER_URL}/aqc/v1/validate`, identity headers, timeout 10 s.
At start-up, then every 15 s while the status LED shows "thinking", doubling
up to 5 min while refused. Meant to be cheap (no DB write).

Reply read: 2xx = connected (LED ok); `min_version`/`update_now`,
`credit_bytes`/`recommended_delay_seconds` as in the upload reply.

## 7. Alerts

`POST {NEW_SERVER_URL}/aqc/v1/alert`, identity headers, one alert per call,
after a breach of `criteria` is verified on re-reads:

```json
{"metric": "co2", "value": 1520, "threshold": 1500, "condition": ">",
 "severity": 2, "recorded_at": "..", "delta_seconds": 95,
 "stage1_avg": 1510.5, "stage2_avg": 1530.0, "persistent": true, "verified": true}
```
Reply not read. Unsent alerts are buffered (50, then SQLite) and retried after
each good upload.

## 8. Legacy mirror (RMIT server)

`POST {INGEST_URL}` (default `https://data.schoolair.org/node/aqc/v1/ingest`),
`Authorization: Bearer <AUTH_TOKEN>`, body `{"measurements": [<reading>]}`.
Every live reading, best effort, reply only logged. The hotspot page also has a
"LEGACY" site option that registers at `https://data.schoolair.org/node/aqc/register`
with `{"cpu_serial", "nickname"}`.

## Not server calls

- Security events, remote commands: there is no separate endpoint. The only
  remote actions are the reply fields above (`redetect`, `bluetooth`,
  `wifi_push`, `min_version`, `mqtt`).
- No separate heartbeat/keepalive: the upload is the heartbeat (a sensorless
  unit still uploads its state), and `validate` covers start-up. The wizard's
  "heartbeat" is the register call.
- MQTT goes to a broker, not the server (mqtt_publish.py).

## Moving to a new server

Firmware needs only the base URL, plus the paths above answering the same way.
For the paths to stay as they are, the new backend needs a host that serves
`/aqc/v1/...` (a custom domain or a small proxy in front of Edge Functions;
Supabase's own URL adds `/functions/v1/<function>/` in front).

- New golden image: change `NEW_SERVER_BASE_URL` (and the two full URLs) in
  `registration_wizard/config.py`. The wizard writes it into `.env`.
- Units already registered: their `.env` says dashboard.schoolair.org. Either
  that name moves to the new backend, or an update rewrites `NEW_SERVER_URL`
  (as schoolair_setup.sh did for the old IP) **and** the unit gets a token the
  new backend accepts.
