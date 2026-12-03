#!/usr/bin/env bash
# Shared helpers for the cron/ops scripts. Source it, don't run it:
#   . "$(dirname "${BASH_SOURCE[0]}")/common.sh"
#
# env_get    — read ONE key from .env without executing the file. `source .env`
#              runs whatever is in it as shell (and exports every secret to
#              every child process); a stray line can break or hijack a cron job.
# send_alert — mail via the backend container. Subject/body travel as env vars
#              and are read with os.environ — never spliced into Python source.

# env_get KEY [FILE]  — prints the last KEY=value in FILE (default: $ENV_FILE,
# else ./.env). Strips one pair of surrounding quotes and a trailing CR.
env_get() {
    local key="$1" file="${2:-${ENV_FILE:-.env}}" line val
    [ -f "$file" ] || return 0
    line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$file" 2>/dev/null | tail -n1)" || return 0
    [ -n "$line" ] || return 0
    val="${line#*=}"
    val="${val%$'\r'}"
    case "$val" in
        \"*\") val="${val#\"}"; val="${val%\"}" ;;
        \'*\') val="${val#\'}"; val="${val%\'}" ;;
    esac
    printf '%s' "$val"
}

# send_alert SUBJECT BODY_HTML  — returns non-zero if the mail was not sent.
send_alert() {
    SUBJECT="$1" BODY="<div>$2</div>" docker exec -e SUBJECT -e BODY "${BACKEND_CONTAINER:-oncall-backend}" python -c '
import os, sys
from app.core.notifications import send_email
sys.exit(0 if send_email(subject=os.environ["SUBJECT"], body_html=os.environ["BODY"]) else 1)
'
}

# write_backup_status KIND ok|failed [DETAIL]  — record a backup outcome in
# ${BACKUP_STATUS_DIR:-backups/status}/KIND.status (key=value lines). The
# backend reads it (./backups is mounted ro at /backups) and exports
# backup_last_success_timestamp_seconds{kind} / backup_last_attempt_ok{kind}.
# A failure keeps the previous last_success_ts. Written atomically (tmp + mv)
# and world-readable (the container user is not the host user).
write_backup_status() {
    local kind="$1" status="$2" detail="${3:-}" dir="${BACKUP_STATUS_DIR:-backups/status}"
    local now prev_success="" file tmp
    now="$(date +%s)"
    file="$dir/$kind.status"
    mkdir -p "$dir" || return 1
    chmod 755 "$dir" 2>/dev/null || true
    if [ -f "$file" ]; then
        prev_success="$(grep -E '^last_success_ts=[0-9]+$' "$file" | tail -n1 | cut -d= -f2 || true)"
    fi
    if [ "$status" = "ok" ]; then prev_success="$now"; fi
    detail="$(printf '%s' "$detail" | tr '\n\r' '  ' | cut -c1-300)"
    tmp="$(mktemp "$dir/.$kind.status.XXXXXX")" || return 1
    {
        echo "last_attempt_ts=$now"
        echo "last_status=$status"
        if [ -n "$prev_success" ]; then echo "last_success_ts=$prev_success"; fi
        echo "detail=$detail"
    } > "$tmp"
    chmod 644 "$tmp"
    mv -f "$tmp" "$file"
}

# codegraph_repos_tsv JSON — one line per CODEGRAPH_REPOS entry:
#   name<TAB>container_path<TAB>branch<TAB>languages<TAB>scip_dir
# Empty JSON prints nothing (single-repo mode). The JSON travels as an env
# var and is parsed by python3 — never spliced into shell or Python source.
codegraph_repos_tsv() {
    REPOS_JSON="$1" python3 -c '
import json, os, re, sys
raw = os.environ.get("REPOS_JSON", "").strip()
if not raw:
    sys.exit(0)
repos = json.loads(raw)
if not isinstance(repos, list):
    sys.exit("CODEGRAPH_REPOS must be a JSON list")
for r in repos:
    name = str(r.get("name") or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", name):
        sys.exit(f"invalid repo name {name!r} in CODEGRAPH_REPOS")
    fields = [name, str(r.get("path") or ""), str(r.get("branch") or "main"),
              str(r.get("languages") or ""), str(r.get("scip_dir") or "")]
    if any(c in f for f in fields for c in "\t\n\r"):
        sys.exit("control characters in CODEGRAPH_REPOS")
    print("\t".join(fields))
'
}

# repo_host_path CONTAINER_PATH — host checkout behind a container repo path:
# /repos/codebase -> $CODEBASE_REPO_PATH, /repos/all/<dir> -> $CODEBASE_REPOS_DIR/<dir>
# (the docker-compose.yml mounts). Anything else, or a path with "..", fails.
repo_host_path() {
    local p="$1"
    case "$p" in
        *..*) echo "repo path $p must not contain '..'" >&2; return 1 ;;
        /repos/codebase) printf '%s' "${CODEBASE_REPO_PATH:?CODEBASE_REPO_PATH must be set}" ;;
        /repos/codebase/*) printf '%s/%s' "${CODEBASE_REPO_PATH:?CODEBASE_REPO_PATH must be set}" "${p#/repos/codebase/}" ;;
        /repos/all/*) printf '%s/%s' "${CODEBASE_REPOS_DIR:?set CODEBASE_REPOS_DIR (host dir mounted at /repos/all)}" "${p#/repos/all/}" ;;
        *) echo "repo path $p is not under /repos/codebase or /repos/all (see docker-compose.yml)" >&2; return 1 ;;
    esac
}
