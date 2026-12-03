#!/usr/bin/env bash
# Nightly Postgres backup: pg_dump (gzip) + 7-day retention + RESTORE TEST.
# Postgres is the source of truth (snapshots, feedback, build registry,
# observations) — an unbacked-up source of truth is a promise you can't keep.
#
# The restore test runs after every dump: restores into a scratch database,
# counts rows in the key tables, drops it. An untested backup is a hope,
# not a backup. Every failure (dump, restore, staleness) mails an alert.
#
# Encryption (docs/encryption.md "Backups"): dumps are encrypted with `age`
# to every recipient in BACKUP_AGE_RECIPIENTS (comma list of age1… / ssh
# public keys — list old + new during a recipient rotation). Without
# recipients the script REFUSES to write a dump unless
# BACKUP_ALLOW_PLAINTEXT=1. The restore test decrypts with the identity file
# at BACKUP_AGE_IDENTITY_FILE (host only — never inside a container, never
# next to the dumps). All three are read from .env.

export PATH=/usr/bin:/bin:/usr/local/bin:$HOME/.local/bin
set -euo pipefail
cd /home/adi/repos/on-call-assistance
LOG=logs/backup.log
BACKUP_DIR=backups/postgres
CONTAINER=oncall-postgres
DB=oncall
SCRATCH_DB=oncall_restore_test
KEEP_DAYS=7
. scripts/common.sh
PG_USER="$(env_get POSTGRES_USER)"
PG_USER="${PG_USER:-oncall}"
AGE_RECIPIENTS="$(env_get BACKUP_AGE_RECIPIENTS)"
AGE_IDENTITY="$(env_get BACKUP_AGE_IDENTITY_FILE)"
ALLOW_PLAINTEXT="$(env_get BACKUP_ALLOW_PLAINTEXT)"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }

alert() {
    send_alert "$1" "$2" >> "$LOG" 2>&1 || log "ALERT EMAIL FAILED for: $1"
}

# backups/status/local.status -> backup_last_success_timestamp_seconds{kind="local"}
status_failed() {
    write_backup_status local failed "$1" >> "$LOG" 2>&1 || log "could not write local status file"
}

mkdir -p "$BACKUP_DIR"
STAMP=$(date +%Y%m%d-%H%M%S)

# age recipients -> "-r KEY" args; no recipients = plaintext only if allowed
AGE_ARGS=()
IFS=',' read -r -a _recipients <<< "${AGE_RECIPIENTS:-}"
for rcpt in "${_recipients[@]}"; do
    rcpt="$(printf '%s' "$rcpt" | xargs)"
    [ -n "$rcpt" ] && AGE_ARGS+=(-r "$rcpt")
done
if [ "${#AGE_ARGS[@]}" -gt 0 ]; then
    if ! command -v age >/dev/null 2>&1; then
        log "BACKUP FAILED — BACKUP_AGE_RECIPIENTS set but the age binary is not installed"
        status_failed "age not installed"
        alert "[codegraph ALERT] Postgres backup FAILED" "age is not installed on the host; no dump written at $STAMP. Install age (apt install age)."
        exit 1
    fi
    DUMP="$BACKUP_DIR/oncall-$STAMP.sql.gz.age"
    seal() { age "${AGE_ARGS[@]}"; }
    unseal() { age -d -i "$AGE_IDENTITY"; }
elif [ "${ALLOW_PLAINTEXT:-0}" = "1" ]; then
    log "WARNING: BACKUP_AGE_RECIPIENTS unset — writing a PLAINTEXT dump (BACKUP_ALLOW_PLAINTEXT=1)"
    DUMP="$BACKUP_DIR/oncall-$STAMP.sql.gz"
    seal() { cat; }
    unseal() { cat; }
