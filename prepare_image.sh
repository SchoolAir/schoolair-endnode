#!/usr/bin/env bash
# SchoolAir Golden Image Preparation Script
#
# Run as the admin user before shutting down to image the SD card.
# Removes all device-unique state so every clone boots fresh.
#
#   bash prepare_image.sh
#   sudo shutdown -h now   ← after it completes
#
# Usage:  bash prepare_image.sh

set -euo pipefail

ADMIN_USER="${SUDO_USER:-admin}"
ADMIN_HOME="/home/${ADMIN_USER}"
SCHOOLAIR_DIR="${ADMIN_HOME}/schoolair"

BOLD='\033[1m'; GREEN='\033[0;32m'; NC='\033[0m'
step() { echo; echo -e "${BOLD}▶ $*${NC}"; }
ok()   { echo -e "  ${GREEN}✓${NC}  $*"; }
warn() { echo -e "  ⚠  $*"; }

echo -e "${BOLD}━━━ SchoolAir Golden Image Preparation ━━━${NC}"
echo    "    User: ${ADMIN_USER}  |  Home: ${ADMIN_HOME}"

# ── 0. The motor driver must be on the image ──────────────────────────────────
# A shipped flower has no Wi-Fi until the school sets it up, and pigpio is
# otherwise installed from the internet at first boot
# (schoolair-pigpio-setup.service): without it on the image, a new flower
# does not move until it is online. Checked before anything is wiped.
# ALLOW_NO_PIGPIO=1 makes an image for units without a flower on purpose.
if [ "${ALLOW_NO_PIGPIO:-0}" != 1 ]; then
    if ! command -v pigpiod > /dev/null || [ ! -e /var/lib/schoolair-pigpio-installed ]; then
        echo "pigpio is not installed on this unit: a flower made from this image would not move until it is online." >&2
        echo "Install it (sudo systemctl start schoolair-pigpio-setup.service, with internet), or run with ALLOW_NO_PIGPIO=1." >&2
        exit 1
    fi
fi

# ── 1. Stop services ──────────────────────────────────────────────────────────
step "Stopping services"
# The flower rewrites its calibration on every move, and the dev updater could
# install over the files being cleaned: stop them too.
for svc in schoolair-wizard schoolair-launcher schoolair schoolair-netwatch nodered sen6x nginx \
           schoolair-flower schoolair-mqtt schoolair-ble schoolair-dev-update.timer schoolair-dev-update; do
    sudo systemctl stop "$svc" 2>/dev/null && ok "Stopped $svc" || true
done

# ── 2. Device identity & registration state ───────────────────────────────────
step "Removing device identity"
# Reset .env: copy from .env.example (drops any appended device-specific keys
# like NEW_AUTH_TOKEN, NEW_SERVER_URL and the DEVICE_CPU_SERIAL / DEVICE_MAC
# identity binding that the wizard appends).
# Fallback sed path clears them individually.
if [ -f "${SCHOOLAIR_DIR}/.env.example" ]; then
    cp "${SCHOOLAIR_DIR}/.env.example" "${SCHOOLAIR_DIR}/.env"
    ok ".env reset to defaults from .env.example"
elif [ -f "${SCHOOLAIR_DIR}/.env" ]; then
    sed -i \
        -e 's/^AUTH_TOKEN=.*/AUTH_TOKEN=/' \
        -e '/^NEW_AUTH_TOKEN=/d' \
        -e '/^NEW_SERVER_URL=/d' \
        -e '/^DEVICE_ID=/d' \
        -e '/^DEVICE_CPU_SERIAL=/d' \
        -e '/^DEVICE_MAC=/d' \
        "${SCHOOLAIR_DIR}/.env"
    ok "AUTH_TOKEN / NEW_AUTH_TOKEN / NEW_SERVER_URL / device identity cleared from .env"
fi
# Old-style wizard state (backwards-compatible with install_files-based deployments)
rm -f "${ADMIN_HOME}/.device_token"
rm -f "${ADMIN_HOME}/.config/schoolair/status.json"
rm -f "${ADMIN_HOME}/.config/schoolair/check-in.json"
rm -f "${ADMIN_HOME}/.config/schoolair/staging.json"
rm -f "${ADMIN_HOME}/.config/schoolair/last_error.txt"
ok "Device token and wizard state cleared"

