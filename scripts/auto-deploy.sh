#!/usr/bin/env bash
# Stateless auto-deploy — cron every minute.
# Deploys when the built image (on-call-assistance-backend:latest) differs
# from the running container's image. The image diff IS the state; the only
# file state is a lock and the id of the last REJECTED image (so a bad build
# is tested/alerted once, not every minute).
#
# The image that ships is the exact image ID that passed the test gate:
# compose is pointed at an ID-pinned tag (BACKEND_IMAGE), so a build landing
# on :latest mid-run cannot slip in untested.
#
# Failed health or failed smoke -> automatic rollback to last-good + alert.
#
# Manual rollback (any time): BACKEND_IMAGE=on-call-assistance-backend:last-good \
#                                 docker compose up -d --no-build backend

export PATH=/usr/bin:/bin:/usr/local/bin:$HOME/.local/bin
set -u
cd /home/adi/repos/on-call-assistance || exit 1
LOG=logs/auto-deploy.log
IMAGE=on-call-assistance-backend
REJECTED=logs/.auto-deploy-rejected
. scripts/common.sh

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }

# One run at a time — a test gate + health wait outlasts the cron minute.
exec 9>logs/.auto-deploy.lock
flock -n 9 || exit 0

host_notify() {
    # Fallback when the backend container can't send (it may be the thing
    # that is down). Reads only the SMTP keys — .env is never sourced.
    SMTP_HOST="$(env_get SMTP_HOST)" SMTP_PORT="$(env_get SMTP_PORT)" \
    SMTP_USER="$(env_get SMTP_USER)" SMTP_PASSWORD="$(env_get SMTP_PASSWORD)" \
    SMTP_FROM="$(env_get SMTP_FROM)" SMTP_TO="$(env_get SMTP_TO)" \
    python3 - "$1" "$2" <<'PYEOF' || log "ALERT EMAIL FAILED for: $1"
import json, os, smtplib, sys, time
from email.mime.text import MIMEText
subject, body = sys.argv[1], sys.argv[2]
m = MIMEText(f"<div>{body}</div>", "html")
m["Subject"] = subject
m["From"] = os.environ["SMTP_FROM"]
m["To"] = ", ".join(json.loads(os.environ["SMTP_TO"]))
last_exc = None
for attempt in range(3):
    try:
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT") or 587), timeout=30) as s:
            s.starttls()
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            s.send_message(m)
        sys.exit(0)
    except Exception as exc:
        last_exc = exc
        print(f"host_notify attempt {attempt + 1}/3 failed: {exc}", file=sys.stderr)
        time.sleep(20)
print(f"host_notify gave up after 3 attempts: {last_exc}", file=sys.stderr)
sys.exit(1)
PYEOF
}

notify() {
    send_alert "$1" "$2" >> "$LOG" 2>&1 || host_notify "$1" "$2"
}

# deploy_image REF — recreate the backend from REF (no build), wait up to
# 180s for health (start_period is 120s). Returns 0 when healthy.
deploy_image() {
    BACKEND_IMAGE="$1" docker compose up -d --no-build backend >> "$LOG" 2>&1 || return 1
    for _ in $(seq 1 36); do
        sleep 5
        [ "$(docker inspect oncall-backend --format '{{.State.Health.Status}}' 2>/dev/null)" = "healthy" ] && return 0
    done
    return 1
}

rollback() {
    # $1 = why. Puts the previous image back and remembers the bad one.
    echo "$LATEST_ID" > "$REJECTED"
    log "ROLLING BACK $SHA ($1) to last-good"
    if deploy_image "$IMAGE:last-good"; then
        log "rollback to last-good healthy"
        notify "[codegraph ALERT] Auto-deploy rolled back: $SHA" "$1 after deploying <code>$SHA</code>. Rolled back automatically to <code>$IMAGE:last-good</code> (healthy). The rejected image stays tagged <code>$IMAGE:$SHA</code> and will not be retried until a new image is built. See auto-deploy.log."
    else
        log "ROLLBACK FAILED — last-good also unhealthy"
        notify "[codegraph ALERT] Auto-deploy rollback FAILED: $SHA" "$1 after deploying <code>$SHA</code>, and the rollback to <code>$IMAGE:last-good</code> did not become healthy either. Manual intervention required. See auto-deploy.log."
    fi
}

# Only act on a running container — the watchdog owns healing other states.
STATE=$(docker inspect oncall-backend --format '{{.State.Status}}' 2>/dev/null) || exit 0
[ "$STATE" = "running" ] || exit 0

LATEST_ID=$(docker inspect --type image "$IMAGE:latest" --format '{{.Id}}' 2>/dev/null) || exit 0
RUNNING_ID=$(docker inspect oncall-backend --format '{{.Image}}')
[ "$LATEST_ID" != "$RUNNING_ID" ] || exit 0
# Already tested/deployed and rejected — wait for a new build.
[ "$(cat "$REJECTED" 2>/dev/null)" != "$LATEST_ID" ] || exit 0

# Never deploy mid-indexing — a container restart loses build progress.
# Patterns match all three indexing paths: full rebuild, incremental, semantic.
if docker logs oncall-backend --since 10m 2>&1 | grep -qE "Embedded and inserted|Rebuilding semantic index|Building new graph|Indexed batch|Incremental reindex|Build FAILED"; then
    log "new image waiting, indexing in progress — deferring"
    exit 0
fi

SHA=$(git rev-parse --short=8 HEAD)

# Pin the candidate by ID before testing: everything below uses this tag,
# never :latest, so the image that ships is the image that was tested.
docker tag "$LATEST_ID" "$IMAGE:$SHA"

# Full test gate BEFORE deploying — the suite runs in a network-none
# container against the candidate image + checked-out tree. Tests fail -> no deploy.
if ! CODEGRAPH_TEST_IMAGE="$LATEST_ID" ./scripts/run-tests.sh tests/unit -q >> "$LOG" 2>&1; then
    echo "$LATEST_ID" > "$REJECTED"
    log "TESTS FAILED for $SHA — NOT deploying; image remains built but unused"
    notify "[codegraph ALERT] Tests failed, deploy blocked: $SHA" "Unit suite failed against the new image. <code>$IMAGE:$SHA</code> was NOT deployed — the running container is unchanged. See auto-deploy.log for failures."
    exit 1
fi

log "deploying $SHA ($LATEST_ID)"
docker tag "$RUNNING_ID" "$IMAGE:last-good"

if ! deploy_image "$IMAGE:$SHA"; then
    log "DEPLOY $SHA FAILED — unhealthy after 180s"
    rollback "Container UNHEALTHY after 180s"
    exit 1
fi

# Functional smoke — health alone missed make_decision dying, flat scores,
# and stats drift. A failed smoke never stays deployed: roll back.
if python3 /home/adi/repos/on-call-assistance/scripts/smoke.py >> "$LOG" 2>&1; then
    docker tag "$LATEST_ID" "$IMAGE:last-good"
    log "deployed $SHA clean (smoke passed)"
    notify "[codegraph] Auto-deploy: $SHA" "Deployed <code>$SHA</code> — healthy, smoke passed. Tagged <code>$IMAGE:$SHA</code> and updated <code>last-good</code>."
else
    log "SMOKE FAILED for $SHA"
    rollback "Functional smoke FAILED (see smoke output in auto-deploy.log)"
    exit 1
fi