else
    log "BACKUP REFUSED — BACKUP_AGE_RECIPIENTS unset and BACKUP_ALLOW_PLAINTEXT is not 1"
    status_failed "refused: no BACKUP_AGE_RECIPIENTS"
    alert "[codegraph ALERT] Postgres backup REFUSED (no encryption recipients)" "No dump written at $STAMP: set BACKUP_AGE_RECIPIENTS in .env (see docs/encryption.md), or BACKUP_ALLOW_PLAINTEXT=1 to accept plaintext dumps."
    exit 1
fi

# Staleness check FIRST — independent of whether tonight's dump works, so a
# cron that ran but kept failing (or a dump that hangs) still pages.
if [ "$(find "$BACKUP_DIR" -name "oncall-*.sql.gz*" | wc -l)" -gt 0 ] \
   && [ "$(find "$BACKUP_DIR" -name "oncall-*.sql.gz*" -mmin -1500 | wc -l)" -eq 0 ]; then
    log "STALE — no backup newer than 25h before this run"
    alert "[codegraph ALERT] Postgres backup is stale" "No backup newer than 25h found in $BACKUP_DIR at the start of run $STAMP. Check the backup cron and logs/backup.log."
fi

log "dumping to $DUMP"
# pipefail: a pg_dump / gzip / age failure anywhere fails the pipeline;
# gzip integrity is verified by the restore test (after decryption).
if ! docker exec "$CONTAINER" pg_dump -U "$PG_USER" "$DB" 2>> "$LOG" | gzip | seal > "$DUMP" || [ ! -s "$DUMP" ]; then
    # a partial file would look like a fresh backup to the staleness check
    rm -f "$DUMP"
    log "BACKUP FAILED — pg_dump error"
    status_failed "pg_dump error"
    alert "[codegraph ALERT] Postgres backup FAILED" "pg_dump failed at $STAMP. Check logs/backup.log."
    exit 1
fi

SIZE=$(du -h "$DUMP" | cut -f1)
log "dump complete ($SIZE) — running restore test"

# Restore test: load into a scratch DB and count the tables that matter.
# ON_ERROR_STOP=1 everywhere — a restore that errors halfway is a FAILED
# test, not a pass with fewer rows. The scratch DB is dropped on every exit.
psql_q() { docker exec -i "$CONTAINER" psql -U "$PG_USER" -v ON_ERROR_STOP=1 "$@"; }
drop_scratch() { psql_q -d postgres -q -c "DROP DATABASE IF EXISTS $SCRATCH_DB;" >> "$LOG" 2>&1 || log "could not drop $SCRATCH_DB"; }
restore_failed() {
    log "RESTORE TEST FAILED — $1"
    status_failed "restore test: $1"
    alert "[codegraph ALERT] Postgres restore test FAILED" "Backup $STAMP ($SIZE): $1. The dump is kept but is NOT verified restorable. Check logs/backup.log."
    exit 1
}
trap drop_scratch EXIT

if [ "${#AGE_ARGS[@]}" -gt 0 ] && { [ -z "${AGE_IDENTITY:-}" ] || [ ! -r "$AGE_IDENTITY" ]; }; then
    restore_failed "BACKUP_AGE_IDENTITY_FILE unset or unreadable — the encrypted dump cannot be verified"
fi
psql_q -d postgres -q -c "DROP DATABASE IF EXISTS $SCRATCH_DB;" >> "$LOG" 2>&1 \
    && psql_q -d postgres -q -c "CREATE DATABASE $SCRATCH_DB;" >> "$LOG" 2>&1 \
    || restore_failed "could not create scratch database"
unseal < "$DUMP" 2>> "$LOG" | gunzip -c | psql_q -d "$SCRATCH_DB" -q > /dev/null 2>> "$LOG" \
    || restore_failed "decrypt / psql restore errored (see log)"
