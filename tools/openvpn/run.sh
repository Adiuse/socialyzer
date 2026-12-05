#!/usr/bin/env bash
set -eo pipefail
ROOT=/mnt/oscartv-bitmagnet-disk/instagram-mcp
mountpoint -q /mnt/oscartv-bitmagnet-disk || { echo 'HDD not mounted'; exit 1; }
source "$ROOT/env.sh"
unset OPENAI_API_KEY CONTROL_PLANE_API_KEY OPENAI_ADMIN_KEY REEL_META_ACCESS_TOKEN
exec "$ROOT/.venv/bin/python" -u "$ROOT/tools/openvpn/vpn_catalog.py" "$@"
