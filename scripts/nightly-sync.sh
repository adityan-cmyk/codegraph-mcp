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
#
# Multi-repo (CODEGRAPH_REPOS set in .env): every listed repo is pulled on its
# own "branch" (host checkout via repo_host_path: /repos/codebase ->
# CODEBASE_REPO_PATH, /repos/all/<dir> -> CODEBASE_REPOS_DIR/<dir>) and synced
# with POST /api/index/ingest?repo=<name> against its own last indexed
# commit. One repo failing does not stop the others; the run exits 1.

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
: "${CODEGRAPH_REPOS:=$(env_get CODEGRAPH_REPOS)}"
: "${CODEBASE_REPOS_DIR:=$(env_get CODEBASE_REPOS_DIR)}"

# (name, host path, branch) per repo. Single-repo mode: one entry, no name.
REPO_NAMES=()
REPO_PATHS=()
REPO_BRANCHES=()
if [[ -n "${CODEGRAPH_REPOS:-}" ]]; then
    REPOS_TSV=$(codegraph_repos_tsv "$CODEGRAPH_REPOS")
    while IFS=$'\t' read -r r_name r_path r_branch _r_langs _r_scip; do
        [[ -n "$r_name" ]] || continue
        host_path=$(repo_host_path "$r_path") || exit 1
        REPO_NAMES+=("$r_name")
        REPO_PATHS+=("$host_path")
        REPO_BRANCHES+=("${r_branch:-main}")
    done <<< "$REPOS_TSV"
    [[ ${#REPO_NAMES[@]} -gt 0 ]] || { echo "CODEGRAPH_REPOS is set but lists no repos" >&2; exit 1; }
else
    REPO_NAMES=("")
    REPO_PATHS=("${CODEBASE_REPO_PATH:?CODEBASE_REPO_PATH must be set}")
    REPO_BRANCHES=("${CODEBASE_GIT_BRANCH:-master}")
fi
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
# pull_repo PATH BRANCH LABEL — returns 1 (after alerting) when the pull fails
pull_repo() {
    local repo_path="$1" git_branch="$2" label="$3"
    log "Pulling latest from origin/${git_branch}${label:+ ($label)}..."
    cd "$repo_path"

    # Explicitly only run git pull. No checkout, reset, merge, push, rebase, etc.
    # Retry up to 3 times in case of transient network issues
    GIT_PULL_ERROR=""
    for attempt in 1 2 3; do
        if GIT_PULL_ERROR=$(git pull --ff-only origin "$git_branch" 2>&1); then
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
                -d "{\"stage\": \"git_pull${label:+ $label}\", \"error\": \"$(echo "$GIT_PULL_ERROR" | head -c 500 | sed 's/"/\\"/g' | tr '\n' ' ')\"}" || true
            return 1
        fi
    done

    log "Git pull complete"
}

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

# run_ingest QUERY LABEL — 0 synced/deferred, 1 failed (alert sent)
run_ingest() {
    local query="$1" label="$2"
    log "Triggering incremental reindex${label:+ ($label)}..."
    MAX_WAITS=10
    for attempt in $(seq 1 "$MAX_WAITS"); do
        RESPONSE=$(curl -s --max-time 14400 -X POST -H "Authorization: Bearer ${API_AUTH_TOKEN:-}" "$API_URL/api/index/ingest${query}" 2>&1) || true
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
        send_alert "[codegraph ALERT] Nightly incremental reindex FAILED${label:+ ($label)}" \
            "The incremental ingest returned an error — the index stays behind HEAD until fixed. Response: <pre>${SAFE_RESP}</pre>" >> "$LOG" 2>&1 || true
        return 1
    done

    # Exhausted the waits and the rebuild is still running: deferred, not failed.
    # Ingest is commit-pointer based — the next run catches up automatically.
    if echo "$RESPONSE" | grep -qiE 'rebuild is already in progress|RebuildInProgress'; then
        log "Deferred: a rebuild ran all night — skipping (not a failure, next run catches up)"
    fi
    return 0
}

FAILED=0
for i in "${!REPO_NAMES[@]}"; do
    name="${REPO_NAMES[$i]}"
    if ! pull_repo "${REPO_PATHS[$i]}" "${REPO_BRANCHES[$i]}" "$name"; then
        FAILED=1
        continue
    fi
    # Step 2: Trigger incremental reindex via API (git diff based, not full rebuild)
    if ! run_ingest "${name:+?repo=$name}" "$name"; then
        FAILED=1
    fi
done
if [[ $FAILED -ne 0 ]]; then
    exit 1
fi

log "Nightly sync complete"