# ── 3. Clear runtime database and per-device config ───────────────────────────
step "Clearing runtime database and per-device state"
rm -f "${SCHOOLAIR_DIR}/queue.db" \
      "${SCHOOLAIR_DIR}/queue.db-shm" \
      "${SCHOOLAIR_DIR}/queue.db-wal"
rm -f "${SCHOOLAIR_DIR}/spike_state.json"
ok "SQLite queue cleared"
# settings.json holds drain_jitter_seconds — a per-device random offset that
# must be unique per clone. Delete it so each clone generates its own.
rm -f "${SCHOOLAIR_DIR}/config/settings.json"
ok "config/settings.json removed (clone will generate unique drain jitter)"
# criteria.json held alert thresholds from the old server; units no longer use
# it (2.3.38). Removed so an image made from an older unit doesn't carry it.
rm -f "${SCHOOLAIR_DIR}/config/criteria.json"
ok "config/criteria.json removed (no longer used)"
# wifi_state.json tracks WiFi push credential_ids and pending acks.
rm -f "${SCHOOLAIR_DIR}/config/wifi_state.json"
ok "config/wifi_state.json removed (WiFi push state cleared)"
# mqtt-server.json holds the broker login the server gave THIS unit (a
# password): it must never ship inside an image. Each clone hears its own.
rm -f "${SCHOOLAIR_DIR}/config/mqtt-server.json" "${SCHOOLAIR_DIR}/config/mqtt-server.json.tmp"
ok "config/mqtt-server.json removed (broker login)"
# The update channel: a test unit says "dev". No file = stable, which is what
# every new card must start on.
sudo rm -f /etc/schoolair-channel
ok "/etc/schoolair-channel removed (clones start on stable)"
# The update history and time zone are this unit's, not a clone's.
sudo rm -f /var/lib/schoolair/update-due.json /var/lib/schoolair/update-pending.json \
    /var/lib/schoolair/dev-update-rolled-back /etc/schoolair-timezone
ok "update history and time zone removed (clones start on Europe/Madrid)"
# Indoor or outdoor: each clone checks its own sensor at first boot
# (first_boot.sh → detect_unit_type.sh).
sudo rm -f /etc/schoolair-unit-type
ok "/etc/schoolair-unit-type removed (each clone checks its own sensor)"
# The flower's calibration holds this unit's stops and last position. Back to
# the standard build, position unknown, so each new flower homes first.
FLOWER_DIR="${ADMIN_HOME}/flower"
if [ -f "${FLOWER_DIR}/calibration.json" ]; then
    if [ -f "${SCHOOLAIR_DIR}/flower/calibration.example.json" ]; then
        cp "${SCHOOLAIR_DIR}/flower/calibration.example.json" "${FLOWER_DIR}/calibration.json"
        ok "flower calibration reset to the standard build (position unknown)"
    else
        rm -f "${FLOWER_DIR}/calibration.json"
        ok "flower calibration removed (setup installs the standard one)"
    fi
fi
# Kept on purpose: pigpio and /var/lib/schoolair-pigpio-installed (step 0).
# The microphone experiment (bench units only) is not part of the release or
# the image (Martin 2026-12-03: a separate extension later).
if [ -e /etc/systemd/system/schoolair-sound.service ] || [ -d "${ADMIN_HOME}/sound" ]; then
    sudo systemctl disable --now schoolair-sound.service 2>/dev/null || true
    sudo rm -rf /etc/systemd/system/schoolair-sound.service /etc/systemd/system/schoolair-sound.service.d
    rm -rf "${ADMIN_HOME}/sound"
    sudo systemctl daemon-reload
    ok "microphone experiment removed (schoolair-sound)"
fi
# The smart LED is an extension too (Martin 2026-12-05): its files, service
# and the config.txt lines its install.sh adds, plus the extensions folder.
if [ -e /etc/systemd/system/schoolair-smart-led.service ] || [ -d "${ADMIN_HOME}/smart-led" ]; then
    sudo systemctl disable --now schoolair-smart-led.service 2>/dev/null || true
    sudo rm -f /etc/systemd/system/schoolair-smart-led.service /etc/schoolair-smart-led
    rm -rf "${ADMIN_HOME}/smart-led"
    sudo systemctl daemon-reload
    ok "smart LED extension removed"
