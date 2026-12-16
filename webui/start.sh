#!/usr/bin/env bash
set -eo pipefail
ROOT=/mnt/oscartv-bitmagnet-disk/instagram-mcp
mountpoint -q /mnt/oscartv-bitmagnet-disk || { echo 'HDD not mounted'; exit 1; }
source "$ROOT/env.sh"
# Do not pass OpenAI runtime credentials to local UI or npm child processes.
unset OPENAI_API_KEY CONTROL_PLANE_API_KEY OPENAI_ADMIN_KEY REEL_META_ACCESS_TOKEN
# The Instagram account transport attaches to the user's existing Chrome
# through the same Puppeteer channel bridge used by Hubsup.
NODE_BIN="$(command -v node || true)"
NPM_BIN="$(command -v npm || true)"
[ -n "$NODE_BIN" ] || { echo 'Node.js 22.12+ is required for the Instagram Chrome bridge'; exit 1; }
[ -n "$NPM_BIN" ] || { echo 'npm is required to install the Instagram Chrome bridge'; exit 1; }
"$NODE_BIN" -e 'const [a,b]=process.versions.node.split(".").map(Number);process.exit(a>22||(a===22&&b>=12)?0:1)' || {
  echo "Node.js 22.12+ is required; found: $("$NODE_BIN" --version)"
  exit 1
}
BRIDGE="$ROOT/app/browser_bridge"
if [ ! -f "$BRIDGE/node_modules/puppeteer-core/package.json" ]; then
  echo 'Installing the Socialyzer Chrome bridge dependencies...'
  (cd "$BRIDGE" && "$NPM_BIN" ci --no-audit --no-fund)
fi
"$NODE_BIN" --check "$BRIDGE/bridge.mjs"
export PYTHONDONTWRITEBYTECODE=1
cd "$ROOT/app"
# Prevent two local UI engines from sharing cache and running Whisper concurrently.
exec flock -n "$ROOT/webui/.run.lock" "$ROOT/.venv/bin/python" "$ROOT/webui/app.py"
