#!/usr/bin/env bash
# Pull the latest pipeline app from GitHub and restart it if anything changed.
# Run by pipeline-autoupdate.timer every 15 minutes (as thomas_1155).
set -euo pipefail
REPO="${REPO:-$HOME/arm/pipeline-app}"
COMPOSE_DIR="${COMPOSE_DIR:-$HOME/arm}"
cd "$REPO"

git fetch --quiet origin main
OLD=$(git rev-parse HEAD)
NEW=$(git rev-parse origin/main)
[ "$OLD" = "$NEW" ] && exit 0

# check the new version compiles before switching to it
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
git show "$NEW:app/server.py" > "$TMP/server.py"
if ! python3 -m py_compile "$TMP/server.py"; then
  logger -t pipeline-update "new version $(git rev-parse --short "$NEW") doesn't compile - staying on $(git rev-parse --short "$OLD")"
  exit 1
fi

# GitHub is the source of truth: drop any local edits (e.g. from an old upload-update)
git reset --quiet --hard "$NEW"

if git diff --quiet "$OLD" "$NEW" -- Dockerfile; then
  docker restart pipeline >/dev/null           # code is bind-mounted, a restart is enough
else
  (cd "$COMPOSE_DIR" && docker compose up -d --build pipeline)   # new system packages
fi
logger -t pipeline-update "updated $(git rev-parse --short "$OLD") -> $(git rev-parse --short "$NEW") (v$(cat app/VERSION))"
echo "updated to v$(cat app/VERSION)"
