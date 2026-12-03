#!/usr/bin/env bash
# One-shot: wait for the current index build to finish, then hand the pending
# backend image to auto-deploy.sh (test gate -> deploy -> smoke -> rollback).
#
# Only log lines written AFTER this watcher started count — an old
# "reindex complete" line must not trigger a deploy mid-build.
# Build FAILED or the 90-min timeout -> alert, no deploy (a stalled or broken
# build is exactly when a human should look before anything restarts).

set -u
cd /home/adi/repos/on-call-assistance || exit 1
LOG=logs/auto-deploy.log
. scripts/common.sh
START="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "[$(date)] watcher started (watching logs since $START)" >> "$LOG"

for _ in $(seq 1 90); do
    RECENT="$(docker logs oncall-backend --since "$START" 2>&1)"
    if printf '%s' "$RECENT" | grep -q "Build FAILED"; then
        echo "[$(date)] build FAILED — not deploying" >> "$LOG"
        send_alert "[codegraph ALERT] Build failed — pending deploy held" \
            "The index build the post-build deploy watcher was waiting on FAILED. The pending backend image was NOT deployed. Check the backend logs, then run <code>scripts/auto-deploy.sh</code> by hand." >> "$LOG" 2>&1 || true
        exit 1
    fi
    if printf '%s' "$RECENT" | grep -q "Incremental reindex complete"; then
        echo "[$(date)] build finished — handing off to auto-deploy.sh (test gate)" >> "$LOG"
        exec ./scripts/auto-deploy.sh
    fi
    sleep 60
done

echo "[$(date)] 90-min timeout — NOT deploying" >> "$LOG"
send_alert "[codegraph ALERT] Build watcher timed out — pending deploy held" \
    "No build completion seen in 90 minutes. The pending backend image was NOT deployed. Check whether the build stalled, then run <code>scripts/auto-deploy.sh</code> by hand." >> "$LOG" 2>&1 || true
exit 1
