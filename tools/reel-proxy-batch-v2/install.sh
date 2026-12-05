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
  ["app/src/reel_mcp/proxy_pool.py"]="d7981b55d12f28124d0f67e34cebe94cffc97df481f47eb44953d16fecf4441e"
  ["app/src/reel_mcp/providers/instagram_public.py"]="a1e442eb3cc18a1508a81a80b7f7864536858ba8b2dc9eeca450bab345092fe7"
  ["webui/app.py"]="f780c5f368e1ea861c3fe8169bc0454da27c9eea72b86be7896b92fd92a2e242"
  ["webui/index.html"]="01954565ed933febd222a233f983daa24cdb8717e56951ed256da502fdea6632"
  ["app/tests/test_proxy_pool.py"]="ea00d80e81e9db90dc6160755114f64a8575f35858c51c36611cf3d1791dc74c"
  ["app/tests/test_proxy_provider_rotation.py"]="22dfc9a1e5d9b136ae11620c5caa6a0ff4f0114f09d766806b07414b9a0dae3b"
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
    echo "Expected V1 target: $expected" >&2
    echo "Actual target:      $actual" >&2
    echo "No files were changed. This installer is specifically based on reel-proxy-target-pool-v1." >&2
    echo "If you have made additional edits, export the current source before applying a new patch." >&2
    exit 1
  fi
done
echo "Installed V1 snapshot matches exactly."

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="$ROOT/backups/proxy-batch-v2-$STAMP"
mkdir -p "$BACKUP_DIR"
for rel in "${FILES[@]}"; do
  mkdir -p "$BACKUP_DIR/$(dirname "$rel")"
  cp -a "$ROOT/$rel" "$BACKUP_DIR/$rel"
done
printf '%s\n' "$BACKUP_DIR" > "$ROOT/backups/proxy-batch-v2-latest"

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
    echo "Installation failed; restoring files from: $BACKUP_DIR" >&2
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

echo "========== TARGETED TESTS =========="
if "$PY" -m pytest --version >/dev/null 2>&1; then
  "$PY" -m pytest -q \
    "$ROOT/app/tests/test_proxy_pool.py" \
    "$ROOT/app/tests/test_proxy_provider_rotation.py"
else
  echo "pytest is not installed in this virtualenv; compile passed, tests skipped."
fi


trap - EXIT
echo
echo "INSTALL SUCCESSFUL"
echo "Backup: $BACKUP_DIR"
echo "Restart the Web UI manually; no running process was stopped."
