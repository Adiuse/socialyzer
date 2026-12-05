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
PATCH_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PY="$ROOT/.venv/bin/python"

if [[ ! -x "$PY" ]]; then
  echo "ERROR: virtualenv Python not found: $PY" >&2
  exit 1
fi
command -v sha256sum >/dev/null || { echo "ERROR: sha256sum is required" >&2; exit 1; }

declare -A EXPECTED=(
  ["app/src/reel_mcp/proxy_pool.py"]="5054c7acd4cd1687d1c4dac68a60d9261c7727f5dd08c6a92dc6fd93a262fa83"
  ["app/src/reel_mcp/providers/instagram_public.py"]="8b7981075b14858a694a062ee272297a0ba5657402ca695c94eed7f7a456a1c4"
  ["webui/app.py"]="17f6491705ded8bcf2c36b9f933ed71c6cc9e322ad3bd8bb37994d411835c7de"
  ["webui/index.html"]="77c0a90c56201e5c453217ef55597e4bc672abb2d4d9231685500a2eb02a21ef"
  ["app/tests/test_proxy_pool.py"]="52c90d7acd96aef65e0fad6f0155e6d5b08631e636689d3d70af5c2753398374"
  ["app/tests/test_proxy_provider_rotation.py"]="f48a0de102bf245fd348213ff13ae91f5fa33e499ec21a4c218a8fc6098a1087"
)

FILES=(
  "app/src/reel_mcp/proxy_pool.py"
  "app/src/reel_mcp/providers/instagram_public.py"
  "webui/app.py"
  "webui/index.html"
  "app/tests/test_proxy_pool.py"
  "app/tests/test_proxy_provider_rotation.py"
)

echo "========== PREFLIGHT =========="
for rel in "${FILES[@]}"; do
  target="$ROOT/$rel"
  patch="$PATCH_DIR/patch/$rel"
  if [[ ! -f "$target" || ! -f "$patch" ]]; then
    echo "ERROR: required file missing: $rel" >&2
    exit 1
  fi
  actual="$(sha256sum "$target" | awk '{print $1}')"
  expected="${EXPECTED[$rel]}"
  if [[ "$actual" != "$expected" ]]; then
    echo "ERROR: source version mismatch: $rel" >&2
    echo "Expected: $expected" >&2
    echo "Actual:   $actual" >&2
    echo "No files were changed. Re-export the current source snapshot before installing." >&2
    exit 1
  fi
done
echo "Source snapshot matches the patch base."

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="$ROOT/backups/proxy-target-pool-$STAMP"
mkdir -p "$BACKUP_DIR"
for rel in "${FILES[@]}"; do
  mkdir -p "$BACKUP_DIR/$(dirname "$rel")"
  cp -a "$ROOT/$rel" "$BACKUP_DIR/$rel"
done
printf '%s\n' "$BACKUP_DIR" > "$ROOT/backups/proxy-target-pool-latest"

restore_backup() {
  local rel
  for rel in "${FILES[@]}"; do
    mkdir -p "$ROOT/$(dirname "$rel")"
    cp -a "$BACKUP_DIR/$rel" "$ROOT/$rel"
  done
}

on_exit() {
  local rc=$?
  if [[ $rc -ne 0 && -n "${BACKUP_DIR:-}" && -d "${BACKUP_DIR:-/nonexistent}" ]]; then
    echo "Installation failed; restoring code files from: $BACKUP_DIR" >&2
    restore_backup || true
  fi
}
trap on_exit EXIT

echo "========== INSTALL =========="
for rel in "${FILES[@]}"; do
  install -D -m 0644 "$PATCH_DIR/patch/$rel" "$ROOT/$rel"
done

cd "$ROOT"
export PYTHONPATH="$ROOT/app/src${PYTHONPATH:+:$PYTHONPATH}"

echo "========== PYTHON COMPILE =========="
"$PY" -m py_compile \
  "$ROOT/app/src/reel_mcp/proxy_pool.py" \
  "$ROOT/app/src/reel_mcp/providers/instagram_public.py" \
  "$ROOT/webui/app.py"

echo "========== TESTS =========="
if "$PY" -m pytest --version >/dev/null 2>&1; then
  "$PY" -m pytest -q \
    "$ROOT/app/tests/test_proxy_pool.py" \
    "$ROOT/app/tests/test_proxy_provider_rotation.py"
else
  echo "pytest is not installed in this virtualenv; compile passed, tests skipped."
fi

echo "========== INITIALIZE TARGET LIST =========="
"$PY" - <<'PY'
from reel_mcp.config import load_settings
from reel_mcp.proxy_pool import load_targets, _targets_path
settings = load_settings()
targets = load_targets(settings.data_dir)
print(f"Target file: {_targets_path(settings.data_dir)}")
print(f"Configured HTTPS destinations: {len(targets)}")
PY

trap - EXIT
echo
echo "INSTALL SUCCESSFUL"
echo "Backup: $BACKUP_DIR"
echo "Restart the Web UI manually; no running process was stopped."
