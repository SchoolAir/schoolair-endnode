#!/usr/bin/env bash
# SchoolAir Hostname Utility
#
# Usage:
#   sudo bash set_hostname.sh               # schoolair-<sticker ID>, e.g. schoolair-6hccr, and apply
#   sudo bash set_hostname.sh <hostname>    # apply an exact hostname (e.g. schoolair-template)
#   bash set_hostname.sh --id <cpu serial>  # print the sticker ID only (tests)
#
# The sticker ID is device_identity.short_id(): 5 Crockford base32 characters
# from SHA-256 of the CPU serial, the same as the sticker and the Bluetooth
# name (SchoolAir-6HCCR), lowercase here. Pure bash: during a conversion this
# file is fetched on its own, before the rest of the firmware exists.
# Units named before 2.3.41 keep their schoolair-YYMDD-XXXX names.
#
# Prints the resulting hostname to stdout.
# Updates all four locations that cloud-init / systemd-hostnamed read.

set -euo pipefail

_apply_hostname() {
    local hn="$1"
    # 1. cloud-init seed file (Pi Imager writes this)
    if [ -f /boot/firmware/user-data ] && grep -q "^hostname:" /boot/firmware/user-data; then
        sed -i "s/^hostname:.*/hostname: ${hn}/" /boot/firmware/user-data
    fi
    # 2. cloud-init previous-hostname cache (prevents cc_update_hostname from reverting)
    mkdir -p /var/lib/cloud/data
    echo "$hn" > /var/lib/cloud/data/previous-hostname
    # 3. /etc/hostname (read by systemd-hostnamed at boot)
    echo "$hn" > /etc/hostname
    # 4. /etc/hosts loopback entry
    if grep -q "127\.0\.1\.1" /etc/hosts; then
        sed -i "s/127\.0\.1\.1.*/127.0.1.1\t${hn}/" /etc/hosts
    else
        printf '127.0.1.1\t%s\n' "$hn" >> /etc/hosts
    fi
    # 5. Wipe cloud-init instance cache so it re-reads user-data on the next boot
    cloud-init clean 2>/dev/null || true
    # 6. Live UTS hostname for the current session
    hostname "$hn"
    echo "$hn"
}

_short_id() {
    # $1 = CPU serial. Prints the 5-character ID in lowercase, or nothing.
    local serial hex value i out="" alphabet="0123456789abcdefghjkmnpqrstvwxyz"
    serial="$(printf '%s' "$1" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
    [ -n "$serial" ] && [ "$serial" != "unknown" ] || return 0
    hex="$(printf '%s' "$serial" | sha256sum | cut -c1-8)"
    value=$(( 16#$hex >> 7 ))
    for i in 4 3 2 1 0; do
        out="${out}${alphabet:$(( (value >> (5 * i)) & 31 )):1}"
    done
    printf '%s' "$out"
}

_cpu_serial() {
    awk -F': *' '/^Serial/ {print $2; exit}' /proc/cpuinfo 2>/dev/null || true
}

if [ "${1:-}" = "--id" ]; then
    _short_id "${2:-}"; echo
elif [ -n "${1:-}" ]; then
    _apply_hostname "$1"
else
    _id="$(_short_id "$(_cpu_serial)")"
    if [ -n "$_id" ]; then
        _apply_hostname "schoolair-${_id}"
    else
        # No CPU serial (not a Pi?): the old date-based name, schoolair-YYMDD-XXXX
        #   M = hex month (1-9, A-C), XXXX = seconds since midnight, low 16 bits
        _month_hex=$(printf '%X' "$(date +%-m)")
        _midnight=$(date -d "$(date +%Y-%m-%d) 00:00:00" +%s)
        _secs=$(( $(date +%s) - _midnight ))
        _hn="schoolair-$(date +%y)${_month_hex}$(date +%d)-$(printf '%04x' $(( _secs % 65536 )))"
        _apply_hostname "$_hn"
    fi
fi
