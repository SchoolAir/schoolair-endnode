#!/usr/bin/env bash
# SchoolAir – Device setup script
#
# Run on a fresh Raspberry Pi OS Lite (Bookworm or later):
#
#   curl -sSL https://raw.githubusercontent.com/SchoolAir/schoolair-endnode/main/schoolair_setup.sh | sudo bash
#
# To override the Pi username (default: admin):
#   curl ... | sudo ADMIN_USER=pi bash
#
# What this script does:
#   0.  Pre-flight checks
#   1.  Hostname  →  schoolair-<sticker ID>, e.g. schoolair-6hccr  (skipped if already set)
#   2.  System packages
#   3.  Clone SchoolAir repo  →  ~/schoolair/  (preserves .env on re-runs)
#   4.  Python dependencies
#   5.  Device utility scripts  →  ~/  (first_boot.sh, set_hostname.sh, add_wifi.sh, schoolair)
#   6.  Registration wizard TLS certificate
#   7.  Build sen6x binaries
#   8.  I2C enable + 100 kHz baudrate
#   9.  NetworkManager Wi-Fi hotspot (SchoolAir_Setup, open)
#   10. Captive-portal DNS hijacking via NM dnsmasq plugin
#   11. Avahi  →  schoolair-register.local
#   12. dhcpcd conflict prevention (Bullseye only)
#   13. nginx  →  port 80 (HTTP) + 443 (HTTPS, self-signed) → telemetry :8080 (disabled until registered)
#   14. Sudoers rule for telemetry to start wizard
#   15. systemd services
#   16. Verification + summary
#
# Port-80 lifecycle:
#   Unregistered:  wizard (Microdot) holds port 80
#   Registered:    wizard exits, nginx activates → proxies port 80 to telemetry :8080
#
# Idempotent — safe to re-run.  Hostname and .env are preserved once set.

set -euo pipefail

# ── Mode ───────────────────────────────────────────────────────────────────────
# Pass "--update" as the first argument to run only the code-update steps,
# skipping host-config steps (hostname, apt, I2C, networking) that never change
# after initial setup.  The default (no argument) runs the full first-time setup.
MODE="${1:-setup}"
[[ "$MODE" == "setup" || "$MODE" == "--update" ]] \
    || { echo "Usage: $0 [--update]"; exit 1; }

# >>> schoolair-detach
# ── Run --update detached from whatever service triggered it ─────────────────
# An automatic OTA is started by the app itself (jobs/ingest.py _trigger_update:
# `sudo schoolair-update`), so this script starts life INSIDE schoolair.service's
# cgroup — and step 15b restarts schoolair.service. systemd kills the whole
# cgroup on stop, this script included: found live, the update died right after
# the app's restart. Everything after it never ran: the netwatch restart, the
# post-restart health check, arming the rollback watchdog (the safety net), the
# final verification — and a failure-triggered rollback would have killed itself
# the same way. (Manual `sudo schoolair-update` over SSH and the canary script
# never hit this: they run outside the app's service.)
#
# Fix: re-run ourselves as a transient systemd unit (its own cgroup under
# system.slice, unaffected by restarting any SchoolAir service) and wait for it.
#  - The unit's output goes to the journal, NOT to a pipe owned by us (--pipe would
#    SIGPIPE the update the moment the app is killed). A `journalctl -f` follower
#    keeps live output flowing to whoever is watching (manual runs, the canary script).
#  - If systemd-run can't be used, fall back to updating in place: a possibly
#    truncated update beats no update.
# Placed before anything with side effects (log redirection, the failure trap).
_schoolair_detach_update() {
    [[ "$MODE" == "--update" ]] || return 0
    [[ -z "${SCHOOLAIR_OTA_DETACHED:-}" ]] || return 0      # we ARE the detached unit
    command -v systemd-run >/dev/null 2>&1 || return 0
    [[ -d /run/systemd/system ]] || return 0                # systemd isn't PID 1
    [[ -r "$0" ]] || return 0                               # piped in (curl | bash): nothing to re-run

    local self unit
    self="$(readlink -f "$0")"
    # Can this box create transient units at all? If not, update in place.
    if ! systemd-run --quiet --collect --wait --unit="schoolair-ota-probe-$$" true >/dev/null 2>&1; then
        echo "note: cannot create a transient systemd unit — updating in place (not detached from the calling service)" >&2
        return 0
    fi

    unit="schoolair-ota-$(date +%Y%m%d-%H%M%S)"
    local env_args=(--setenv=SCHOOLAIR_OTA_DETACHED=1)
    [[ -z "${ADMIN_USER:-}" ]]   || env_args+=("--setenv=ADMIN_USER=${ADMIN_USER}")
    [[ -z "${REPO_BRANCH:-}" ]]  || env_args+=("--setenv=REPO_BRANCH=${REPO_BRANCH}")

    echo "Running the update as ${unit}.service (survives restarting the service that triggered it)"
    journalctl -u "${unit}.service" -f -o cat --no-pager --since now 2>/dev/null &
    local follower=$! rc=0
    systemd-run --quiet --collect --wait --unit="$unit" --description="SchoolAir OTA update" \
        "${env_args[@]}" /usr/bin/env bash "$self" --update || rc=$?
    sleep 1                                                 # let the follower print the last lines
    kill "$follower" 2>/dev/null || true
    wait "$follower" 2>/dev/null || true
    exit "$rc"
}
_schoolair_detach_update
# <<< schoolair-detach

# ── Configuration ──────────────────────────────────────────────────────────────
ADMIN_USER="${ADMIN_USER:-admin}"
ADMIN_HOME="/home/${ADMIN_USER}"

REPO_URL="https://github.com/SchoolAir/schoolair-endnode.git"
REPO_BRANCH="${REPO_BRANCH:-main}"
REPO_DIR="/tmp/schoolair-repo"

SCHOOLAIR_DIR="${ADMIN_HOME}/schoolair"
WIZARD_DIR="${SCHOOLAIR_DIR}/registration_wizard"
I2C_DIR="${ADMIN_HOME}/i2c"

AP_IFACE="wlan0"
AP_CONN="SchoolAir_AP"
AP_SSID="SchoolAir_Setup"
AP_IP="192.168.4.1"

TELEMETRY_PORT=8080

# ── Logging ───────────────────────────────────────────────────────────────────
LOG_FILE="/var/log/schoolair-setup.log"
exec > >(tee -a "$LOG_FILE") 2>&1
echo "━━━ SchoolAir setup started: $(date) ━━━"

# ── Helpers ────────────────────────────────────────────────────────────────────
BOLD='\033[1m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
step()  { echo; echo -e "${BOLD}── $* ──${NC}"; }
ok()    { echo -e "  ${GREEN}✓${NC}  $*"; }
warn()  { echo -e "  ${YELLOW}⚠${NC}   $*"; }
skip()  { echo -e "  –   $* (skipped)"; }
die()   { echo -e "${RED}${BOLD}FATAL: $*${NC}"; exit 1; }

# ── Rollback backup store ─────────────────────────────────────────────────────
# Every file/directory this script overwrites during an --update run is
# backed up here first (mirrored by absolute path, listed in the manifest)
# so a broken update can be restored offline — no network, no GitHub — even
# if the update itself broke networking. install_with_backup() /
# install_dir_with_backup() are the ONLY sanctioned way to replace a path
# the rollback mechanism protects; tests/test_ota_backup_coverage.py fails
# if a direct cp/install to a protected path is ever added outside them.
BACKUP_ROOT="/var/backups/schoolair-update"
BACKUP_MANIFEST="${BACKUP_ROOT}.manifest"

install_with_backup() {
    # $1 = source file, $2 = destination path (file, not directory)
    local src="$1" dst="$2"
    if [ -e "$dst" ]; then
        mkdir -p "$(dirname "${BACKUP_ROOT}${dst}")"
        cp -a "$dst" "${BACKUP_ROOT}${dst}"
        echo "$dst" >> "$BACKUP_MANIFEST"
    fi
    cp "$src" "$dst"
}

install_dir_with_backup() {
    # $1 = source directory (its *contents* are copied in), $2 = destination directory
    local src="$1" dst="$2"
    if [ -e "$dst" ]; then
        rm -rf "${BACKUP_ROOT}${dst}"
        mkdir -p "$(dirname "${BACKUP_ROOT}${dst}")"
        cp -a "$dst" "${BACKUP_ROOT}${dst}"
        echo "$dst" >> "$BACKUP_MANIFEST"
    fi
    mkdir -p "$dst"
    cp -r "${src}/." "${dst}/"
}

wait_for_flower_move() {
    # Restarting pigpiod or schoolair-flower mid-move loses the flower's
    # position and costs a full re-home. /run/schoolair-flower/moving exists
    # only during a move; the longest, a blind home (65 mm down at ~1.5 s/mm),
    # takes about 100 s. Give up after 150 s: the flower then re-homes, safely.
    local i
    for i in $(seq 1 150); do
        [ -e /run/schoolair-flower/moving ] || return 0
        sleep 1
    done
}

restore_from_backup() {
    # Inline fallback used only if ~/schoolair_rollback.sh doesn't exist yet
    # (the very first rollout of this mechanism) — same logic as that
    # script's own restore_from_backup(), kept duplicated intentionally so
    # neither copy depends on the other existing.
    if [ ! -s "$BACKUP_MANIFEST" ]; then
        echo "No backup manifest at ${BACKUP_MANIFEST} — nothing to restore."
        return 0
    fi
    local real_path
    while IFS= read -r real_path; do
        [ -n "$real_path" ] || continue
        if [ -e "${BACKUP_ROOT}${real_path}" ]; then
            echo "Restoring ${real_path}"
            rm -rf "$real_path"
            cp -a "${BACKUP_ROOT}${real_path}" "$real_path"
        else
            echo "WARNING: no backup found for ${real_path} — leaving as-is"
        fi
    done < "$BACKUP_MANIFEST"
}

