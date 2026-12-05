#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_HINT="${MCP_ROOT:-/mnt/oscartv-bitmagnet-disk/instagram-mcp}"
if [[ ! -f "$ROOT_HINT/env.sh" ]]; then
  echo "ERROR: env.sh not found at: $ROOT_HINT/env.sh" >&2
  exit 1
fi
# shellcheck disable=SC1090
source "$ROOT_HINT/env.sh"
ROOT="${MCP_ROOT:?MCP_ROOT was not set by env.sh}"
POINTER="$ROOT/backups/proxy-target-pool-latest"

if [[ ! -f "$POINTER" ]]; then
  echo "ERROR: no proxy-target-pool backup pointer found." >&2
  exit 1
fi

BACKUP_DIR="$(cat "$POINTER")"
case "$BACKUP_DIR" in
  "$ROOT"/backups/proxy-target-pool-*) ;;
  *) echo "ERROR: backup path is outside the expected backup folder." >&2; exit 1 ;;
esac
if [[ ! -d "$BACKUP_DIR" ]]; then
  echo "ERROR: backup directory not found: $BACKUP_DIR" >&2
  exit 1
fi

FILES=(
  "app/src/reel_mcp/proxy_pool.py"
  "app/src/reel_mcp/providers/instagram_public.py"
  "webui/app.py"
  "webui/index.html"
  "app/tests/test_proxy_pool.py"
  "app/tests/test_proxy_provider_rotation.py"
)

for rel in "${FILES[@]}"; do
  if [[ ! -f "$BACKUP_DIR/$rel" ]]; then
    echo "ERROR: incomplete backup; missing $rel" >&2
    exit 1
  fi
done

for rel in "${FILES[@]}"; do
  mkdir -p "$ROOT/$(dirname "$rel")"
  cp -a "$BACKUP_DIR/$rel" "$ROOT/$rel"
done

echo "Rollback complete. Restored code files from:"
echo "$BACKUP_DIR"
echo "The data/proxy_pool target list and proxy state were left untouched."
