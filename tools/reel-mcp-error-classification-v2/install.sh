#!/usr/bin/env bash
set -euo pipefail
ROOT="${MCP_ROOT:-/mnt/oscartv-bitmagnet-disk/instagram-mcp}"
APP="$ROOT/app"
PY="$ROOT/.venv/bin/python"
HERE="$(cd -- "$(dirname -- "$0")" && pwd)"

mountpoint -q /mnt/oscartv-bitmagnet-disk || { echo 'HDD is not mounted at /mnt/oscartv-bitmagnet-disk. Nothing changed.'; exit 1; }
[[ "$(id -u)" -ne 0 ]] || { echo 'Run installer without sudo.'; exit 1; }
[[ -x "$PY" ]] || { echo "Python environment not found: $PY"; exit 1; }
if [[ -f "$APP/src/reel_mcp/errors.py" ]]; then
  ERRORS="$APP/src/reel_mcp/errors.py"
elif [[ -f "$APP/reel_mcp/errors.py" ]]; then
  ERRORS="$APP/reel_mcp/errors.py"
else
  echo "Could not locate reel_mcp/errors.py under $APP. Nothing changed."
  exit 1
fi

"$PY" "$HERE/classify_error_patch.py" "$ERRORS"
PYTHONPATH="$(dirname "$(dirname "$ERRORS")")${PYTHONPATH:+:$PYTHONPATH}" \
  "$PY" "$HERE/test_error_classification.py"
"$PY" -m py_compile "$ERRORS"
echo
echo 'Installed error-classification v2.'
echo 'No network settings, VPN profiles, proxy configuration, or downloader settings were changed.'
echo 'Restart the MCP/Web UI process before the next test.'
