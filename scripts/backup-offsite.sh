#!/usr/bin/env bash
# Off-host replication of the ENCRYPTED Postgres dumps with rclone.
#
#   scripts/backup-offsite.sh [backups/postgres/oncall-<stamp>.sql.gz.age ...]
#
# With no arguments it uploads the newest local dump. backup-postgres.sh calls
# it with tonight's dump after the restore test passes whenever
# BACKUP_OFFSITE_REMOTE is set. Steps, per file:
#   1. refuse anything that is not a regular, non-empty file named *.age
#      whose content starts with an age header (a renamed plaintext dump is
#      refused too) — the remote only ever sees ciphertext;
#   2. rclone copyto <file> <remote>/postgres/<name> (retries built in);
#   3. verify: `rclone check --one-way` (hash where local+remote share one —
#      B2 sha1, S3/GCS md5 — else size; BACKUP_OFFSITE_VERIFY=download
#      downloads and compares bytes) AND an explicit remote size == local size;
# then prunes remote dumps older than BACKUP_OFFSITE_KEEP_DAYS (default 30),
# and writes backups/status/offsite.status, which the backend exports as
# backup_last_success_timestamp_seconds{kind="offsite"} (Grafana alerts when
# it is older than 26h). Every failure mails an alert via send_alert.
#
# .env keys (read with env_get, never sourced):
#   BACKUP_OFFSITE_REMOTE        rclone remote + path, e.g. b2:my-bucket/codegraph
#                                (configure the remote once with `rclone config`)
#   BACKUP_OFFSITE_KEEP_DAYS     remote retention in days (default 30)
#   BACKUP_OFFSITE_RCLONE_CONFIG optional path to rclone.conf (default: rclone's own)
#   BACKUP_OFFSITE_VERIFY        hash (default) | download
# See docs/operations.md "Backups" and docs/encryption.md "Backups".

export PATH=/usr/bin:/bin:/usr/local/bin:$HOME/.local/bin
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
. scripts/common.sh
LOG=logs/backup.log
BACKUP_DIR=backups/postgres
mkdir -p logs

REMOTE="$(env_get BACKUP_OFFSITE_REMOTE)"
KEEP_DAYS="$(env_get BACKUP_OFFSITE_KEEP_DAYS)"
KEEP_DAYS="${KEEP_DAYS:-30}"
RCLONE_CONF="$(env_get BACKUP_OFFSITE_RCLONE_CONFIG)"
VERIFY="$(env_get BACKUP_OFFSITE_VERIFY)"
VERIFY="${VERIFY:-hash}"
[ -n "$RCLONE_CONF" ] && export RCLONE_CONFIG="$RCLONE_CONF"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] offsite: $*" >> "$LOG"; }

fail() {
    log "OFF-SITE BACKUP FAILED — $1"
    write_backup_status offsite failed "$1" >> "$LOG" 2>&1 || log "could not write offsite status file"
    send_alert "[codegraph ALERT] Off-site backup FAILED" \
        "Off-site replication to ${REMOTE:-<unset>} failed: $1. The local encrypted dumps are intact. Check logs/backup.log." \
        >> "$LOG" 2>&1 || log "ALERT EMAIL FAILED for: $1"
    exit 1
}

[ -n "$REMOTE" ] || fail "BACKUP_OFFSITE_REMOTE is not set in .env"
case "$REMOTE" in *:*) ;; *) fail "BACKUP_OFFSITE_REMOTE='$REMOTE' is not an rclone remote (expected name:bucket/path)" ;; esac
case "$KEEP_DAYS" in ''|*[!0-9]*) fail "BACKUP_OFFSITE_KEEP_DAYS='$KEEP_DAYS' is not a whole number of days" ;; esac
[ "$KEEP_DAYS" -ge 1 ] || fail "BACKUP_OFFSITE_KEEP_DAYS must be >= 1"
command -v rclone >/dev/null 2>&1 || fail "rclone is not installed on the host (https://rclone.org/install/)"

