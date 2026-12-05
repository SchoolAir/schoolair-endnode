#!/usr/bin/env bash
# schoolair_rollback.sh — offline-only restore for a broken OTA update.
#
# Deployed to ~/schoolair_rollback.sh — deliberately OUTSIDE ~/schoolair/,
# since it has to survive even when the app directory itself is what's
# broken. Uses only local file operations (the same backup store
# schoolair_setup.sh's install_with_backup()/install_dir_with_backup()
# write to): no network, no GitHub, nothing that a broken update could
# have taken down along with everything else.
#
# Two ways it runs:
#
#   sudo schoolair_rollback.sh --restore-now
#       Immediate, unconditional restore. Called by schoolair_setup.sh's
#       own failure trap when an --update run dies partway through.
#
#   schoolair_rollback.sh --check   (via schoolair-update-watchdog.timer,
#                                     runs every 5 min as root)
#       Checks whether a pending update was ever confirmed by a real
#       successful upload (see jobs/ingest.py's _confirm_update_if_pending).
#       If its deadline has passed with no confirmation, restores
#       automatically — no human needed. This is the case that matters
#       most: an update that "succeeds" (exits 0, services start) but
#       silently breaks the device's own ability to signal it's broken,
#       which would otherwise mean no future fix could ever reach it
#       either, since OTA triggering itself is piggybacked on a
#       successful upload.

set -uo pipefail   # not -e: a failed restore of one path shouldn't abort the rest

# Overridable via env for tests/test_ota_rollback.py — production always
# uses the defaults, nothing here changes real behavior on a device.
BACKUP_ROOT="${SCHOOLAIR_BACKUP_ROOT:-/var/backups/schoolair-update}"
BACKUP_MANIFEST="${SCHOOLAIR_BACKUP_MANIFEST:-${BACKUP_ROOT}.manifest}"
PENDING_FILE="${SCHOOLAIR_PENDING_FILE:-/var/lib/schoolair/update-pending.json}"
ROLLED_BACK_FILE="${SCHOOLAIR_ROLLED_BACK_FILE:-/var/lib/schoolair/dev-update-rolled-back}"
# Tells the flower a failed update was rolled back, so it bounces once at its
# next valid reading ("I'm back and fine"; Martin 2026-11-28, Flower-End-node
# PR #6, which deletes the file). On the card, not /run: it must outlive the
# reboot. Written only where the flower is installed.
FLOWER_ROLLBACK_FLAG="${FLOWER_ROLLBACK_FLAG:-/home/admin/flower/rolled-back}"
# The app rewrites this after every sensor read (state.py): a fresh copy means
# the new version runs. How a flower that isn't registered (it uploads
# nothing) confirms its update; see "confirm" below.
LATEST_READING_FILE="${SCHOOLAIR_LATEST_READING_FILE:-/run/schoolair/latest.json}"
LOG_TAG="[schoolair-rollback]"

log() { echo "${LOG_TAG} $*"; }

restore_from_backup() {
    if [ ! -s "$BACKUP_MANIFEST" ]; then
        log "No backup manifest at ${BACKUP_MANIFEST} — nothing to restore."
        return 0
    fi
    local real_path
    while IFS= read -r real_path; do
        [ -n "$real_path" ] || continue
        if [ -e "${BACKUP_ROOT}${real_path}" ]; then
            log "Restoring ${real_path}"
            rm -rf "$real_path"
            cp -a "${BACKUP_ROOT}${real_path}" "$real_path"
        else
            log "WARNING: no backup found for ${real_path} — leaving as-is"
        fi
    done < "$BACKUP_MANIFEST"
}

restart_services() {
    systemctl daemon-reload 2>/dev/null || true
    for svc in sen6x.service schoolair.service schoolair-netwatch.service schoolair-led.service; do
        systemctl restart "$svc" 2>/dev/null || log "WARNING: could not restart ${svc}"
    done
}

do_restore_now() {
    # $1: the pending file to read the versions from (--check passes the copy
    # it claimed; --restore-now uses the live one).
    local pending_src="${1:-$PENDING_FILE}"
    log "Restoring from backup (immediate)…"
    # Remember the version being reverted, so a dev-channel unit's hourly
    # check (schoolair-dev-update) does not install it again next hour.
    local to_version from_version
    to_version="$(python3 -c "import json; print(json.load(open('${pending_src}')).get('to_version', ''))" 2>/dev/null || true)"
    from_version="$(python3 -c "import json; print(json.load(open('${pending_src}')).get('from_version', ''))" 2>/dev/null || true)"
    if [ -n "$to_version" ]; then
        mkdir -p "$(dirname "$ROLLED_BACK_FILE")"
        echo "$to_version" >> "$ROLLED_BACK_FILE"
        log "Recorded ${to_version} as rolled back (${ROLLED_BACK_FILE})"
    fi
    restore_from_backup
    if [ -d "$(dirname "$FLOWER_ROLLBACK_FLAG")" ]; then
        echo "${to_version:-?} -> ${from_version:-?}" > "$FLOWER_ROLLBACK_FLAG" \
            && log "Told the flower (${FLOWER_ROLLBACK_FLAG})" \
            || log "WARNING: could not write ${FLOWER_ROLLBACK_FLAG}"
    fi
    restart_services
    rm -f "$PENDING_FILE" "$pending_src"
    log "Restore complete."
}