COUNTS=$(psql_q -d "$SCRATCH_DB" -t -A 2>> "$LOG" <<SQL
SELECT 'search_feedback:' || COUNT(*) FROM search_feedback
UNION ALL SELECT 'ai_feedback:' || COUNT(*) FROM ai_feedback
UNION ALL SELECT 'symbol_reinforcement:' || COUNT(*) FROM symbol_reinforcement
UNION ALL SELECT 'build_registry:' || COUNT(*) FROM build_registry
UNION ALL SELECT 'code_observations:' || COUNT(*) FROM code_observations
UNION ALL SELECT 'index_snapshot:' || COUNT(*) FROM index_snapshots;
SQL
) || restore_failed "row-count query failed — a key table is missing from the restore"
drop_scratch
trap - EXIT

if echo "$COUNTS" | grep -q "index_snapshot:0"; then
    restore_failed "restored but index_snapshots is empty — the dump may be incomplete"
fi

log "restore test passed: $(echo "$COUNTS" | tr '\n' ' ')"
write_backup_status local ok "$(basename "$DUMP") ($SIZE) restore-tested" >> "$LOG" 2>&1 \
    || log "could not write local status file"

# Retention: keep KEEP_DAYS of dailies.
DELETED=$(find "$BACKUP_DIR" -name "oncall-*.sql.gz*" -mtime +$KEEP_DAYS -print -delete | wc -l)
log "retention: removed $DELETED old dumps"

# Off-host replication with rclone (encrypted *.age files only; verified,
# 30-day remote retention, own alert + status file) — scripts/backup-offsite.sh.
# Enabled by BACKUP_OFFSITE_REMOTE (e.g. b2:bucket/codegraph) in .env. A
# failure there alerts on its own and never fails the local backup.
if [ -n "$(env_get BACKUP_OFFSITE_REMOTE)" ]; then
    log "off-host replication: scripts/backup-offsite.sh $DUMP"
    scripts/backup-offsite.sh "$DUMP" || log "off-host replication FAILED (alerted; see offsite: lines above)"
fi

# Legacy rsync off-site copy — OPTIONAL, disabled by default (prefer
# BACKUP_OFFSITE_REMOTE above: it refuses plaintext, verifies and exports a
# freshness metric).
# Backups on the same machine as Postgres die with the machine. To make them
# protective, copy the nightly dump elsewhere (another tailnet box, a NAS,
# anything you own). Enable in .env:
#   OFFSITE_BACKUP_ENABLED=true
#   OFFSITE_BACKUP_TARGET=host:/remote/path   (any rsync-compatible target;
#                                              SSH key must already work)
# Read via grep (not `source .env`) so unrelated .env content can never
# break the backup path.
OFFSITE_BACKUP_ENABLED=$(env_get OFFSITE_BACKUP_ENABLED)
OFFSITE_BACKUP_TARGET=$(env_get OFFSITE_BACKUP_TARGET)
if [ "${OFFSITE_BACKUP_ENABLED:-false}" = "true" ] && [ -n "${OFFSITE_BACKUP_TARGET:-}" ]; then
    log "off-site copy to $OFFSITE_BACKUP_TARGET"
    COPIED=""
    for attempt in 1 2 3; do
        if rsync -az --timeout=120 "$DUMP" "$OFFSITE_BACKUP_TARGET/"; then
            COPIED="ok"
            break
        fi
        log "off-site copy failed (attempt $attempt/3)"
        sleep 20
    done
    if [ -z "$COPIED" ]; then
        log "OFF-SITE COPY FAILED after 3 attempts"
        alert "[codegraph ALERT] Off-site backup copy FAILED" "Backup $STAMP ($SIZE) could not be copied to $OFFSITE_BACKUP_TARGET after 3 attempts. Local dump is intact; check network/SSH to the target."
    else
        # retention on the remote mirrors local (best effort, non-fatal)
        ssh "${OFFSITE_BACKUP_TARGET%%:*}" \
            "find '${OFFSITE_BACKUP_TARGET#*:}' -name 'oncall-*.sql.gz*' -mtime +$KEEP_DAYS -delete" \
            >> "$LOG" 2>&1 || log "remote retention skipped (non-fatal)"
        log "off-site copy complete"
    fi
fi

log "backup cycle complete"