# one run at a time (cron + a manual run must not prune under each other)
if command -v flock >/dev/null 2>&1; then
    exec 9> logs/backup-offsite.lock
    flock -n 9 || { log "another off-site run holds the lock — skipping"; exit 0; }
fi

DEST="${REMOTE%/}/postgres"
RCLONE_OPTS=(--retries 3 --low-level-retries 10 --contimeout 60s --timeout 300s)

if [ "$#" -eq 0 ]; then
    NEWEST="$(ls -1t "$BACKUP_DIR"/oncall-*.sql.gz.age 2>/dev/null | head -n1 || true)"
    [ -n "$NEWEST" ] || fail "no encrypted dump (oncall-*.sql.gz.age) found in $BACKUP_DIR"
    set -- "$NEWEST"
fi

is_age_file() {
    local header
    header="$(head -c 34 "$1" 2>/dev/null | tr -d '\0' || true)"
    case "$header" in
        "age-encryption.org/v1"*|"-----BEGIN AGE ENCRYPTED FILE-----"*) return 0 ;;
        *) return 1 ;;
    esac
}

UPLOADED=()
TOTAL_BYTES=0
for f in "$@"; do
    name="$(basename "$f")"
    case "$name" in
        *.age) ;;
        *) fail "refusing to upload '$f': only age-encrypted files (*.age) leave the host" ;;
    esac
    { [ -f "$f" ] && [ ! -L "$f" ] && [ -s "$f" ]; } || fail "refusing to upload '$f': not a regular non-empty file"
    is_age_file "$f" || fail "refusing to upload '$f': named *.age but has no age header (plaintext?)"

    local_bytes="$(wc -c < "$f" | tr -d ' ')"
    log "uploading $name ($local_bytes bytes) to $DEST"
    rclone copyto "$f" "$DEST/$name" "${RCLONE_OPTS[@]}" >> "$LOG" 2>&1 \
        || fail "rclone copyto $name -> $DEST failed"

    check_opts=(--one-way --include "/$name")
    [ "$VERIFY" = "download" ] && check_opts+=(--download)
    rclone check "$(dirname "$f")" "$DEST" "${check_opts[@]}" "${RCLONE_OPTS[@]}" >> "$LOG" 2>&1 \
        || fail "verification (rclone check, $VERIFY) of $name on $DEST failed"
    remote_bytes="$(rclone size --json "$DEST/$name" "${RCLONE_OPTS[@]}" 2>> "$LOG" \
        | sed -n 's/.*"bytes":[[:space:]]*\([0-9][0-9]*\).*/\1/p' || true)"
    [ "$remote_bytes" = "$local_bytes" ] \
        || fail "size mismatch for $name: local $local_bytes bytes, remote '${remote_bytes:-?}'"
    log "verified $name on $DEST ($VERIFY)"
    UPLOADED+=("$name")
    TOTAL_BYTES=$((TOTAL_BYTES + local_bytes))
done

# Retention — only after every upload above verified. rclone judges age by
# the object's modtime (preserved from the local file on upload).
PRUNE_NOTE="pruned >${KEEP_DAYS}d"
if ! rclone delete "$DEST" --min-age "${KEEP_DAYS}d" --include "oncall-*.sql.gz.age" \
        "${RCLONE_OPTS[@]}" >> "$LOG" 2>&1; then
    PRUNE_NOTE="PRUNE FAILED"
    log "remote retention (rclone delete --min-age ${KEEP_DAYS}d) failed — uploads are fine"
    send_alert "[codegraph ALERT] Off-site backup retention FAILED" \
        "Upload of ${UPLOADED[*]} to $DEST verified, but pruning dumps older than ${KEEP_DAYS}d failed. Remote storage will grow until fixed. Check logs/backup.log." \
        >> "$LOG" 2>&1 || log "ALERT EMAIL FAILED for: retention"
fi

write_backup_status offsite ok "${UPLOADED[*]} ($TOTAL_BYTES bytes) -> $DEST; $PRUNE_NOTE" >> "$LOG" 2>&1 \
    || log "could not write offsite status file"
log "off-site replication complete: ${UPLOADED[*]} -> $DEST ($PRUNE_NOTE)"
