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