fi
for f in /boot/firmware/config.txt /boot/config.txt; do
    [ -f "$f" ] && sudo sed -i -e '/^# SchoolAir smart LED: SPI on GPIO10$/,+1d' -e '/^# SchoolAir smart LED: steady SPI clock$/,+1d' "$f"
done
rm -rf "${SCHOOLAIR_DIR}/extensions"

# ── 4. nginx: ensure disabled so wizard owns port 80 on first boot ────────────
step "Resetting nginx to disabled"
sudo systemctl disable nginx 2>/dev/null || true
ok "nginx disabled"

# ── 5. Node-RED cleanup (skipped gracefully if not installed) ─────────────────
if [ -d "${ADMIN_HOME}/.node-red" ]; then
    step "Cleaning Node-RED"
    rm -f  "${ADMIN_HOME}/.node-red/.config.json.backup"
    rm -f  "${ADMIN_HOME}/.node-red/flows_"*.json.backup 2>/dev/null || true
    rm -rf "${ADMIN_HOME}/.node-red/context/"
    ok "Node-RED backups and runtime context cleared"
fi

# ── 6. APT cache ──────────────────────────────────────────────────────────────
step "Cleaning APT cache"
sudo apt-get autoremove -y -qq
sudo apt-get clean
ok "APT cache cleared"

