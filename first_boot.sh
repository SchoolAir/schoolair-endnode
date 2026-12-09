#!/usr/bin/env bash
# SchoolAir First-Boot Hostname Assignment + Unit-Type Detection
#
# Runs on every boot via schoolair-first-boot.service.
# Acts only when the hostname is exactly "schoolair-template" (freshly flashed clone).

set -euo pipefail

# Regenerate SSH host keys if missing (wiped by prepare_image.sh on the source device).
# Must run before sshd starts — enforced via Before=ssh.service in the unit file.
if ! ls /etc/ssh/ssh_host_*_key &>/dev/null 2>&1; then
    echo "[schoolair-first-boot] SSH host keys missing — regenerating…"
    ssh-keygen -A
    echo "[schoolair-first-boot] SSH host keys generated"
fi

# The setup page's self-signed TLS key (wizard HTTPS and nginx :443) is per unit:
# prepare_image.sh removes it so a public image never ships one shared key.
# Make it again if missing — the same command as schoolair_setup.sh step 6.
# Before the hostname check: it must also happen on a unit that is not a fresh clone.
WIZARD_DIR="${SCHOOLAIR_WIZARD_DIR:-/home/admin/schoolair/registration_wizard}"
if [ -d "$WIZARD_DIR" ] && { [ ! -f "${WIZARD_DIR}/cert.pem" ] || [ ! -f "${WIZARD_DIR}/key.pem" ]; }; then
    echo "[schoolair-first-boot] Setup page TLS key missing — generating…"
    if openssl req -x509 -newkey rsa:2048 \
            -keyout "${WIZARD_DIR}/key.pem" -out "${WIZARD_DIR}/cert.pem" \
            -days 3650 -nodes -subj "/CN=schoolair-setup" 2>/dev/null; then
        chmod 640 "${WIZARD_DIR}/key.pem"
        chown "${SCHOOLAIR_ADMIN_USER:-admin}:${SCHOOLAIR_ADMIN_USER:-admin}" \
            "${WIZARD_DIR}/cert.pem" "${WIZARD_DIR}/key.pem" || true
        echo "[schoolair-first-boot] Setup page TLS key generated (self-signed, 10 yr)"
    else
        rm -f "${WIZARD_DIR}/cert.pem" "${WIZARD_DIR}/key.pem"
        echo "[schoolair-first-boot] openssl failed — setup page stays HTTP only"
    fi
fi

# rpi-resize.service (grow + fstrim the root fs) is ConditionFirstBoot=yes and only
# disables itself when it actually runs. If systemd did not consider this a first
# boot (e.g. /etc/machine-id was already populated) it is skipped every boot —
# yet its Wants= still pulls in fstrim.service, a full-card TRIM that stalls the
# SD card for ~30s on a Pi Zero W (starving NetworkManager and everything
# after it) on EVERY boot. Drop the enable once it has been skipped.
if [ "$(systemctl show rpi-resize.service -p ConditionResult --value 2>/dev/null)" = "no" ]; then
    systemctl disable rpi-resize.service &>/dev/null || true
    echo "[schoolair-first-boot] rpi-resize.service was skipped (not a first boot) — disabled so it stops triggering fstrim"
fi

# A card that doesn't fill itself (images up to image-20261207b lacked cmdline.txt's
# " resize"): grow_root.sh grows the root partition and filesystem, online. In the
# background — resize2fs can take a minute on a Pi Zero W. Nothing to do: it exits.
GROW_ROOT="${SCHOOLAIR_GROW_ROOT:-/home/admin/grow_root.sh}"
if [ -f "$GROW_ROOT" ]; then
    systemd-run --no-block --collect --unit=schoolair-grow-root /bin/bash "$GROW_ROOT" &>/dev/null \
        || echo "[schoolair-first-boot] could not start grow_root.sh"
fi

[[ "$(hostname)" == "schoolair-template" ]] || exit 0

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "[schoolair-first-boot] Template hostname detected — assigning unique hostname…"
NEW_HN=$(bash "${SCRIPT_DIR}/set_hostname.sh")
echo "[schoolair-first-boot] Hostname is now: ${NEW_HN}"

# ── Unit-type detection (indoor/outdoor): see detect_unit_type.sh. Offline
# and fast, like the rest of this script.
/home/admin/schoolair/detect_unit_type.sh || true

# Indoor units: is a wilting flower fitted? detect_flower.sh looks for the
# flower's driver board and sets /etc/schoolair-flower-fitted; offline and instant, like the
# rest of this script. The flower itself starts once pigpiod is installed.
if grep -qs indoor /etc/schoolair-unit-type && [ -x /home/admin/schoolair/detect_flower.sh ]; then
    /home/admin/schoolair/detect_flower.sh || true
fi