_rollback_on_failure() {
    local rc=$?
    if [ "$rc" -ne 0 ] && [ "$MODE" == "--update" ]; then
        echo -e "${RED}${BOLD}Update failed (exit ${rc}) — restoring from backup…${NC}"
        if [ -x "${ADMIN_HOME}/schoolair_rollback.sh" ]; then
            "${ADMIN_HOME}/schoolair_rollback.sh" --restore-now
        else
            restore_from_backup
            systemctl daemon-reload 2>/dev/null || true
            for svc in sen6x.service schoolair.service schoolair-netwatch.service schoolair-led.service; do
                systemctl restart "$svc" 2>/dev/null || true
            done
        fi
        echo -e "${RED}${BOLD}Rolled back to the previous working version.${NC}"
    fi
}
trap _rollback_on_failure EXIT

# OS security updates, run at the very end of every OTA (step 15d). Deliberately
# last: the app is already updated, restarted and health-checked by then, so
# nothing here can trip _rollback_on_failure (the EXIT trap) — every failure is
# only a warning, and the next OTA simply tries again.
#  - dpkg --configure -a first: finishes whatever a power cut interrupted.
#  - unattended-upgrade applies only the origins in 50unattended-upgrades
#    (written in 2b), in minimal steps, skips packages whose conffile would
#    prompt, and exits by itself if another package manager holds the lock.
#    Run by hand it ignores APT::Periodic (which stays "0": no daily runs).
#    If a package needs a reboot it schedules one for Automatic-Reboot-Time.
#  - Idle CPU/IO priority: on a Pi Zero W this takes minutes, and the readings
#    must keep coming meanwhile.
_os_security_updates() {
    local lowprio="nice -n 19 ionice -c3"
    export DEBIAN_FRONTEND=noninteractive
    $lowprio dpkg --configure -a || warn "dpkg --configure -a failed"
    if ! $lowprio apt-get -o DPkg::Lock::Timeout=300 update -qq; then
        warn "apt-get update failed — OS security updates skipped this time"
        return 0
    fi
    if ! command -v unattended-upgrade >/dev/null 2>&1; then
        $lowprio apt-get -o DPkg::Lock::Timeout=300 install -y -qq unattended-upgrades \
            || { warn "could not install unattended-upgrades — OS security updates skipped"; return 0; }
    fi
    if $lowprio unattended-upgrade -v; then
        ok "OS security updates applied"
    else
        warn "unattended-upgrade failed — see its log; the next OTA tries again"
    fi
    if [ -f /var/run/reboot-required ]; then
        ok "a reboot is required — unattended-upgrades schedules it (Automatic-Reboot-Time)"
    fi
    return 0
}

if [[ "${MODE:-}" == "--update" ]]; then
    mkdir -p "$BACKUP_ROOT" "$(dirname "$BACKUP_MANIFEST")"
    : > "$BACKUP_MANIFEST"   # fresh manifest for this run — see install_*_with_backup()
fi

# ── 0. Pre-flight ──────────────────────────────────────────────────────────────
step "0 / Pre-flight"
[[ $EUID -eq 0 ]] \
    || die "Must run as root.  Try:  sudo bash $0"
id -u "$ADMIN_USER" >/dev/null 2>&1 \
    || die "User '${ADMIN_USER}' not found.  Set ADMIN_USER=<name> and re-run."
command -v nmcli   >/dev/null 2>&1 || die "nmcli not found — is NetworkManager installed?"
command -v python3 >/dev/null 2>&1 || die "python3 not found."
ok "Root, user='${ADMIN_USER}', home='${ADMIN_HOME}'"

# ── 1. Hostname ────────────────────────────────────────────────────────────────
if [[ "$MODE" == "setup" ]]; then
    step "1 / Hostname"
    # Fetch set_hostname.sh just before it's needed — skip in update mode.
    _RAW_BASE="$(echo "$REPO_URL" | sed 's|github\.com|raw.githubusercontent.com|; s|\.git$||')"
    _SET_HN_TMP="/tmp/schoolair-set_hostname.sh"
    curl -fsSL "${_RAW_BASE}/${REPO_BRANCH}/set_hostname.sh" \
        -o "$_SET_HN_TMP" \
        || die "Cannot fetch set_hostname.sh from GitHub — check connectivity."
    chmod +x "$_SET_HN_TMP"
    ok "set_hostname.sh fetched from GitHub"
    CURRENT_HN=$(hostname)
    # Already named: schoolair-YYMDD-XXXX (before 2.3.41) or schoolair-<sticker ID>.
    # A sticker ID may start with a letter, so both forms are checked.
    if [[ "$CURRENT_HN" == schoolair-[0-9]* || "$CURRENT_HN" =~ ^schoolair-[0-9a-hjkmnp-tv-z]{5}$ ]]; then
        ok "Hostname already set: ${CURRENT_HN}  (not regenerated)"
        _HN_FILE=$(cat /etc/hostname 2>/dev/null | tr -d '[:space:]')
        if [ "$_HN_FILE" != "$CURRENT_HN" ]; then
            bash "$_SET_HN_TMP" "$CURRENT_HN" > /dev/null
            ok "Hostname locations synced to ${CURRENT_HN}"
        fi
    else
        NEW_HN=$(bash "$_SET_HN_TMP")
        ok "Hostname set to ${NEW_HN}"
    fi
else
    skip "1 / Hostname  (update mode — hostname already set)"
fi

