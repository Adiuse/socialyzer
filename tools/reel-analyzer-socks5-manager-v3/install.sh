#!/usr/bin/env bash
set -euo pipefail

ROOT="${MCP_ROOT:-/mnt/oscartv-bitmagnet-disk/instagram-mcp}"
if [[ -f "$ROOT/env.sh" ]]; then
  # shellcheck disable=SC1090
  source "$ROOT/env.sh"
  ROOT="${MCP_ROOT:-$ROOT}"
fi
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH="$HERE/patch"
PY="$ROOT/.venv/bin/python"
ENV_FILE="$ROOT/env.sh"

fail() { echo "ERROR: $*" >&2; exit 1; }
[[ -d "$ROOT/app/src/reel_mcp" && -d "$ROOT/webui" && -x "$PY" && -f "$ENV_FILE" ]] \
  || fail "Expected MCP project, Web UI and .venv were not found under $ROOT. Nothing changed."
command -v curl >/dev/null 2>&1 || fail "curl is required for SOCKS5/TCP probes. Nothing changed."
curl --help all 2>/dev/null | grep -q -- '--socks5-hostname' \
  || fail "Installed curl lacks --socks5-hostname support. Nothing changed."

# Protect against applying this patch to a different source revision.
check_hash() {
  local file="$1" expected="$2" actual
  actual="$(sha256sum "$file" | awk '{print $1}')"
  [[ "$actual" == "$expected" ]] || fail "Source revision mismatch: $file. No files changed. Re-export the latest source first."
}
check_hash "$ROOT/app/src/reel_mcp/proxy_pool.py" "750636e80b5eab5475329d906abc6952110360041cfbddfce4a79a948ddcb0b9"
check_hash "$ROOT/app/src/reel_mcp/providers/instagram_public.py" "3ee90dcce4a17fde32d5fecbc3e6083542c8a4bdfbed6728ffc37fcbcf15092f"
check_hash "$ROOT/webui/app.py" "dfd0d56081296a7cee55413ea83346fde5e109cb1684994ce16bccab9fc5ac07"
check_hash "$ROOT/webui/index.html" "2ea49e88f06cda69406c856ee40210fb68f7a7301f40f908158ccf0a1a64f81a"

# Duration override must be exactly the value diagnosed, or already fixed.
"$PY" - "$ENV_FILE" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
lines = re.findall(r"(?m)^export REEL_MAX_DURATION_S=(\d+)\s*$", s)
if len(lines) > 1:
    raise SystemExit("Multiple REEL_MAX_DURATION_S exports found. Nothing changed.")
if lines and lines[0] not in ("120", "300"):
    raise SystemExit(f"Unexpected REEL_MAX_DURATION_S={lines[0]}; inspect env.sh manually. Nothing changed.")
PY

BACKUPS=(
  "$ROOT/app/src/reel_mcp/proxy_pool.py.pre-socks5-manager-v3"
  "$ROOT/app/src/reel_mcp/providers/instagram_public.py.pre-socks5-manager-v3"
  "$ROOT/webui/app.py.pre-socks5-manager-v3"
  "$ROOT/webui/index.html.pre-socks5-manager-v3"
  "$ENV_FILE.pre-socks5-manager-v3"
)
for b in "${BACKUPS[@]}"; do [[ ! -e "$b" ]] || fail "Backup already exists: $b. Inspect before proceeding. Nothing changed."; done

# Confirm test names will not overwrite local work.
for t in test_proxy_pool.py test_proxy_provider_rotation.py; do
  [[ ! -e "$ROOT/app/tests/$t" ]] || fail "Test file already exists: $ROOT/app/tests/$t. Nothing changed."
done

# Backups first. If any later step fails, restore all production files and env.sh.
cp -a "$ROOT/app/src/reel_mcp/proxy_pool.py" "${BACKUPS[0]}"
cp -a "$ROOT/app/src/reel_mcp/providers/instagram_public.py" "${BACKUPS[1]}"
cp -a "$ROOT/webui/app.py" "${BACKUPS[2]}"
cp -a "$ROOT/webui/index.html" "${BACKUPS[3]}"
cp -a "$ENV_FILE" "${BACKUPS[4]}"
rollback() {
  cp -a "${BACKUPS[0]}" "$ROOT/app/src/reel_mcp/proxy_pool.py"
  cp -a "${BACKUPS[1]}" "$ROOT/app/src/reel_mcp/providers/instagram_public.py"
  cp -a "${BACKUPS[2]}" "$ROOT/webui/app.py"
  cp -a "${BACKUPS[3]}" "$ROOT/webui/index.html"
  cp -a "${BACKUPS[4]}" "$ENV_FILE"
  rm -f "$ROOT/app/tests/test_proxy_pool.py" "$ROOT/app/tests/test_proxy_provider_rotation.py"
}

ok=0
trap 'if [[ "$ok" != 1 ]]; then echo "Install failed; restoring backups." >&2; rollback; fi' EXIT

install -m 0644 "$PATCH/app/src/reel_mcp/proxy_pool.py" "$ROOT/app/src/reel_mcp/proxy_pool.py"
install -m 0644 "$PATCH/app/src/reel_mcp/providers/instagram_public.py" "$ROOT/app/src/reel_mcp/providers/instagram_public.py"
install -m 0644 "$PATCH/webui/app.py" "$ROOT/webui/app.py"
install -m 0644 "$PATCH/webui/index.html" "$ROOT/webui/index.html"
install -m 0644 "$PATCH/app/tests/test_proxy_pool.py" "$ROOT/app/tests/test_proxy_pool.py"
install -m 0644 "$PATCH/app/tests/test_proxy_provider_rotation.py" "$ROOT/app/tests/test_proxy_provider_rotation.py"

# Set the one shared limit used by both MCP and Web UI.
"$PY" - "$ENV_FILE" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
pattern = r"(?m)^export REEL_MAX_DURATION_S=\d+\s*$"
if re.search(pattern, s):
    s = re.sub(pattern, "export REEL_MAX_DURATION_S=300", s, count=1)
else:
    s = s.rstrip() + "\n\nexport REEL_MAX_DURATION_S=300\n"
p.write_text(s, encoding="utf-8")
PY

"$PY" -m py_compile \
  "$ROOT/app/src/reel_mcp/proxy_pool.py" \
  "$ROOT/app/src/reel_mcp/providers/instagram_public.py" \
  "$ROOT/webui/app.py"

if "$PY" -c 'import pytest' >/dev/null 2>&1; then
  (cd "$ROOT/app" && PYTHONPATH="$ROOT/app/src" "$PY" -m pytest -q \
    tests/test_proxy_pool.py tests/test_proxy_provider_rotation.py)
else
  echo "pytest not installed in the project venv; syntax checks passed, tests were not run on this host."
fi

ok=1
trap - EXIT

echo
echo "Installed SOCKS5/TCP Proxy Manager v3 and duration limit 300s."
echo "Backups: *.pre-socks5-manager-v3"
echo "No proxy list was downloaded and no Instagram request was sent during installation."
echo "Restart MCP and Web UI after running: source $ENV_FILE"
