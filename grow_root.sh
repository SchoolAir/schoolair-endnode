#!/usr/bin/env bash
# SchoolAir — grow the root partition and filesystem to fill the card.
#
# A card written from a golden image should grow to fill itself on its first
# boot: on Raspberry Pi OS trixie the initramfs grows the PARTITION only when
# " resize" is in cmdline.txt, and rpi-resize.service then grows the
# filesystem. Images up to image-20261207b lacked the " resize" flag (the source
# card had used it up), so their cards stayed at ~3.4 GB on a 16 GB card, 80 %
# full. prepare_image.sh now re-arms the flag; this script fixes the cards that
# are already out, online, with no reboot:
#
#   1. the root partition is the last one on an MBR card and ends more than
#      GAP_MIN_MB before the card's end → grow it to the end (sfdisk keeps its
#      start, so the filesystem and PARTUUID are untouched), tell the kernel
#      (partx), and keep a copy of the old table in /var/backups;
#   2. the ext4 filesystem is smaller than its partition → resize2fs, online.
#
# Does nothing on a card that already fills itself. Safe to run on every boot
# (first_boot.sh) and on every update (schoolair_setup.sh); both start it in
# the background with systemd-run, since resize2fs can take a minute on a
# Pi Zero W.
#
# For the tests: SCHOOLAIR_SYSFS (default /sys) and SCHOOLAIR_BACKUP_DIR
# (default /var/backups), SCHOOLAIR_GROW_LOCK; the tools are looked up on PATH.

set -euo pipefail

SYSFS="${SCHOOLAIR_SYSFS:-/sys}"
BACKUP_DIR="${SCHOOLAIR_BACKUP_DIR:-/var/backups}"
GAP_MIN_MB=256     # less than this left at the end: leave the partition alone
FS_SLACK_MB=64     # filesystem this much smaller than its partition: grow it

log() { echo "[schoolair-grow-root] $*"; }

# One at a time (first_boot.sh and an update can both start it).
exec 9>"${SCHOOLAIR_GROW_LOCK:-/run/schoolair-grow-root.lock}"
flock -n 9 || { log "already running"; exit 0; }

for tool in findmnt sfdisk partx resize2fs tune2fs; do
    command -v "$tool" >/dev/null || { log "no $tool — nothing done"; exit 0; }
done

src=$(findmnt -no SOURCE /)
fstype=$(findmnt -no FSTYPE /)
part=$(basename "$src")
if [ "$fstype" != ext4 ] || [ ! -e "${SYSFS}/class/block/${part}/partition" ]; then
    log "root is ${src} (${fstype}), not an ext4 partition — nothing done"
    exit 0
fi
disk=$(basename "$(dirname "$(readlink -f "${SYSFS}/class/block/${part}")")")
nr=$(cat "${SYSFS}/class/block/${part}/partition")
start=$(cat "${SYSFS}/class/block/${part}/start")
size=$(cat "${SYSFS}/class/block/${part}/size")
disk_size=$(cat "${SYSFS}/block/${disk}/size")
sectors_per_mb=2048   # sysfs counts 512-byte sectors

# ── 1. the partition ──────────────────────────────────────────────────────────
gap=$(( disk_size - start - size ))
if [ "$gap" -gt $(( GAP_MIN_MB * sectors_per_mb )) ]; then
    table=$(sfdisk -d "/dev/${disk}")
    if ! grep -q '^label: dos' <<<"$table"; then
        log "/dev/${disk} is not an MBR card — partition left alone"
    else
        later=0
        for p in "${SYSFS}/block/${disk}/${disk}"*; do
            [ -e "${p}/start" ] || continue
            [ "$(cat "${p}/start")" -gt "$start" ] && later=1
        done
        if [ "$later" = 1 ]; then
            log "a partition follows ${part} — partition left alone"
        else
            mkdir -p "$BACKUP_DIR"
            backup="${BACKUP_DIR}/schoolair-partitions-$(date +%Y%m%d%H%M%S).sfdisk"
            printf '%s\n' "$table" > "$backup"
            log "${part} ends $(( gap / sectors_per_mb )) MB before the end of the card — growing it (old table: ${backup})"
            # ", +": same start, as large as possible. --no-reread: root is mounted.
            echo ", +" | sfdisk --no-reread --no-tell-kernel -N "$nr" "/dev/${disk}" >/dev/null
            new_start=$(sfdisk -d "/dev/${disk}" | grep "^/dev/${part} " | sed -E 's/.*start= *([0-9]+).*/\1/')
            if [ "$new_start" != "$start" ]; then
                log "ERROR: ${part}'s start moved (${new_start}) — restoring the old table"
                sfdisk --no-reread --no-tell-kernel "/dev/${disk}" < "$backup" >/dev/null
                exit 1
            fi
            partx -u --nr "$nr" "/dev/${disk}"
            size=$(cat "${SYSFS}/class/block/${part}/size")
            log "${part} is now $(( size / sectors_per_mb )) MB"
        fi
    fi
fi

# ── 2. the filesystem ─────────────────────────────────────────────────────────
blocks=$(tune2fs -l "$src" | awk -F: '/^Block count/ { gsub(/ /, "", $2); print $2 }')
block_size=$(tune2fs -l "$src" | awk -F: '/^Block size/ { gsub(/ /, "", $2); print $2 }')
fs_mb=$(( blocks * block_size / 1048576 ))
part_mb=$(( size / sectors_per_mb ))
if [ $(( part_mb - fs_mb )) -gt "$FS_SLACK_MB" ]; then
    log "filesystem ${fs_mb} MB in a ${part_mb} MB partition — growing it (online)"
    resize2fs "$src"
    log "filesystem grown"
else
    log "root fills the card (${fs_mb} MB) — nothing to do"
fi