# Roll back from --check, unless the update was confirmed meanwhile.
# jobs/ingest.py confirms an update by deleting the pending file, and that can
# happen while a check is running: on unit 26a14, 2026-11-28, the confirmation
# came at 23:00:19 and a check that had started just before read the vanished
# file as "deadline 0" and rolled a working 2.3.31 back at 23:00:21. So the
# check reads one copy of the file, and before restoring it claims the file
# with a rename: if the rename fails, the upload confirmed the update first.
rollback_from_check() {
    local claimed="${PENDING_FILE}.rolling-back"
    if ! mv "$PENDING_FILE" "$claimed" 2>/dev/null; then
        log "Update was confirmed while checking — not rolling back."
        return 0
    fi
    log "$1"
    do_restore_now "$claimed"
}

do_check() {
    # One copy of the pending file for the whole check (see rollback_from_check).
    local pending
    pending="$(cat "$PENDING_FILE" 2>/dev/null)" || return 0   # nothing pending
    [ -n "$pending" ] || return 0
    pj() { PENDING_JSON="$pending" python3 -c "import json, os; d = json.loads(os.environ['PENDING_JSON']); $1" 2>/dev/null; }

    # Active health check, every tick — not just at deadline. Catches a
    # service that crashes later (after the initial post-restart check in
    # schoolair_setup.sh passed), instead of waiting up to the full
    # deadline for a problem that's already visible right now.
    #
    # is-active alone isn't enough — proven live: Type=simple marks a
    # service "active" the instant its process is spawned, even if it
    # crashes moments later, so a genuinely crash-looping service can
    # still read as "active" at any single sampled instant. Compare each
    # service's current restart count against the baseline schoolair_setup.sh
    # recorded in the pending file at update time — any increase since then
    # means it crashed at least once after the update, regardless of
    # whether it happens to be up again right this moment.
    # The services the update held itself to ("watched": sen6x only where it
    # was running before the update); all three for a pending file written
    # before that list existed.
    local svc unhealthy="" baseline now_restarts watched
    watched="$(pj "print(' '.join(d['watched']))")" \
        || watched="sen6x.service schoolair.service schoolair-netwatch.service"
    for svc in $watched; do
        systemctl is-active --quiet "$svc" || unhealthy="${unhealthy} ${svc}(inactive)"
        baseline="$(pj "print(d.get('restart_baseline', {}).get('${svc}', 0))" || echo 0)"
        now_restarts="$(systemctl show "$svc" -p NRestarts --value 2>/dev/null || echo 0)"
        if [ "${now_restarts:-0}" -gt "${baseline:-0}" ] 2>/dev/null; then
            unhealthy="${unhealthy} ${svc}(crash-looping)"
        fi
    done
    if [ -n "$unhealthy" ]; then
        rollback_from_check "Service(s) unhealthy:${unhealthy} — rolling back now, not waiting for the deadline."
        return 0
    fi

    local deadline
    deadline="$(pj "print(d.get('deadline', 0))" || echo 0)"
    local now
    now="$(date +%s)"
    if [ "${deadline%.*}" -gt "$now" ] 2>/dev/null; then
        return 0   # services look healthy and still within the confirmation window
    fi
    # "confirm": "local" (written by schoolair_setup.sh when the flower has no
    # upload token): no upload can ever confirm it, so a healthy deadline (the
    # services were checked above) plus a sensor reading taken by the new
    # version confirms it here. Without this every update of an unregistered
    # flower, the golden-image ones included, rolled itself back.
    if [ "$(pj "print(d.get('confirm', 'upload'))")" = "local" ]; then
        local armed reading_at
        armed="$(pj "print(int(d.get('armed_at', 0)))" || echo 0)"
        reading_at="$(date -r "$LATEST_READING_FILE" +%s 2>/dev/null || echo 0)"
        if [ "${reading_at:-0}" -gt "${armed:-0}" ] 2>/dev/null; then
            rm -f "$PENDING_FILE"
            log "Update confirmed on the flower (not registered: healthy services and a fresh reading) — watchdog disarmed."
            return 0
        fi
        rollback_from_check "Update not confirmed: no sensor reading from the new version by its deadline — rolling back."
        return 0
    fi
    rollback_from_check "Update was never confirmed by a successful upload within its deadline — rolling back."
}

case "${1:-}" in
    --restore-now) do_restore_now ;;
    --check)       do_check ;;
    *) echo "Usage: $0 --restore-now | --check" >&2; exit 2 ;;
esac
