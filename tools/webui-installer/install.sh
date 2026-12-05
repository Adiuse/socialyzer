#!/usr/bin/env bash
set -euo pipefail
ROOT=/mnt/oscartv-bitmagnet-disk/instagram-mcp
mountpoint -q /mnt/oscartv-bitmagnet-disk || { echo 'HDD not mounted'; exit 1; }
[[ -f "$ROOT/env.sh" && -x "$ROOT/.venv/bin/python" ]] || { echo 'Existing MCP installation not found'; exit 1; }
[[ $(id -u) != 0 ]] || { echo 'Run without sudo'; exit 1; }
HERE=$(cd -- "$(dirname -- "$0")" && pwd)
source "$ROOT/env.sh"
cd "$ROOT/app"
PY="$ROOT/.venv/bin/python"
"$PY" -c 'from reel_mcp import analysis, media; from reel_mcp.sources import resolve_media; from reel_mcp.proxy_pool import enabled; import starlette, uvicorn; print("Existing engine OK; proxy rotation:",enabled())'
if ! "$PY" -c 'import PIL' >/dev/null 2>&1; then
  "$PY" -m pip install 'Pillow>=10,<13'
fi
"$PY" -c 'import PIL; print("Pillow",PIL.__version__)'
mkdir -p "$ROOT/webui" "$ROOT/reports"
chmod 700 "$ROOT/webui" "$ROOT/reports"
for f in app.py index.html start.sh; do
  if [[ -e "$ROOT/webui/$f" ]]; then cp -p "$ROOT/webui/$f" "$ROOT/webui/$f.bak.$(date +%Y%m%d-%H%M%S)"; fi
  install -m 600 "$HERE/$f" "$ROOT/webui/$f"
done
chmod 700 "$ROOT/webui/start.sh"
"$PY" -m py_compile "$ROOT/webui/app.py"
echo "Installed: $ROOT/webui/start.sh"
echo 'Start with the command above, then open http://127.0.0.1:8767/'
