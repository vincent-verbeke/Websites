#!/usr/bin/env bash
# PC-A only: push workspace to PC-B, but ONLY when local OpenViking is healthy.
set -u

LOCAL_HEALTH="http://127.0.0.1:1933/health"
SRC="/var/lib/openviking/workspace/"
DST="<PC_B_SSH_USER>@<PC_B_IP>:/var/lib/openviking/workspace/"
LOG_TAG="ov-sync"

# Health gate: never sync empty/corrupt state from an unhealthy PC-A.
if ! curl -fsS --connect-timeout 1 --max-time 3 "$LOCAL_HEALTH" >/dev/null 2>&1; then
    logger -t "$LOG_TAG" "SKIP: local OpenViking unhealthy, not syncing"
    exit 0
fi

# Non-blocking: skip if a previous sync is still running.
mkdir -p /tmp/ov-sync
exec 9>/tmp/ov-sync/ov-sync.lock
flock -n 9 || exit 0

# Sync key: PC-A openviking user -> PC-B (installed by setup.sh)
RSYNC_RSH="ssh -i /var/lib/openviking/.ssh/id_ed25519 -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=5"

rsync -az --delete --timeout=30 -e "$RSYNC_RSH" "$SRC" "$DST" && \
    logger -t "$LOG_TAG" "sync ok" || \
    logger -t "$LOG_TAG" "rsync failed (rc=$?)"
