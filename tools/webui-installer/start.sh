#!/usr/bin/env bash
set -eo pipefail
ROOT=/mnt/oscartv-bitmagnet-disk/instagram-mcp
mountpoint -q /mnt/oscartv-bitmagnet-disk || { echo 'HDD not mounted'; exit 1; }
source "$ROOT/env.sh"
# Do not pass OpenAI runtime credentials to the local UI.
unset OPENAI_API_KEY CONTROL_PLANE_API_KEY OPENAI_ADMIN_KEY REEL_META_ACCESS_TOKEN
export PYTHONDONTWRITEBYTECODE=1
cd "$ROOT/app"
# Prevent two local UI engines from sharing cache and running Whisper concurrently.
exec flock -n "$ROOT/webui/.run.lock" "$ROOT/.venv/bin/python" "$ROOT/webui/app.py"
