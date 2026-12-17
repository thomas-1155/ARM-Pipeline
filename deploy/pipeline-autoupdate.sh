#!/usr/bin/env bash
# Pull the app from GitHub, restart it if changed (timer: 15 min; also app/.update-request).
# Waits while the app's app/.busy is fresh (a long job is running).
set -uo pipefail
REPO="${REPO:-$HOME/arm/pipeline-app}"
COMPOSE_DIR="${COMPOSE_DIR:-$HOME/arm}"
STATUS="$REPO/app/.update-status.json"
cd "$REPO" || exit 1
rm -f app/.update-request

status() {  # result, message
  printf '{"checked": %s, "result": "%s", "local": "%s", "remote": "%s", "message": "%s"}\n' \
    "$(date +%s)" "$1" "$(cat app/VERSION 2>/dev/null)" "${REMOTE_VER:-?}" "$2" > "$STATUS.tmp" && mv "$STATUS.tmp" "$STATUS"
}

if ! git fetch --quiet origin main 2>/tmp/pipeline-update.err; then
  status failed "couldn't reach GitHub: $(tr -d '"\n' < /tmp/pipeline-update.err | cut -c1-150)"
  exit 1
fi
OLD=$(git rev-parse HEAD)
NEW=$(git rev-parse origin/main)
REMOTE_VER=$(git show "$NEW:app/VERSION" 2>/dev/null | tr -d '[:space:]')
if [ "$OLD" = "$NEW" ]; then
  status uptodate "already on the latest version"
  exit 0
fi

# compiles?         
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
git show "$NEW:app/server.py" > "$TMP/server.py"
if ! python3 -m py_compile "$TMP/server.py"; then
  logger -t pipeline-update "new version $(git rev-parse --short "$NEW") doesn't compile - staying on $(git rev-parse --short "$OLD")"
  status failed "v$REMOTE_VER doesn't compile - staying on the current version"
  exit 1
fi

# GitHub wins: drop local edits
[ -f app/.busy ] && [ $(( $(date +%s) - $(stat -c %Y app/.busy) )) -lt 120 ] && { status waiting "v$REMOTE_VER waits for: $(head -c 90 app/.busy | tr -d '"\\\n')"; exit 0; }
git reset --quiet --hard "$NEW"
status updated "updated to v$REMOTE_VER"

if git diff --quiet "$OLD" "$NEW" -- Dockerfile; then
  docker restart -t 30 pipeline >/dev/null 2>&1   # code is bind-mounted, a restart is enough
else
  (cd "$COMPOSE_DIR" && docker compose up -d --build pipeline)   # new system packages
fi

# Never leave the app stopped. A restart can fail half-way (the old process stuck finishing a read from the
# NAS shows up as a "zombie"); keep trying to start it for a few minutes and say so if it still won't come up.
for i in $(seq 1 20); do
  [ "$(docker inspect -f '{{.State.Running}}' pipeline 2>/dev/null)" = "true" ] && break
  sleep 15
  docker start pipeline >/dev/null 2>&1 || (cd "$COMPOSE_DIR" && docker compose up -d pipeline >/dev/null 2>&1)
done
if [ "$(docker inspect -f '{{.State.Running}}' pipeline 2>/dev/null)" != "true" ]; then
  status failed "updated to v$REMOTE_VER but the app wouldn't start again - run: docker start pipeline"
  logger -t pipeline-update "app did not come back after updating to v$REMOTE_VER"
  exit 1
fi
logger -t pipeline-update "updated $(git rev-parse --short "$OLD") -> $(git rev-parse --short "$NEW") (v$REMOTE_VER)"
echo "updated to v$REMOTE_VER"