# ── 7. Reset cloud-init ───────────────────────────────────────────────────────
step "Resetting cloud-init"
sudo cloud-init clean --logs
sudo rm -rf /var/lib/cloud/instances/*
# Pi Imager writes WiFi credentials to /boot/firmware/network-config.
# cloud-init clean causes cloud-init to re-run on next boot, which would
# re-create the home WiFi NM profile from that file. Replace the entire file
# with a minimal ethernet-only config so clones don't inherit the original
# owner's home network credentials.
if [ -f /boot/firmware/network-config ]; then
    sudo tee /boot/firmware/network-config > /dev/null <<'NETCFG'
version: 2
ethernets:
  eth0:
    dhcp4: true
    optional: true
NETCFG
    ok "cloud-init network-config: replaced with ethernet-only config (WiFi credentials removed)"
fi
# cloud-init is disabled outright on SchoolAir devices (see schoolair_setup.sh):
# its per-boot modules cost ~35s of CPU on a Pi Zero W and its Imager
# provisioning is superseded by first_boot.sh / set_hostname.sh + the wizard.
# `cloud-init clean` does not touch this marker.
sudo mkdir -p /etc/cloud && sudo touch /etc/cloud/cloud-init.disabled
ok "cloud-init reset and disabled (/etc/cloud/cloud-init.disabled) — no first-boot delay on clones"

# ── 8. Reset hostname ─────────────────────────────────────────────────────────
step "Ensuring first-boot service is enabled for clones"
sudo systemctl enable schoolair-first-boot.service 2>/dev/null \
    && ok "schoolair-first-boot.service enabled" \
    || ok "schoolair-first-boot.service not found (run schoolair_setup.sh first)"

step "Resetting hostname"
sudo bash "${ADMIN_HOME}/set_hostname.sh" "schoolair-template" > /dev/null
ok "Hostname → schoolair-template  (Pi Imager can override per-device when flashing)"

# ── 8b. Wilting flower marker ─────────────────────────────────────────────────
step "Removing the flower-fitted marker"
# detect_flower.sh re-creates it at each clone's first boot if it has the
# flower's driver board; left here, every clone of this image would think it has a flower.
sudo rm -f /etc/schoolair-flower-fitted /var/lib/schoolair/hardware.json /var/lib/schoolair/hardware.json.lock
# A card configuration belongs to one unit (the installer adds a fresh one per card).
sudo rm -f /boot/firmware/schoolair.json /boot/firmware/schoolair_config*.json /var/lib/schoolair/card-config.json
# The golden image's label says "SchoolAir, new": the installer recognises the card (card_label.py).
sudo python3 "${ADMIN_HOME}/schoolair/registration_wizard/card_label.py" --new \
    || sudo rm -f /boot/firmware/schoolair-unit.json
ok "/etc/schoolair-flower-fitted and the hardware record removed — each clone checks its own hardware"

# ── 9. SSH host keys ──────────────────────────────────────────────────────────
step "Removing SSH host keys"
sudo rm -f /etc/ssh/ssh_host_*
# The regenerate_ssh_host_keys service disables itself after its first run.
# Re-enable it so the next boot (of a clone) regenerates fresh keys.
sudo systemctl enable regenerate_ssh_host_keys.service 2>/dev/null || true
ok "Keys removed — regenerate_ssh_host_keys.service re-enabled for next boot"

# ── 9b. The setup page's TLS key ──────────────────────────────────────────────
# schoolair_setup.sh (step 6) makes a self-signed key per unit for the setup
# page and nginx :443. On a public image every clone would share it, and anyone
# could read it from the download. first_boot.sh makes a fresh one on each clone.
rm -f "${SCHOOLAIR_DIR}/registration_wizard/key.pem" "${SCHOOLAIR_DIR}/registration_wizard/cert.pem"
ok "Setup page TLS key removed — first_boot.sh makes a new one on each clone"

# ── 9a. No way in over SSH on a public image (Martin 2026-12-03, option b) ────
# The image is published: no key may let anyone in, no password hash may be
# cracked offline, and sshd must not ask for passwords if it is ever turned on.
# Staff who need SSH on a unit enable it with their own key (Installer, team mode).
step "Closing SSH on the image"
: > "${ADMIN_HOME}/.ssh/authorized_keys" 2>/dev/null || true
sudo find /root/.ssh -name authorized_keys -exec sh -c ': > "$1"' _ {} \; 2>/dev/null || true
ok "authorized_keys emptied (admin, root)"
sudo passwd -l "${ADMIN_USER}" > /dev/null
sudo passwd -l root > /dev/null 2>&1 || true
ok "admin and root passwords locked (no hash to crack in /etc/shadow)"
sudo mkdir -p /etc/ssh/sshd_config.d
# 00-: sshd keeps the FIRST value it reads, and Imager/cloud-init files are 50-.
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n' \
    | sudo tee /etc/ssh/sshd_config.d/00-schoolair.conf > /dev/null
ok "sshd: password logins off (/etc/ssh/sshd_config.d/00-schoolair.conf)"
# Raspberry Pi OS turns ssh on at boot when /boot/firmware/ssh(.txt) exists.
sudo rm -f /boot/firmware/ssh /boot/firmware/ssh.txt
sudo systemctl disable ssh.service ssh.socket 2>/dev/null || true
ok "ssh disabled from the next boot (this session stays open until shutdown)"
# Remote access (schoolair-remote): each clone joins on its own at its first
# check-in. The source's network identity is cleared at the very end (below),
# since that may be the link this script runs over.
sudo rm -f /etc/ssh/sshd_config.d/01-schoolair-remote.conf /var/lib/schoolair/remote-off /var/lib/schoolair/remote-keep-lan
ok "remote access: clones start unjoined"
# Bench helpers' leftovers (registration-agent's one-shot set-up log).
sudo rm -f /var/log/schoolair-bench.log

# ── 9b. Machine ID + filesystem-grow first-boot unit ───────────────────────────
# systemd's ConditionFirstBoot= (used by regenerate_ssh_host_keys.service above,
# AND by rpi-resize.service — the unit that grows the root filesystem to fill
# whatever card a clone gets flashed onto) is derived from /etc/machine-id being
# empty. Leaving a real machine-id in the golden image means systemd never
# considers a clone's boot a "first boot", every clone silently shares the same
# machine-id (breaks DHCP client-id/journald per-device identity), AND the
# filesystem-grow step never fires. rpi-resize.service also self-disables after
# its first run (same pattern as the SSH key service above) — it already fired
# once during this device's own original setup, so it must be re-enabled here
# too, not just have its condition fixed.
step "Resetting machine-id and re-enabling filesystem-grow for clones"
sudo truncate -s 0 /etc/machine-id
sudo systemctl enable rpi-resize.service 2>/dev/null || true
ok "machine-id cleared, rpi-resize.service re-enabled — clones will grow to fill their card on first boot"
# rpi-resize.service only grows the FILESYSTEM. On trixie the PARTITION is grown by
# the initramfs (resize_early), and only when " resize" is in cmdline.txt — which
# the first boot removes, so the source card no longer has it. Without it a clone's
# filesystem has nothing to grow into (image-20261207b: 3.4 GB root on a 16 GB card).
CMDLINE=/boot/firmware/cmdline.txt
[ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
if [ -f "$CMDLINE" ]; then
    grep -qE '(^| )resize( |$)' "$CMDLINE" || sudo sed -i '1 s/[[:space:]]*$/ resize/' "$CMDLINE"
    ok "cmdline.txt has \" resize\" — clones grow their root partition on first boot"
else
    warn "no cmdline.txt found — clones may not grow to fill their card"
fi

# Bluetooth: bluetoothd keeps this adapter's name and the phones it was paired with
# under /var/lib/bluetooth/<adapter address>. Not for a public image.
step "Clearing Bluetooth pairings"
sudo systemctl stop bluetooth 2>/dev/null || true
sudo find /var/lib/bluetooth -mindepth 1 -delete 2>/dev/null || true
ok "/var/lib/bluetooth emptied (adapter name, paired phones)"

# macOS leaves ._* files on the boot partition when a Mac touches the card.
sudo find /boot/firmware -maxdepth 1 -name '._*' -delete 2>/dev/null || true
ok "macOS ._* files removed from the boot partition"

# ── 10. Logs, journald, and shell history ─────────────────────────────────────
step "Wiping logs and shell history"
sudo find /var/log -type f -exec truncate -s 0 {} \; 2>/dev/null || true
sudo truncate -s 0 /var/log/schoolair-setup.log 2>/dev/null || true
# Vacuum journald so systemd unit logs from this device don't appear on clones.
sudo journalctl --vacuum-time=1s 2>/dev/null || true
ok "Flat logs and journald vacuumed"
# Clear SSH known_hosts so clones don't carry this device's server fingerprints.
rm -f "${ADMIN_HOME}/.ssh/known_hosts"
ok "SSH known_hosts cleared"
cat /dev/null > "${ADMIN_HOME}/.bash_history"
history -c 2>/dev/null || true
ok "Shell history cleared"

# ── Summary ───────────────────────────────────────────────────────────────────
echo
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "  ${GREEN}${BOLD}Image preparation complete.${NC}"
echo
echo "  Next steps:"
echo "  1. Shut down the Pi cleanly:"
echo "       sudo shutdown -h now"
echo "  2. Attach the SD card to your laptop:"
echo "       lsblk   (confirm device, e.g. /dev/sdX)"
echo "  3. Create the image:"
echo "       sudo dd if=/dev/sdX of=schoolair-golden-$(date +%Y%m%d).img bs=4M status=progress"
echo "  4. Optionally shrink with pishrink:"
echo "       pishrink.sh schoolair-golden-$(date +%Y%m%d).img"
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

# ── Next to last: leave the team's private network ────────────────────────────
# Detached (systemd-run), so it finishes even when it cuts this SSH session.
# Clones then carry no Tailscale identity of their own.
if command -v tailscale >/dev/null 2>&1; then
    step "Leaving the private network (Tailscale); the clones join on their own"
    sudo systemd-run --collect --unit=schoolair-image-tailscale /bin/sh -c \
        'tailscale logout; systemctl disable --now tailscaled; rm -rf /var/lib/tailscale/*' \
        >/dev/null 2>&1 && ok "Tailscale identity cleared" || warn "could not clear Tailscale's identity"
    sleep 5
fi

# ── Last step: drop WiFi client connections ───────────────────────────────────
# Done last so SSH stays alive for the entire script. Losing the connection
# here is the signal that everything completed — safe to shut down.
echo
step "Removing saved WiFi connections (preserving SchoolAir_AP)"
echo
echo -e "${BOLD}  The Pi will now forget its network credentials (saved WiFi's and passwords)."
echo -e "  SSH will disconnect. Run 'sudo shutdown -h now' to power off before imaging.${NC}"
echo
nmcli -t -f NAME,TYPE connection show \
    | awk -F: '$2=="802-11-wireless" && $1!="SchoolAir_AP" {print $1}' \
    | while IFS= read -r CON; do
        sudo nmcli connection delete "$CON" 2>/dev/null \
            && ok "Deleted WiFi profile: $CON" || true
    done
