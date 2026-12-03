#!/bin/bash
# Nightly sync — pull latest code and trigger reindex
# Run via cron at 12am: 0 0 * * * /path/to/on-call-assistance/scripts/nightly-sync.sh
#
# ONLY git pull is allowed. No other git write commands (push, checkout, reset, merge, etc.)
#
# Required env vars (set in .env or shell):
#   CODEBASE_REPO_PATH — path to the codebase repo on the host
#   CODEBASE_GIT_BRANCH — branch to pull (default: master)
#   CODEBASE_GIT_REMOTE — git remote host for DNS check (optional, for network resilience)

set -euo pipefail

# cron doesn't inherit shell env — read only the keys we need from .env
# (never `source` it: that executes the file and exports every secret).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
. "$SCRIPT_DIR/common.sh"
ENV_FILE="$PROJECT_ROOT/.env"
mkdir -p "$PROJECT_ROOT/logs"
LOG="$PROJECT_ROOT/logs/nightly-sync.log"
: "${CODEBASE_REPO_PATH:=$(env_get CODEBASE_REPO_PATH)}"
: "${CODEBASE_GIT_BRANCH:=$(env_get CODEBASE_GIT_BRANCH)}"
: "${CODEBASE_GIT_REMOTE:=$(env_get CODEBASE_GIT_REMOTE)}"
: "${API_AUTH_TOKEN:=$(env_get API_AUTH_TOKEN)}"

REPO_PATH="${CODEBASE_REPO_PATH:?CODEBASE_REPO_PATH must be set}"
GIT_BRANCH="${CODEBASE_GIT_BRANCH:-master}"
API_URL="http://localhost:8000"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

log "Starting nightly sync"

# Wait for DNS to be ready (cron may run before network is fully up)
if [[ -n "${CODEBASE_GIT_REMOTE:-}" ]]; then
    for i in $(seq 1 10); do
        if getent hosts "$CODEBASE_GIT_REMOTE" >/dev/null 2>&1; then
            break
        fi
        log "DNS not ready, retrying ($i/10)..."
        sleep 30
    done
fi

# Step 1: Git pull ONLY — verify we're only running 'git pull', nothing else
log "Pulling latest from origin/${GIT_BRANCH}..."
cd "$REPO_PATH"

# Explicitly only run git pull. No checkout, reset, merge, push, rebase, etc.
# Retry up to 3 times in case of transient network issues
GIT_PULL_ERROR=""
for attempt in 1 2 3; do
    if GIT_PULL_ERROR=$(git pull --ff-only origin "$GIT_BRANCH" 2>&1); then
        echo "$GIT_PULL_ERROR"
        break
    fi
    if [[ $attempt -lt 3 ]]; then
        log "Git pull failed (attempt $attempt/3), retrying in 60s..."
        sleep 60
    else
        log "Git pull failed after 3 attempts: $GIT_PULL_ERROR"
        curl -s -X POST "$API_URL/api/index/notify/nightly-sync-failed" \
            -H "Content-Type: application/json" \
            -H "Authorization: Bearer ${API_AUTH_TOKEN:-}" \
            -d "{\"stage\": \"git_pull\", \"error\": \"$(echo "$GIT_PULL_ERROR" | head -c 500 | sed 's/"/\\"/g' | tr '\n' ' ')\"}" || true
        exit 1
    fi
done

log "Git pull complete"

# Step 2: Trigger incremental reindex via API (git diff based, not full rebuild)
# A rebuild already running is a WAIT, not a failure — _REBUILD_MUTEX
# serializes builds and answers 409; racing it must not fail the night.
# INDEXER_MODE=external: the API answers 202 {"job_id": N} and the indexer
# process runs the ingest. Poll GET /api/index/jobs/N until it is done or
# failed, then hand the outcome to the same checks as the synchronous path
# (done -> the job's result; failed -> {"error": ...}).
json_field() {  # json_field <key> — top-level string/number field from stdin
    python3 -c 'import json,sys
try:
    v = json.load(sys.stdin).get(sys.argv[1])
except Exception:
    v = None
print("" if v is None else (v if isinstance(v, str) else json.dumps(v)))' "$1"
}
wait_for_job() {  # wait_for_job <job_id> — prints the final outcome JSON
    local job_id="$1" deadline=$(( $(date +%s) + 14400 )) job status
    while [[ $(date +%s) -lt $deadline ]]; do
        job=$(curl -s --max-time 30 -H "Authorization: Bearer ${API_AUTH_TOKEN:-}" "$API_URL/api/index/jobs/$job_id" 2>&1) || true
        status=$(echo "$job" | json_field status)
        case "$status" in
            done) echo "$job" | json_field result; return 0 ;;
            failed) echo "$job" | python3 -c 'import json,sys; print(json.dumps({"error": json.load(sys.stdin).get("error") or "job failed"}))'; return 0 ;;
        esac
        sleep 60
    done
    echo "{\"error\": \"index job $job_id did not finish within 4h\"}"
}

log "Triggering incremental reindex..."
MAX_WAITS=10
for attempt in $(seq 1 "$MAX_WAITS"); do
    RESPONSE=$(curl -s --max-time 14400 -X POST -H "Authorization: Bearer ${API_AUTH_TOKEN:-}" "$API_URL/api/index/ingest" 2>&1) || true
    JOB_ID=$(echo "$RESPONSE" | json_field job_id)
    if [[ "$JOB_ID" =~ ^[0-9]+$ ]]; then
        log "Ingest queued as index job $JOB_ID (external indexer) — waiting for it"
        RESPONSE=$(wait_for_job "$JOB_ID")
    fi
    log "Reindex response (attempt $attempt/$MAX_WAITS): $RESPONSE"

    if ! echo "$RESPONSE" | grep -qE '"detail"|"error"'; then
        break
    fi
    if echo "$RESPONSE" | grep -qiE 'rebuild is already in progress|RebuildInProgress'; then
        log "Another rebuild is running — waiting 3 min before retry"
        sleep 180
        continue
    fi

    # an error response is a FAILED sync, not a completed one — the 2026-10-07
    # placeholder-mismatch bug logged "Nightly sync complete" over an error body
    # and nobody was alerted
    log "INCREMENTAL REINDEX FAILED — error in response"
    SAFE_RESP=$(echo "$RESPONSE" | head -c 400 | sed 's/&/\&amp;/g; s/</\&lt;/g')
    send_alert "[codegraph ALERT] Nightly incremental reindex FAILED" \
        "The incremental ingest returned an error — the index stays behind HEAD until fixed. Response: <pre>${SAFE_RESP}</pre>" >> "$LOG" 2>&1 || true
    exit 1
done

# Exhausted the waits and the rebuild is still running: deferred, not failed.
# Ingest is commit-pointer based — the next run catches up automatically.
if echo "$RESPONSE" | grep -qiE 'rebuild is already in progress|RebuildInProgress'; then
    log "Deferred: a rebuild ran all night — skipping (not a failure, next run catches up)"
    exit 0
fi

log "Nightly sync complete"