# ── 2. System packages ─────────────────────────────────────────────────────────
if [[ "$MODE" == "setup" ]]; then
    step "2 / System packages"
    # A Pi has no clock battery: until it syncs, its clock can be weeks behind,
    # and apt then rejects the package lists' signatures ("not live until"),
    # keeps the image's old lists, and fails to fetch versions since replaced
    # (seen on a converted Trixie card, 2026-11-24). Wait for the clock; if the
    # network blocks NTP, take the time from an HTTPS server's Date header.
    _synced() { [[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" == yes ]]; }
    for _i in $(seq 1 30); do _synced && break; sleep 2; done
    if _synced; then
        ok "Clock synchronised: $(date -u '+%F %T') UTC"
    else
        _http_date=$(curl -fsSI --max-time 10 https://deb.debian.org 2>/dev/null | tr -d '\r' | sed -n 's/^[Dd]ate: //p' | head -1)
        if [[ -n "$_http_date" ]] && date -s "$_http_date" >/dev/null 2>&1; then
            ok "Clock set from the web (NTP not synchronised yet): $(date -u '+%F %T') UTC"
        else
            warn "Clock not synchronised: package lists may be rejected"
        fi
    fi
    # Stale lists make the install fail later with 404s: fail here instead, clearly.
    _apt_out=$(apt-get update 2>&1) || true
    if grep -qE '^(W|E): .*(signature|InRelease|Release file)' <<<"$_apt_out"; then
        echo "$_apt_out" | grep -E '^(W|E):' >&2
        die "apt-get update could not refresh the package lists (see above): check the clock and the network, then run the setup again"
    fi
    DEBIAN_FRONTEND=noninteractive apt-get install -y \
        git python3-pip python3-venv i2c-tools nginx avahi-daemon gcc make unattended-upgrades bluez
    ok "git python3-pip python3-venv i2c-tools nginx avahi-daemon gcc make unattended-upgrades bluez"

    systemctl disable nginx 2>/dev/null || true
    systemctl stop    nginx 2>/dev/null || true
else
    skip "2 / System packages  (update mode — already installed)"
fi

# ── 2b. SD card longevity ─────────────────────────────────────────────────────
# Runs in both setup and update mode — changes are idempotent.
step "2b / SD card longevity"

# journald persistent, capped. Until 2.3.21 the journal lived in RAM only
# (Storage=volatile) to spare the SD card, which meant the boot before a
# reboot could never be read: twice in two days (2026-09-30, 2026-10-02) a
# reboot's cause was lost. Martin, 2026-10-02: keep logs on the card on all
# units. The cost is bounded: a 64 MB ring, flushed once a minute, rate
# limited; the app's own chatter is already low (no per-sample log lines).
# `journalctl --list-boots` then shows previous boots and `journalctl -b -1`
# reads the last one.
# Named 90-…: Raspberry Pi OS ships /usr/lib/systemd/journald.conf.d/
# 40-rpi-volatile-storage.conf (Storage=volatile), and drop-ins apply in name
# order across both directories, so 00-schoolair.conf lost to it (found on the
# bench after 2.3.21: /var/log/journal stayed empty).
mkdir -p /etc/systemd/journald.conf.d /var/log/journal
JOURNALD_CHANGED=0
if [[ -e /etc/systemd/journald.conf.d/00-schoolair.conf ]]; then
    rm -f /etc/systemd/journald.conf.d/00-schoolair.conf
    JOURNALD_CHANGED=1
fi
cat > /etc/systemd/journald.conf.d/90-schoolair.conf.new << 'EOF'
[Journal]
Storage=persistent
SystemMaxUse=64M
SystemMaxFileSize=8M
RuntimeMaxUse=32M
SyncIntervalSec=1min
RateLimitIntervalSec=30s
RateLimitBurst=1000
EOF
# Ownership and ACLs journald expects on /var/log/journal (the admin user keeps
# read access through the systemd-journal group this grants).
systemd-tmpfiles --create --prefix /var/log/journal 2>/dev/null || true
if cmp -s /etc/systemd/journald.conf.d/90-schoolair.conf.new /etc/systemd/journald.conf.d/90-schoolair.conf; then
    rm -f /etc/systemd/journald.conf.d/90-schoolair.conf.new
else
    mv /etc/systemd/journald.conf.d/90-schoolair.conf.new /etc/systemd/journald.conf.d/90-schoolair.conf
    JOURNALD_CHANGED=1
fi
# Restart journald only when its settings changed. A restart on every update
# cut the running flower service off from the journal: after the restarts at
# 01:26 and 02:30 on 2026-11-27 (bench .242) its log lines stopped being kept
# until the flower itself restarted (flower-agent). So when a restart is
# needed, the long-running services that log to the journal restart after it.
if [[ "$JOURNALD_CHANGED" == 1 ]]; then
    systemctl restart systemd-journald 2>/dev/null || true
    JOURNALD_RESTARTED=1
fi
# A restart alone keeps writing to /run: journald moves to /var/log/journal only
# when asked to flush, which systemd-journal-flush.service does at boot. Without
# this a unit stayed RAM-only from the update until its next reboot (seen on a
# unit updated to 2.3.22) — the reboot whose cause these logs are for.
journalctl --flush 2>/dev/null || true
ok "journald: persistent on the card, 64 MB cap, synced every minute"

# Disable swap — Pi Zero 512 MB is sufficient; SD swap is the #1 card killer
systemctl disable dphys-swapfile 2>/dev/null || true
systemctl stop    dphys-swapfile 2>/dev/null || true
dphys-swapfile swapoff           2>/dev/null || true
ok "swap: disabled"

# No automatic apt runs: security updates ship through OTA instead (step 15d
# runs unattended-upgrade by hand). The daily `apt update` (+ unattended-upgrades)
# was the biggest routine SD writer, and a power cut mid-dpkg (schools unplug
# things) can leave the OS unbootable.
# 20auto-upgrades "0" makes apt.systemd.daily a no-op even if a timer fires;
# the timers are stopped BEFORE masking, as for e2scrub below. Only the timers
# are stopped, never apt-daily-upgrade.service itself: that could interrupt a
# dpkg run in progress. unattended-upgrades.service (existing devices) is only
# disabled, taking effect from the next boot.
cat > /etc/apt/apt.conf.d/20auto-upgrades << 'EOF'
APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Unattended-Upgrade "0";
EOF
systemctl stop apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true
systemctl mask apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true
systemctl reset-failed apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true
systemctl disable unattended-upgrades.service 2>/dev/null || true
ok "automatic apt runs: disabled (security updates via OTA)"

# What OTA's step 15d may install: security + the Raspberry Pi repos (kernel and
# firmware come from there), as before. MinimalSteps: upgrade in small batches,
# so a power cut mid-upgrade leaves at most one batch half-done.
cat > /etc/apt/apt.conf.d/50unattended-upgrades << 'EOF'
Unattended-Upgrade::Origins-Pattern {
    "origin=Debian,codename=${distro_codename},label=Debian-Security";
    "origin=Raspbian,codename=${distro_codename},label=Raspbian";
    "origin=Raspberry Pi Foundation,codename=${distro_codename},label=Raspberry Pi Foundation";
};
Unattended-Upgrade::Package-Blacklist {};
Unattended-Upgrade::MinimalSteps "true";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "03:00";
EOF
ok "unattended-upgrades: security origins, minimal steps, reboot at 03:00 if needed"

# ── 2c. Bluetooth: Low Energy only ────────────────────────────────────────────
# Runs in both setup and update mode. Registration is BLE only, and with Classic
# (BR/EDR) on as well, a computer running BlueZ (Chromium/Chrome on Linux) saw
# the unit as dual-mode and tried a Classic connection, which the unit never
# answers: the registration page hung on "connecting" (found 2026-11-16; phones
# connect over LE and were unaffected). In LE-only mode the advertisement says
# "BR/EDR not supported". Restarting bluetoothd drops a phone that is connected
# right now, so only when the setting changes; schoolair-ble restarts by itself.
step "2c / Bluetooth: Low Energy only"
BT_CONF=/etc/bluetooth/main.conf
if [ -f "$BT_CONF" ]; then
    if grep -qE '^ControllerMode *= *le$' "$BT_CONF"; then
        ok "bluetoothd already in LE-only mode"
    else
        if grep -qE '^#? *ControllerMode *=' "$BT_CONF"; then
            sed -i -E 's/^#? *ControllerMode *=.*/ControllerMode = le/' "$BT_CONF"
        else
            sed -i '0,/^\[General\]/s//[General]\nControllerMode = le/' "$BT_CONF"
        fi
        systemctl try-restart bluetooth.service 2>/dev/null || true
        ok "bluetoothd: LE only (ControllerMode = le)"
    fi
else
    warn "${BT_CONF} not found — Bluetooth left as it is"
fi

# ── 3. Clone / update SchoolAir app ───────────────────────────────────────────
step "3 / Clone SchoolAir app  →  ${SCHOOLAIR_DIR}"
rm -rf "$REPO_DIR"
git clone --depth 1 --branch "$REPO_BRANCH" "$REPO_URL" "$REPO_DIR" \
    || die "git clone failed — check connectivity and repo URL."
ok "Cloned from ${REPO_URL}"

mkdir -p "$SCHOOLAIR_DIR"
_PRE_UPDATE_VERSION=""
[ -f "${SCHOOLAIR_DIR}/jobs/ingest.py" ] \
    && _PRE_UPDATE_VERSION="$(grep -m1 '^VERSION' "${SCHOOLAIR_DIR}/jobs/ingest.py" | sed -nE 's/.*"([^"]+)".*/\1/p')"
# Device-local state that lives in the app directory but is also tracked in the
# repo as a default: config/settings.json (this device's upload offset
# drain_jitter_seconds, ntp_clock_corrected, the server-pushed active window).
# Copying the repo over it on every update drew a fresh random upload offset
# (undoing the stagger across devices), dropped ntp_clock_corrected, and put
# the window back to the repo default until the server sent it again. It is
# kept like .env. (criteria.json, the old server's alert thresholds, is no
# longer used since 2.3.38.) install_dir_with_backup's backup still holds them, so a
# rollback restores them too; a fresh install gets the repo defaults.
DEVICE_CONFIG_KEEP="$(mktemp -d)"
for f in settings.json; do
    if [ -f "${SCHOOLAIR_DIR}/config/${f}" ]; then
        cp -p "${SCHOOLAIR_DIR}/config/${f}" "${DEVICE_CONFIG_KEEP}/${f}"
    fi
done
if [ -f "${SCHOOLAIR_DIR}/.env" ]; then
    cp "${SCHOOLAIR_DIR}/.env" /tmp/schoolair-env.bak
    install_dir_with_backup "$REPO_DIR" "$SCHOOLAIR_DIR"
    mv /tmp/schoolair-env.bak "${SCHOOLAIR_DIR}/.env"
    ok "App deployed  (existing .env preserved)"
else
    install_dir_with_backup "$REPO_DIR" "$SCHOOLAIR_DIR"
    cp "${SCHOOLAIR_DIR}/.env.example" "${SCHOOLAIR_DIR}/.env"
    ok "App deployed + .env created from .env.example"
fi
for f in settings.json; do
    if [ -f "${DEVICE_CONFIG_KEEP}/${f}" ]; then
        mv "${DEVICE_CONFIG_KEEP}/${f}" "${SCHOOLAIR_DIR}/config/${f}"
        ok "config/${f} kept (device's own copy)"
    fi
done
rm -rf "$DEVICE_CONFIG_KEEP"
# extensions/ (smart LED, sound commands) are installed by hand from the repo,
# never by setup: they don't belong in the app directory, or in a card image.
rm -rf "${SCHOOLAIR_DIR}/extensions"
chown -R "${ADMIN_USER}:${ADMIN_USER}" "$SCHOOLAIR_DIR"
rm -rf "$REPO_DIR"

# Don't rely on git-tracked file modes surviving — explicitly re-assert the
# executable bit on scripts systemd invokes directly. netwatch.sh was once
# committed non-executable and every OTA silently reproduced the crash-loop
# until this was added.
chmod +x "${WIZARD_DIR}/launcher.sh" "${WIZARD_DIR}/netwatch.sh" "${SCHOOLAIR_DIR}/detect_flower.sh" \
    "${SCHOOLAIR_DIR}/detect_unit_type.sh" 2>/dev/null || true

# ── 4. Python dependencies ─────────────────────────────────────────────────────
step "4 / Python dependencies"
pip3 install --quiet --break-system-packages --root-user-action=ignore \
    "microdot>=2.0.0" simple-websocket httpx python-dotenv questionary netifaces dbus-next
python3 -c "import microdot" 2>/dev/null \
    || die "microdot failed to import after install."
# Bluetooth registration (schoolair-ble.service) only; the hotspot wizard works without it.
python3 -c "import dbus_next" 2>/dev/null \
    || warn "dbus-next failed to import — Bluetooth registration will not start."
ok "microdot, simple-websocket, httpx, python-dotenv, questionary, netifaces, dbus-next installed"

# The telemetry service runs from its own venv (deploy/schoolair.service:
# ExecStart=.venv/bin/python), with the versions pinned in requirements.txt;
# the wizard and the helper scripts use the system python above. Nothing used
# to create the venv: on a fresh install schoolair.service failed at every
# start. An update keeps the venv (install_dir_with_backup only adds files)
# and installs whatever requirements.txt added; there a failed pip is only a
# warning, since the post-restart health check rolls back an app that can't
# start.
VENV="${SCHOOLAIR_DIR}/.venv"
if [ ! -x "${VENV}/bin/python" ]; then
    sudo -u "$ADMIN_USER" python3 -m venv "$VENV" || die "could not create ${VENV}"
    ok "venv created  →  ${VENV}"
fi
if sudo -u "$ADMIN_USER" "${VENV}/bin/pip" install --quiet --disable-pip-version-check \
        -r "${SCHOOLAIR_DIR}/requirements.txt"; then
    ok "venv: requirements.txt installed"
elif [[ "$MODE" == "setup" ]]; then
    die "pip install -r requirements.txt into ${VENV} failed — see above."
else
    warn "pip install -r requirements.txt into ${VENV} failed — keeping the venv as it is"
fi

# ── 5. Device utility scripts ─────────────────────────────────────────────────
step "5 / Device utility scripts  →  ${ADMIN_HOME}/"
for _f in first_boot.sh grow_root.sh set_hostname.sh version_check.py add_wifi.sh schoolair_rollback.sh; do
    if [ -f "${SCHOOLAIR_DIR}/${_f}" ]; then
        install_with_backup "${SCHOOLAIR_DIR}/${_f}" "${ADMIN_HOME}/${_f}"
        chmod +x "${ADMIN_HOME}/${_f}"
        chown "${ADMIN_USER}:${ADMIN_USER}" "${ADMIN_HOME}/${_f}"
        ok "${_f}  →  ${ADMIN_HOME}/"
    else
        warn "${_f} not found in app dir — skipped"
    fi
done
ln -sf "${ADMIN_HOME}/version_check.py" /usr/local/bin/schoolair
ok "schoolair command  →  /usr/local/bin/schoolair"

if [ -f "${SCHOOLAIR_DIR}/schoolair-update" ]; then
    install_with_backup "${SCHOOLAIR_DIR}/schoolair-update" /usr/local/bin/schoolair-update
    chmod 755 /usr/local/bin/schoolair-update
    # Dev-channel self-update (a no-op on stable units; see the script's header).
    install_with_backup "${SCHOOLAIR_DIR}/schoolair-dev-update" /usr/local/bin/schoolair-dev-update
    chmod 755 /usr/local/bin/schoolair-dev-update
    chown root:root /usr/local/bin/schoolair-update
    ok "schoolair-update  →  /usr/local/bin/  (OTA entry point, root-owned)"
else
    warn "schoolair-update not found in app dir — OTA updates unavailable"
fi
# Hardware re-check on request (by hand or from the server; see its header).
install_with_backup "${SCHOOLAIR_DIR}/schoolair-redetect" /usr/local/bin/schoolair-redetect
chmod 755 /usr/local/bin/schoolair-redetect
chown root:root /usr/local/bin/schoolair-redetect
ok "schoolair-redetect  →  /usr/local/bin/  (root-owned)"
# Bluetooth registration on request (by hand or from the server; see its header).
install_with_backup "${SCHOOLAIR_DIR}/schoolair-bluetooth" /usr/local/bin/schoolair-bluetooth
chmod 755 /usr/local/bin/schoolair-bluetooth
chown root:root /usr/local/bin/schoolair-bluetooth
ok "schoolair-bluetooth  →  /usr/local/bin/  (root-owned)"
# Remote access for staff (see its header).
install_with_backup "${SCHOOLAIR_DIR}/schoolair-remote" /usr/local/bin/schoolair-remote
chmod 755 /usr/local/bin/schoolair-remote
chown root:root /usr/local/bin/schoolair-remote
ok "schoolair-remote  →  /usr/local/bin/  (root-owned)"

# ── 6. Registration wizard TLS certificate ────────────────────────────────────
step "6 / Registration wizard TLS certificate"
if [ ! -f "${WIZARD_DIR}/cert.pem" ] || [ ! -f "${WIZARD_DIR}/key.pem" ]; then
    openssl req -x509 -newkey rsa:2048 \
        -keyout "${WIZARD_DIR}/key.pem" \
        -out    "${WIZARD_DIR}/cert.pem" \
        -days 3650 -nodes \
        -subj "/CN=schoolair-setup" \
        2>/dev/null
    chmod 640 "${WIZARD_DIR}/key.pem"
    chown "${ADMIN_USER}:${ADMIN_USER}" "${WIZARD_DIR}/cert.pem" "${WIZARD_DIR}/key.pem"
    ok "TLS certificate generated (self-signed, 10 yr)"
else
    skip "TLS certificate already present — not regenerated"
fi

# ── 7. Build sen6x binaries ────────────────────────────────────────────────────
step "7 / Build sen6x binaries"
MAKEFILE="${SCHOOLAIR_DIR}/i2c/sen6x/Makefile.daemon"
if [ ! -f "$MAKEFILE" ]; then
    skip "i2c/sen6x/Makefile.daemon not found in app"
else
    systemctl stop sen6x 2>/dev/null || true
    if make -C "${SCHOOLAIR_DIR}/i2c/sen6x" -f Makefile.daemon; then
        mkdir -p "${I2C_DIR}/sen6x"
        install_with_backup "${SCHOOLAIR_DIR}/i2c/sen6x/sen6x_d"   "${I2C_DIR}/sen6x/sen6x_d"
        install_with_backup "${SCHOOLAIR_DIR}/i2c/sen6x/sen6x_read" "${I2C_DIR}/sen6x/sen6x_read"
        chmod +x "${I2C_DIR}/sen6x/sen6x_d" "${I2C_DIR}/sen6x/sen6x_read"
        chown -R "${ADMIN_USER}:${ADMIN_USER}" "$I2C_DIR"
        ok "sen6x binaries compiled  →  ${I2C_DIR}/sen6x/"
    else
        warn "sen6x make failed — check gcc output above (non-fatal)"
    fi
fi

# Indoor or outdoor? Everything indoor-only (pigpiod, the status LED, the
# flower) hangs off /etc/schoolair-unit-type. first_boot.sh writes it on a
# golden-image clone's first boot; a fresh install writes it in step 8, right
# after I2C is turned on. A unit first set up with older firmware has neither,
# so an update detects it too (I2C is on since setup, and step 7 has stopped
# sen6x, so the bus is free). Never overwrites a type that is already known.
ensure_unit_type() {
    if [ -s /etc/schoolair-unit-type ]; then
        ok "Unit type already known: $(cat /etc/schoolair-unit-type)"
    elif KEEP_CMDLINE="$([[ "$MODE" == "--update" ]] && echo 1 || echo 0)" \
         bash "${SCHOOLAIR_DIR}/detect_unit_type.sh"; then
        ok "Unit type: $(cat /etc/schoolair-unit-type)"
    else
        warn "Sensor not identified — unit type unknown (indoor-only parts are skipped; re-run with the sensor connected)"
    fi
}

if [[ "$MODE" == "setup" ]]; then

# ── 8. I2C + baudrate ────────────────────────────────────────────────────────
step "8 / I2C enable + baudrate"
raspi-config nonint do_i2c 0
ok "I2C enabled (takes effect after reboot)"

# do_i2c above also turns I2C on right away, so the sensor can be probed now.
ensure_unit_type

if   [ -f /boot/firmware/config.txt ]; then CFG=/boot/firmware/config.txt
elif [ -f /boot/config.txt ];           then CFG=/boot/config.txt
else die "Cannot find config.txt — is this a Raspberry Pi?"; fi
ok "config.txt → ${CFG}"

sed -i '/dtparam=i2c_arm_baudrate/d' "$CFG"
echo "dtparam=i2c_arm_baudrate=100000" >> "$CFG"
ok "I2C baudrate → 100 kHz"

# ── 9. NM hotspot ────────────────────────────────────────────────────────────
step "9 / NetworkManager hotspot  (${AP_SSID})"
if nmcli con show "$AP_CONN" &>/dev/null; then
    nmcli con delete "$AP_CONN" >/dev/null
fi
nmcli con add           \
    type wifi           \
    ifname "$AP_IFACE"  \
    con-name "$AP_CONN" \
    wifi.mode ap        \
    ssid "$AP_SSID"     \
    ipv4.method shared  \
    ipv4.addresses "${AP_IP}/24" \
    connection.autoconnect no   \
    >/dev/null
ok "Open hotspot on ${AP_IP}  (autoconnect disabled — launcher controls it)"

# ── 10. Captive-portal DNS ────────────────────────────────────────────────────
step "10 / Captive-portal DNS hijacking"
mkdir -p /etc/NetworkManager/dnsmasq-shared.d
cat > /etc/NetworkManager/dnsmasq-shared.d/schoolair-captive.conf << EOF
address=/#/${AP_IP}
address=/schoolair-register.local/${AP_IP}
address=/schoolair.local/${AP_IP}
address=/regiwiz.local/${AP_IP}
address=/schoolair/${AP_IP}
address=/regiwiz/${AP_IP}
EOF
systemctl reload NetworkManager 2>/dev/null || systemctl restart NetworkManager
ok "Captive-portal DNS config written"

# ── 11. Avahi ─────────────────────────────────────────────────────────────────
step "11 / Avahi  →  schoolair.local + regiwiz.local"
mkdir -p /etc/avahi/services

# Default device service — uses the device's own hostname (schoolair-XXXX.local)
cat > /etc/avahi/services/schoolair.service << 'EOF'
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name>SchoolAir Device</name>
  <service><type>_http._tcp</type><port>80</port></service>
</service-group>
EOF

# Friendly aliases — schoolair.local → dashboard, regiwiz.local → wizard.
# Avahi publishes an A record for each host-name so browsers can reach the
# device without knowing its unique hostname.  On a multi-device network,
# Avahi resolves conflicts by appending -2, -3, etc.
cat > /etc/avahi/services/schoolair-aliases.service << 'EOF'
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name>SchoolAir (schoolair.local)</name>
  <host-name>schoolair.local</host-name>
  <service><type>_http._tcp</type><port>80</port></service>
</service-group>
EOF

cat > /etc/avahi/services/regiwiz-alias.service << 'EOF'
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name>SchoolAir Wizard (regiwiz.local)</name>
  <host-name>regiwiz.local</host-name>
  <service><type>_http._tcp</type><port>80</port></service>
</service-group>
EOF

systemctl enable --quiet avahi-daemon
systemctl restart avahi-daemon
ok "Avahi configured (schoolair.local + regiwiz.local)"

# ── 12. dhcpcd (Bullseye only) ────────────────────────────────────────────────
# Only where dhcpcd actually runs: Bookworm and later ship /etc/dhcpcd.conf
# (dhcpcd-base) without the service.
if [ -f /etc/dhcpcd.conf ] && systemctl is-enabled --quiet dhcpcd 2>/dev/null; then
    step "12 / dhcpcd conflict prevention  (Bullseye)"
    if grep -q "denyinterfaces ${AP_IFACE}" /etc/dhcpcd.conf; then
        ok "Already configured"
    else
        printf '\n# SchoolAir — NetworkManager manages %s\ndenyinterfaces %s\n' \
            "$AP_IFACE" "$AP_IFACE" >> /etc/dhcpcd.conf
        ok "Added denyinterfaces ${AP_IFACE}"
    fi
fi

else
    skip "8–12 / I2C + networking config  (update mode — unchanged since setup)"
    ensure_unit_type
fi

# ── 13. nginx ─────────────────────────────────────────────────────────────────
step "13 / nginx  (configured, disabled until registration)"
# nginx proxies port 80 (HTTP) and port 443 (HTTPS, self-signed cert) to
# telemetry :8080. Stays disabled here — wizard.py enables it on registration.
# Port 443 uses the same self-signed cert generated for the wizard in step 6.
# Browsers that auto-upgrade to https:// get a clickable cert warning rather
# than a hard SSL_ERROR_RX_RECORD_TOO_LONG failure.
CERT_FILE="${SCHOOLAIR_DIR}/registration_wizard/cert.pem"
KEY_FILE="${SCHOOLAIR_DIR}/registration_wizard/key.pem"
cat > /etc/nginx/sites-available/default << NGINXEOF
# access_log off: a line on the SD card per dashboard request — nobody reads it.
server {
    listen 80;
    server_name _;
    access_log off;
    location / {
        proxy_pass http://127.0.0.1:${TELEMETRY_PORT};
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_read_timeout 300s;
    }
}
server {
    listen 443 ssl;
    server_name _;
    access_log off;
    ssl_certificate     ${CERT_FILE};
    ssl_certificate_key ${KEY_FILE};
    location / {
        proxy_pass http://127.0.0.1:${TELEMETRY_PORT};
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_read_timeout 300s;
    }
}
NGINXEOF
ln -sf /etc/nginx/sites-available/default /etc/nginx/sites-enabled/default
systemctl disable nginx 2>/dev/null || true
systemctl stop    nginx 2>/dev/null || true
ok "nginx config written  (proxies to :${TELEMETRY_PORT}, service disabled)"

# ── 14. Sudoers rule ──────────────────────────────────────────────────────────
step "14 / Sudoers rule for telemetry → wizard / OTA update"
SUDOERS_FILE="/etc/sudoers.d/schoolair-wizard"
cat > "$SUDOERS_FILE" << EOF
# Allow the telemetry server (runs as ${ADMIN_USER}) to start the wizard service
${ADMIN_USER} ALL=(ALL) NOPASSWD: /usr/bin/systemctl start schoolair-wizard
# Allow the telemetry server to trigger an OTA update (fixed, root-owned script)
${ADMIN_USER} ALL=(ALL) NOPASSWD: /usr/local/bin/schoolair-update
# Allow it to re-check the fitted hardware when the server asks (fixed, root-owned script)
${ADMIN_USER} ALL=(ALL) NOPASSWD: /usr/local/bin/schoolair-redetect
# Allow it to open Bluetooth registration when the server asks (fixed, root-owned script)
${ADMIN_USER} ALL=(ALL) NOPASSWD: /usr/local/bin/schoolair-bluetooth
# Allow it to report and join remote access (fixed, root-owned script)
${ADMIN_USER} ALL=(ALL) NOPASSWD: /usr/local/bin/schoolair-remote
EOF
chmod 440 "$SUDOERS_FILE"
ok "sudoers: ${ADMIN_USER} may start schoolair-wizard / run schoolair-update without password"

# ── 15. systemd services ──────────────────────────────────────────────────────
step "15 / systemd services"
DEPLOY_DIR="${SCHOOLAIR_DIR}/deploy"

for svc in sen6x.service schoolair.service schoolair-wizard.service schoolair-ble.service schoolair-launcher.service schoolair-netwatch.service schoolair-pigpio-setup.service schoolair-detect-hardware.service schoolair-hardware-check.service schoolair-led.service schoolair-update-watchdog.service schoolair-update-watchdog.timer schoolair-dev-update.service schoolair-dev-update.timer schoolair-nightly-update.service schoolair-nightly-update.timer schoolair-mqtt.service schoolair-pigpio-watch.service; do
    if [ -f "${DEPLOY_DIR}/${svc}" ]; then
        install_with_backup "${DEPLOY_DIR}/${svc}" "/etc/systemd/system/${svc}"
        ok "${svc} installed"
    else
        warn "${svc} not found in deploy/ — skipped"
    fi
done

# pigpiod (indoor units) must start at the very beginning of boot so the
# status LED can light early — see the header of deploy/pigpiod-early.conf.
# Harmless on outdoor units, where pigpiod doesn't exist.
# Remember whether the drop-in actually changed: only then does the update
# below need to restart pigpiod (see there).
PIGPIOD_CONF_CHANGED=0
if [ -f "${DEPLOY_DIR}/pigpiod-early.conf" ]; then
    mkdir -p /etc/systemd/system/pigpiod.service.d
    if ! cmp -s "${DEPLOY_DIR}/pigpiod-early.conf" /etc/systemd/system/pigpiod.service.d/schoolair-early.conf; then
        PIGPIOD_CONF_CHANGED=1
    fi
    install_with_backup "${DEPLOY_DIR}/pigpiod-early.conf" /etc/systemd/system/pigpiod.service.d/schoolair-early.conf
    ok "pigpiod early-start drop-in installed"
fi

# ── Wilting flower (indoor units) ─────────────────────────────────────────────
# The flower's motor control is developed in SchoolAir/Flower-End-node (private)
# and bundled here at release time by scripts/vendor_flower.sh: flower/ holds
# the files a unit needs at one pinned commit, recorded in flower/SOURCE. So
# installing it needs no network and no GitHub access. It is installed on every
# indoor unit (a few tens of KB), so a golden image carries it; the drop-in
# deploy/schoolair-flower-fitted.conf lets it run only where detect_flower.sh
# found the flower's driver board and pigpiod is installed. On an update the
# check catches a newly fitted flower; one already running keeps its pins and
# its marker (a removed flower is caught at the next boot, or by
# schoolair-redetect). Everything it replaces goes
# through install_with_backup, so an OTA rollback restores the previous flower
# too.
FLOWER_CHANGED=0
FLOWER_DIR="${ADMIN_HOME}/flower"
FLOWER_SRC="${SCHOOLAIR_DIR}/flower"
FLOWER_REF="$(sed -n 's/^commit //p' "${FLOWER_SRC}/SOURCE" 2>/dev/null)"
if grep -qs indoor /etc/schoolair-unit-type && [ -n "$FLOWER_REF" ]; then
    bash "${SCHOOLAIR_DIR}/detect_flower.sh" || true
    if [ "$(cat "${FLOWER_DIR}/.installed-ref" 2>/dev/null)" = "$FLOWER_REF" ]; then
        ok "Wilting flower ${FLOWER_REF:0:7} already installed"
    else
        mkdir -p "$FLOWER_DIR"
        for f in flower_service.py step.py; do
            install_with_backup "${FLOWER_SRC}/${f}" "${FLOWER_DIR}/${f}"
            chmod 755 "${FLOWER_DIR}/${f}"
        done
        # calibration.json holds this unit's position and any measured
        # positions: only ever created, never replaced.
        if [ ! -f "${FLOWER_DIR}/calibration.json" ]; then
            install_with_backup "${FLOWER_SRC}/calibration.example.json" "${FLOWER_DIR}/calibration.json"
        fi
        FLOWER_REF_TMP="$(mktemp)"
        echo "$FLOWER_REF" > "$FLOWER_REF_TMP"
        install_with_backup "$FLOWER_REF_TMP" "${FLOWER_DIR}/.installed-ref"
        rm -f "$FLOWER_REF_TMP"
        chown -R "${ADMIN_USER}:${ADMIN_USER}" "$FLOWER_DIR"
        install_with_backup "${FLOWER_SRC}/schoolair-flower.service" /etc/systemd/system/schoolair-flower.service
        FLOWER_CHANGED=1
        ok "Wilting flower ${FLOWER_REF:0:7} installed  →  ${FLOWER_DIR}"
    fi
    mkdir -p /etc/systemd/system/schoolair-flower.service.d
    install_with_backup "${DEPLOY_DIR}/schoolair-flower-fitted.conf" /etc/systemd/system/schoolair-flower.service.d/schoolair-flower-fitted.conf
fi

# An earlier revision drove GPIO24 high from firmware start via config.txt.
# That is full brightness (a plain GPIO cannot dim) and was far too bright;
# schoolair-led.service now lights the LED dimmed via pigs instead. Clean up
# the line where it was applied.
if [ -f /boot/firmware/config.txt ] && grep -q '^gpio=24=op,dh' /boot/firmware/config.txt; then
    sed -i -e '/^# SchoolAir status LED: on from firmware start/d' -e '/^gpio=24=op,dh/d' /boot/firmware/config.txt
    ok "config.txt: removed obsolete full-brightness LED line"
fi

# 2.3.42 put the smart LED in the firmware itself, on flower units; it is an
# extension now (extensions/smart-led, Martin 2026-12-05). Take back what that
# version added, unless the extension has been installed on purpose
# (/home/admin/smart-led).
if [ ! -d /home/admin/smart-led ]; then
    if [ -e /etc/systemd/system/schoolair-smart-led.service ]; then
        systemctl disable --now schoolair-smart-led.service 2>/dev/null || true
        rm -f /etc/systemd/system/schoolair-smart-led.service /etc/schoolair-smart-led
        systemctl daemon-reload
        ok "smart LED service from 2.3.42 removed (now an extension)"
    fi
    for f in /boot/firmware/config.txt /boot/config.txt; do
        if [ -f "$f" ] && grep -q '^# SchoolAir smart LED: ' "$f"; then
            sed -i -e '/^# SchoolAir smart LED: SPI on GPIO10$/,+1d' -e '/^# SchoolAir smart LED: steady SPI clock$/,+1d' "$f"
            ok "config.txt: smart LED lines from 2.3.42 removed (from the next boot)"
        fi
    done
fi

# Housekeeping jobs (apt, fstrim, ...) run right after boot on a Pi Zero W and
# fight the app for the single core — run them at idle priority. See
# deploy/lowprio.conf.
if [ -f "${DEPLOY_DIR}/lowprio.conf" ]; then
    for unit in apt-daily apt-daily-upgrade fstrim e2scrub_all e2scrub_reap man-db dpkg-db-backup logrotate; do
        mkdir -p "/etc/systemd/system/${unit}.service.d"
        install_with_backup "${DEPLOY_DIR}/lowprio.conf" "/etc/systemd/system/${unit}.service.d/schoolair-lowprio.conf"
    done
    ok "housekeeping units set to idle priority"
fi

# Boot is CPU-bound on a Pi Zero W: give the units that gate networking and the
# app a bigger CPU share so the device gets online (and the LED to "ok") sooner.
# See deploy/boot-priority.conf.
if [ -f "${DEPLOY_DIR}/boot-priority.conf" ]; then
    for unit in NetworkManager wpa_supplicant dbus schoolair schoolair-netwatch schoolair-launcher; do
        mkdir -p "/etc/systemd/system/${unit}.service.d"
        install_with_backup "${DEPLOY_DIR}/boot-priority.conf" "/etc/systemd/system/${unit}.service.d/schoolair-priority.conf"
    done
    ok "boot-critical units given higher CPU priority"
fi

# rpi-resize.service that was skipped at boot (ConditionFirstBoot unmet) never
# disables itself, and its Wants= pulls in fstrim.service: a full-card TRIM
# that stalls the SD card ~30s on EVERY boot (see first_boot.sh). Fix existing
# devices too. Only when it was really skipped — never on a genuine first boot.
if [ "$(systemctl show rpi-resize.service -p ConditionResult --value 2>/dev/null)" = "no" ]; then
    systemctl disable rpi-resize.service 2>/dev/null || true
    ok "rpi-resize.service disabled (skipped every boot, was triggering fstrim)"
fi
# Cards written from images up to image-20261207b never grew to fill the card
# (~3.4 GB root on a 16 GB card): grow_root.sh grows the partition and the
# filesystem online, in the background. On a card that fills itself it does nothing.
if [ -f "${ADMIN_HOME}/grow_root.sh" ]; then
    systemd-run --no-block --collect --unit=schoolair-grow-root /bin/bash "${ADMIN_HOME}/grow_root.sh" &>/dev/null \
        && ok "root partition check started (journalctl -u schoolair-grow-root)" \
        || warn "could not start grow_root.sh"
fi
# e2scrub_reap/e2scrub_all only do anything for LVM-backed ext4 (Pi OS has none),
# but e2scrub_reap keeps the SD card busy for ~20s right when networking starts.
# Stop them BEFORE masking: masking a running e2scrub_all.timer leaves it "failed"
# ("Unit to trigger vanished") at the next daemon-reload and the whole system
# "degraded" until reboot (found on a device after an OTA). `mask --now` does not
# avoid it — verified — only an explicit stop first does.
systemctl stop e2scrub_all.timer e2scrub_reap.service 2>/dev/null || true
systemctl mask e2scrub_reap.service e2scrub_all.timer 2>/dev/null || true
systemctl reset-failed e2scrub_all.timer e2scrub_reap.service 2>/dev/null || true

# cloud-init only ever did first-boot provisioning (Pi Imager's user/hostname/
# Wi-Fi/keyboard), all of which this device now handles itself
# (first_boot.sh / set_hostname.sh for the hostname, the wizard for Wi-Fi) and
# has long since persisted to disk. Left enabled it still re-runs its
# users_groups and keyboard modules on EVERY boot: ~35s of CPU on a Pi Zero W
# that delays networking and the whole app. Disabling is reversible
# (rm /etc/cloud/cloud-init.disabled).
if [ ! -e /etc/cloud/cloud-init.disabled ]; then
    mkdir -p /etc/cloud
    touch /etc/cloud/cloud-init.disabled
    ok "cloud-init disabled (saves ~35s per boot)"
fi

if [ -f "${DEPLOY_DIR}/schoolair-first-boot.service" ]; then
    install_with_backup "${DEPLOY_DIR}/schoolair-first-boot.service" /etc/systemd/system/schoolair-first-boot.service
    ok "schoolair-first-boot.service installed"
fi
if [ -f "${DEPLOY_DIR}/schoolair-card-config.service" ]; then
    install_with_backup "${DEPLOY_DIR}/schoolair-card-config.service" /etc/systemd/system/schoolair-card-config.service
    ok "schoolair-card-config.service installed"
fi
if [ -f "${DEPLOY_DIR}/schoolair-card-label.service" ]; then
    install_with_backup "${DEPLOY_DIR}/schoolair-card-label.service" /etc/systemd/system/schoolair-card-label.service
    ok "schoolair-card-label.service installed"
fi

systemctl daemon-reload
systemctl enable schoolair-launcher.service
systemctl enable schoolair-netwatch.service
systemctl enable schoolair.service
systemctl enable sen6x.service
systemctl enable schoolair-first-boot.service 2>/dev/null || true
systemctl enable schoolair-card-config.service 2>/dev/null || true
systemctl enable schoolair-card-label.service 2>/dev/null || true
# The MQTT feed (mqtt_publish.py). On everywhere unless the unit's .env says
# MQTT_ENABLED=0; the default in-house broker is only used where its name
# resolves to a private address (Can Picard's LAN), so elsewhere it just waits.
systemctl enable schoolair-mqtt.service 2>/dev/null || true
# The trap for the flower's mid-move aborts (pigpio_watch.py): logs who connects
# to pigpiod. Enabled everywhere, but it only starts where a flower is fitted.
systemctl enable schoolair-pigpio-watch.service 2>/dev/null || true
systemctl enable schoolair-pigpio-setup.service 2>/dev/null || true
systemctl enable schoolair-led.service 2>/dev/null || true
systemctl enable schoolair-detect-hardware.service 2>/dev/null || true
systemctl enable schoolair-hardware-check.service 2>/dev/null || true
# The hardware record (hardware_record.py) now, not only at the next boot. On an
# update the telemetry service is reading the sensor, and the check uses its
# latest reading rather than reading the bus a second time.
install -d -o "${ADMIN_USER}" -g "${ADMIN_USER}" /var/lib/schoolair
python3 "${SCHOOLAIR_DIR}/hardware_record.py" check && ok "Hardware record updated" || warn "Hardware record not updated (non-fatal)"
systemctl enable schoolair-update-watchdog.timer 2>/dev/null || true
# Enabled wherever it is installed; its drop-in decides whether it runs.
[ -f /etc/systemd/system/schoolair-flower.service ] && systemctl enable schoolair-flower.service 2>/dev/null || true
systemctl start  schoolair-update-watchdog.timer 2>/dev/null || true
# Hourly dev-branch check; the script exits at once on a stable unit.
systemctl enable schoolair-dev-update.timer 2>/dev/null || true
systemctl start  schoolair-dev-update.timer 2>/dev/null || true
# Stable flowers: the nightly look at main (nightly_update.py; it does nothing
# on dev-channel flowers, which have the hourly check above).
systemctl enable schoolair-nightly-update.timer 2>/dev/null || true
systemctl start  schoolair-nightly-update.timer 2>/dev/null || true
ok "Services enabled"

if [[ "$MODE" == "--update" ]]; then
    step "15b / Migrate .env + restart updated services"
    # Rewrite NEW_SERVER_URL if it still points to the old bare-IP endpoint.
    # The .env is preserved across OTA runs, so this is the only way to move
    # already-registered devices to the new domain without touching them manually.
    _ENV="${SCHOOLAIR_DIR}/.env"
    _OLD_URL="http://54.252.165.86:3000"
    _NEW_URL="https://dashboard.schoolair.org"
    if grep -qF "NEW_SERVER_URL=${_OLD_URL}" "$_ENV" 2>/dev/null; then
        sed -i "s|NEW_SERVER_URL=${_OLD_URL}|NEW_SERVER_URL=${_NEW_URL}|" "$_ENV"
        ok "NEW_SERVER_URL migrated → ${_NEW_URL}"
    else
        ok "NEW_SERVER_URL already up to date (no migration needed)"
    fi

    # The services the health check (15c) and the rollback watchdog hold this
    # update to. sen6x only where it was running before: without a working
    # sensor it can't start, and the update was rolled back on every such unit
    # (found on a sensorless bench unit, 2026-11-15).
    _WATCHED="schoolair.service schoolair-netwatch.service"
    systemctl is-active --quiet sen6x.service && _WATCHED="sen6x.service ${_WATCHED}"

    if systemctl is-active --quiet nginx; then systemctl restart nginx; fi
    # schoolair-led.service restarts FIRST, before schoolair.service — it
    # unconditionally resets the shared LED_STATE_FILE to "thinking" on its
    # own startup. schoolair.service's startup connectivity ping is what
    # resolves that back to "ok" moments later; if led restarted *after*
    # that ping already ran, it would silently stomp the fresh "ok" back
    # down to "thinking" with nothing left to re-resolve it until the next
    # scheduled read (up to READ_IDLE_SECONDS away). This way schoolair's
    # restart is always the one that gets the last word.
    #
    # schoolair-led.service is also brand new on any device updating from
    # before it existed — "systemctl enable" above only arms it for the
    # *next* boot, it does not start it now. restart (not start) also
    # correctly picks up new led_status.py code on devices where it was
    # already running.
    # pigpiod first, but only when its drop-in changed: its command-line
    # (deploy/pigpiod-early.conf, e.g. the 1us sample rate led_status.py relies
    # on) only takes effect on restart, and led_status.py reads the resolution
    # once at startup. Otherwise leave it running: restarting pigpiod also
    # restarts schoolair-flower (PartOf=pigpiod.service) and cuts any move in
    # progress, which loses the flower's position and costs a full re-home.
    # When it must restart, wait for a flower move to finish first
    # (wait_for_flower_move). Harmless if
    # pigpiod isn't installed (outdoor units). The LED goes dark for a moment.
    if [ "$PIGPIOD_CONF_CHANGED" = 1 ] && systemctl cat pigpiod.service &>/dev/null; then
        wait_for_flower_move
        systemctl restart pigpiod.service    || warn "pigpiod.service restart failed"
    fi
    systemctl restart schoolair-led.service      || warn "schoolair-led.service restart failed"
    systemctl restart sen6x.service           || warn "sen6x.service restart failed"
    systemctl restart schoolair.service       || warn "schoolair.service restart failed"
    # New mqtt_publish.py code or .env settings only take effect on restart.
    # Exits 0 at once on units where MQTT is turned off, so this is cheap there.
    systemctl restart schoolair-mqtt.service  || warn "schoolair-mqtt.service restart failed"
    # Never a pigpio client, so safe to restart mid-move; skipped on units without a flower.
    systemctl restart schoolair-pigpio-watch.service || warn "schoolair-pigpio-watch.service restart failed"
    # New flower code only takes effect on restart; same wait as for pigpiod.
    # restart, not try-restart: on the update that first installs the flower it
    # isn't running yet, and try-restart left it stopped until the next reboot.
    # Its drop-in's conditions still keep it off where no flower is fitted (an
    # unmet condition skips the start; it is not a failure).
    # Also after a journald restart (step 2b), or its log lines are not kept.
    # And a flower fitted but not running: a unit set up before its sensor was
    # fitted only learns here that it is indoor (ensure_unit_type), and
    # detect_flower.sh above has just found its flower.
    if [ "$FLOWER_CHANGED" = 1 ] || [ "${JOURNALD_RESTARTED:-0}" = 1 ] \
       || { [ -e /etc/schoolair-flower-fitted ] && ! systemctl is-active --quiet schoolair-flower.service; }; then
        wait_for_flower_move
        systemctl restart schoolair-flower.service || warn "schoolair-flower.service restart failed"
    fi
    # schoolair-netwatch.service is a long-running bash process — cp'ing a new
    # netwatch.sh to disk does NOT make its already-running interpreter pick up
    # the change; it keeps executing the old in-memory script until restarted.
    # This bit us for real: the netwatch/wizard race-condition fix landed on
    # disk via a previous OTA run but stayed inactive on any device that
    # didn't happen to reboot afterward, silently defeating the whole point
    # of shipping it as an update.
    systemctl restart schoolair-netwatch.service || warn "schoolair-netwatch.service restart failed"
    ok "Services restarted with updated code"

    # Active health check (adapted from deploy/canary_ota_test.sh's own
    # post-update verification) — don't wait for the watchdog's next tick,
    # let alone a real upload, to catch a service that won't even stay up.
    # A dead/crash-looped service is the single most common way an update
    # breaks, and this catches it in under a minute instead of up to 40.
    #
    # A single is-active snapshot is NOT enough on its own — proven for
    # real in a live-fire test: Type=simple marks a service "active" the
    # instant its process is spawned, even if that process crashes moments
    # later (e.g. partway through Python imports, before it ever reaches
    # the bug). A crash-looping service can land squarely in that "active"
    # window at the exact moment a single check happens to sample it. So:
    # capture each service's restart count as a baseline right after our
    # own explicit restart, then — after the is-active check passes —
    # look again later for whether it has restarted *again* since. Any
    # increase means a crash happened, regardless of what is-active says
    # right now.
    step "15c / Post-restart health check"
    _BASE_SEN6X="$(systemctl show sen6x.service              -p NRestarts --value 2>/dev/null || echo 0)"
    _BASE_SCHOOLAIR="$(systemctl show schoolair.service       -p NRestarts --value 2>/dev/null || echo 0)"
    _BASE_NETWATCH="$(systemctl show schoolair-netwatch.service -p NRestarts --value 2>/dev/null || echo 0)"

    sleep 20
    _UNHEALTHY=""
    for svc in $_WATCHED; do
        if ! systemctl is-active --quiet "$svc"; then
            _UNHEALTHY="${_UNHEALTHY} ${svc}(inactive)"
        fi
    done
    if [ -n "$_UNHEALTHY" ]; then
        die "Service(s) not active after update:${_UNHEALTHY} — rolling back."
    fi

    sleep 15
    _UNHEALTHY=""
    _NOW_SEN6X="$(systemctl show sen6x.service              -p NRestarts --value 2>/dev/null || echo 0)"
    _NOW_SCHOOLAIR="$(systemctl show schoolair.service       -p NRestarts --value 2>/dev/null || echo 0)"
    _NOW_NETWATCH="$(systemctl show schoolair-netwatch.service -p NRestarts --value 2>/dev/null || echo 0)"
    [[ " $_WATCHED " == *" sen6x.service "* ]] && [ "$_NOW_SEN6X" -gt "$_BASE_SEN6X" ] \
        && _UNHEALTHY="${_UNHEALTHY} sen6x.service(crash-looping)"
    [ "$_NOW_SCHOOLAIR" -gt "$_BASE_SCHOOLAIR" ] && _UNHEALTHY="${_UNHEALTHY} schoolair.service(crash-looping)"
    [ "$_NOW_NETWATCH"  -gt "$_BASE_NETWATCH" ]  && _UNHEALTHY="${_UNHEALTHY} schoolair-netwatch.service(crash-looping)"
    for svc in $_WATCHED; do
        systemctl is-active --quiet "$svc" || _UNHEALTHY="${_UNHEALTHY} ${svc}(inactive)"
    done
    if [ -n "$_UNHEALTHY" ]; then
        die "Service(s) crash-looping or inactive after update:${_UNHEALTHY} — rolling back."
    fi
    ok "${_WATCHED//.service/} all active post-update, no restarts since"

    # schoolair-led is checked separately, non-fatally: it's a status
    # indicator, not core functionality, so it must never trigger a
    # rollback — but "systemctl restart" returning 0 only means the start
    # was *requested*, not that the process stayed up. Caught live: on a
    # device updating from a pre-LED golden image, the unit came back
    # inactive with zero log output (a clean, silent exit(0) very early in
    # led_status.py, before Restart=on-failure would ever have a reason to
    # fire) and nothing here would have noticed short of physically looking
    # at the LED. One retry covers a transient (e.g. pigpiod not ready yet
    # on this same first activation); a persistent failure just gets a
    # clear warning instead of update failure.
    # A flower unit has no LED: its unit's condition keeps it off there.
    if [ ! -e /etc/schoolair-flower-fitted ] && ! systemctl is-active --quiet schoolair-led.service; then
        systemctl restart schoolair-led.service 2>/dev/null || true
        sleep 3
        systemctl is-active --quiet schoolair-led.service \
            && warn "schoolair-led.service was inactive after update — recovered on retry" \
            || warn "schoolair-led.service is not active after update (non-fatal — status LED only)"
    fi

    # Arm the rollback watchdog: if a real successful upload doesn't confirm
    # this version works within the deadline, schoolair-update-watchdog.timer
    # restores the pre-update backup automatically. jobs/ingest.py clears this
    # file itself the moment an upload actually succeeds.
    _NEW_VERSION="$(grep -m1 '^VERSION' "${SCHOOLAIR_DIR}/jobs/ingest.py" | sed -nE 's/.*"([^"]+)".*/\1/p')"
    if [ -n "$_PRE_UPDATE_VERSION" ] && [ "$_NEW_VERSION" != "$_PRE_UPDATE_VERSION" ]; then
        # jobs/ingest.py (runs as ${ADMIN_USER}) needs to delete this file the
        # moment a real upload confirms the update — deletion permission comes
        # from the *directory*, not the file's own owner, so plain /var/lib
        # (root-only-writable) would silently never let that happen. Own the
        # directory as ${ADMIN_USER} so either side can freely create/remove
        # files in it regardless of which one wrote it.
        mkdir -p /var/lib/schoolair
        chown "${ADMIN_USER}:${ADMIN_USER}" /var/lib/schoolair
        # A flower that isn't registered uploads nothing, so no upload can
        # confirm its update (every image flower until registration ships).
        # It is confirmed on the flower itself instead: services healthy and a
        # fresh sensor reading by the deadline (schoolair_rollback.sh --check).
        if grep -qsE '^(NEW_AUTH_TOKEN|DEVICE_ID)=..*' "${SCHOOLAIR_DIR}/.env"; then _CONFIRM_BY=upload; else _CONFIRM_BY=local; fi
        python3 -c "
import json, time
json.dump(
    {
        'from_version': '${_PRE_UPDATE_VERSION}',
        'to_version': '${_NEW_VERSION}',
        'deadline': time.time() + 2400,
        'armed_at': time.time(),
        'confirm': '${_CONFIRM_BY}',
        'watched': '${_WATCHED}'.split(),
        'restart_baseline': {
            'sen6x.service': ${_NOW_SEN6X},
            'schoolair.service': ${_NOW_SCHOOLAIR},
            'schoolair-netwatch.service': ${_NOW_NETWATCH},
        },
    },
    open('/var/lib/schoolair/update-pending.json', 'w'),
)
"
        if [ "$_CONFIRM_BY" = upload ]; then
            ok "Rollback watchdog armed — v${_PRE_UPDATE_VERSION} → v${_NEW_VERSION} must be confirmed by a successful upload within 40 min or it auto-reverts"
        else
            ok "Rollback watchdog armed — v${_PRE_UPDATE_VERSION} → v${_NEW_VERSION} (not registered): healthy services and a fresh reading within 40 min, or it auto-reverts"
        fi
    else
        ok "Version unchanged (v${_NEW_VERSION}) — no rollback watchdog needed"
    fi

    step "15d / OS security updates"
    _os_security_updates
fi

# ── 15e. Remote access (Tailscale) ────────────────────────────────────────────
# Martin, 2026-12-10: every flower dials out to the team's private network so
# staff can reach it behind any school router (schoolair-remote). Only the
# program is installed here; the flower joins at its next check-in, with a
# one-off key from Supabase. Never fatal: without it the flower works as before.
step "15e / Remote access (Tailscale)"
_install_tailscale() {
    local codename list keyring
    codename="$(. /etc/os-release 2>/dev/null; echo "${VERSION_CODENAME:-}")"
    list=/etc/apt/sources.list.d/tailscale.list
    keyring=/usr/share/keyrings/tailscale-archive-keyring.gpg
    [ -n "$codename" ] || { warn "unknown OS release — Tailscale not installed"; return 0; }
    # Tailscale's signing key ships with the firmware (fingerprint
    # 2596A99EAAB33821893C0A79458CA832957F5868), not fetched at install time.
    if ! install -m 644 "${SCHOOLAIR_DIR}/deploy/tailscale-archive-keyring.gpg" "$keyring" \
       || ! echo "deb [signed-by=${keyring}] https://pkgs.tailscale.com/stable/raspbian ${codename} main" > "$list"; then
        warn "could not add Tailscale's package source — remote access waits for the next update"
        return 0
    fi
    export DEBIAN_FRONTEND=noninteractive
    local lowprio="nice -n 19 ionice -c3"
    # Refresh only Tailscale's list: quick, and other lists don't matter here.
    if ! $lowprio apt-get -o DPkg::Lock::Timeout=300 update -qq \
            -o Dir::Etc::sourcelist="$list" -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0; then
        warn "Tailscale's package list could not be fetched — remote access waits for the next update"
        return 0
    fi
    if $lowprio apt-get -o DPkg::Lock::Timeout=300 install -y -qq tailscale; then
        ok "Tailscale installed ($(tailscale version 2>/dev/null | head -1))"
    else
        warn "Tailscale could not be installed — remote access waits for the next update"
    fi
}
if command -v tailscale >/dev/null 2>&1; then
    skip "Tailscale already installed ($(tailscale version 2>/dev/null | head -1))"
else
    _install_tailscale
fi

# ── 16. Verification ───────────────────────────────────────────────────────────
step "16 / Verification"
ERRORS=0
chk() {
    local label="$1"; shift
    if "$@" >/dev/null 2>&1; then ok "$label"
    else warn "$label"; ERRORS=$((ERRORS+1)); fi
}

chk "hostname is schoolair-*"              bash -c '[[ "$(hostname)" == schoolair-* ]]'
chk "automatic apt runs disabled"        grep -q 'Unattended-Upgrade "0"' /etc/apt/apt.conf.d/20auto-upgrades
chk "unattended-upgrade available"       command -v unattended-upgrade
chk "journald persistent, capped"        grep -q "Storage=persistent" /etc/systemd/journald.conf.d/90-schoolair.conf
chk "journal written to the card"        test -e /run/systemd/journal/flushed
chk "swap disabled"                       bash -c "! systemctl is-enabled dphys-swapfile 2>/dev/null"
chk "microdot importable"                  python3 -c "import microdot"
chk "httpx importable"                     python3 -c "import httpx"
chk "launcher.sh executable"              test -x "${WIZARD_DIR}/launcher.sh"
chk "netwatch.sh executable"              test -x "${WIZARD_DIR}/netwatch.sh"
chk "main.py present"                      test -f "${SCHOOLAIR_DIR}/main.py"
chk "first_boot.sh executable"            test -x "${ADMIN_HOME}/first_boot.sh"
chk "schoolair command available"         test -L /usr/local/bin/schoolair
chk "schoolair-update installed"          test -x /usr/local/bin/schoolair-update
chk "schoolair-redetect installed"        test -x /usr/local/bin/schoolair-redetect
chk "schoolair-bluetooth installed"       test -x /usr/local/bin/schoolair-bluetooth
chk "Bluetooth tools (bluez)"             command -v btmgmt
chk "Bluetooth LE only"                   grep -qE '^ControllerMode *= *le$' /etc/bluetooth/main.conf
chk "dbus-next importable"                python3 -c "import dbus_next"
chk "schoolair-ble.service installed"     test -f /etc/systemd/system/schoolair-ble.service
chk "NM hotspot '${AP_CONN}'"             nmcli con show "$AP_CONN"
chk "Captive-portal DNS config"           test -f /etc/NetworkManager/dnsmasq-shared.d/schoolair-captive.conf
chk "Avahi service file"                  test -f /etc/avahi/services/schoolair.service
chk "schoolair-launcher enabled"          systemctl is-enabled schoolair-launcher.service
chk "schoolair-netwatch enabled"          systemctl is-enabled schoolair-netwatch.service
chk "telemetry venv works"                "${SCHOOLAIR_DIR}/.venv/bin/python" -c "import httpx, microdot, dotenv"
chk "schoolair.service enabled"           systemctl is-enabled schoolair.service
chk "sen6x.service enabled"              systemctl is-enabled sen6x.service
chk "schoolair-first-boot enabled"        systemctl is-enabled schoolair-first-boot.service
chk "schoolair-card-config enabled"       systemctl is-enabled schoolair-card-config.service
chk "schoolair-card-label enabled"        systemctl is-enabled schoolair-card-label.service
chk "schoolair-mqtt enabled"              systemctl is-enabled schoolair-mqtt.service
chk "schoolair-pigpio-watch enabled"     systemctl is-enabled schoolair-pigpio-watch.service
chk "paho-mqtt importable"                "${SCHOOLAIR_DIR}/.venv/bin/python" -c "import paho.mqtt.client"
chk "schoolair_rollback.sh executable"    test -x "${ADMIN_HOME}/schoolair_rollback.sh"
chk "update-watchdog timer enabled"       systemctl is-enabled schoolair-update-watchdog.timer
chk "nginx proxies to ${TELEMETRY_PORT}"  grep -q "${TELEMETRY_PORT}" /etc/nginx/sites-available/default
if [[ "$MODE" == "setup" ]]; then
    chk "nginx disabled (correct pre-reg)"   bash -c "! systemctl is-enabled nginx >/dev/null 2>&1"
fi
chk "sudoers rule present"               test -f /etc/sudoers.d/schoolair-wizard
chk "wizard config uses new server URL"  grep -q "dashboard.schoolair.org" "${SCHOOLAIR_DIR}/registration_wizard/config.py"

# ── Summary ────────────────────────────────────────────────────────────────────
_LABEL="Setup"; [[ "$MODE" == "--update" ]] && _LABEL="Update"
echo
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
if [ "$ERRORS" -eq 0 ]; then
    echo -e "  ${GREEN}${BOLD}${_LABEL} complete — all checks passed.${NC}"
else
    echo -e "  ${YELLOW}${BOLD}${_LABEL} complete with ${ERRORS} warning(s) — see above.${NC}"
fi
echo
echo "  This device hostname:  $(hostname)"
echo

if [[ "$MODE" == "setup" ]]; then
    echo "  After rebooting:"
    echo "  1. Join Wi-Fi:  SchoolAir_Setup  (open, no password)"
    echo "  2. Open:        http://${AP_IP}"
    echo "  3. Complete the registration form."
    echo "  4. On success the hotspot closes; nginx activates on port 80"
    echo "     and proxies to the telemetry server on :${TELEMETRY_PORT}."
    echo
fi

echo "  Logs:"
echo "    journalctl -u schoolair-launcher -u schoolair-wizard -u schoolair -f"
echo

if [[ "$MODE" == "setup" ]]; then
    echo "  Developer notes (re-run only):"
    echo -e "  ${YELLOW}➜${NC}  sen6x binaries were replaced."
    echo "     Re-run initialisation without rebooting:  sudo systemctl restart sen6x"
fi
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
