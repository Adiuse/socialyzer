#!/usr/bin/env bash
set -euo pipefail
ROOT=/mnt/oscartv-bitmagnet-disk/instagram-mcp
[[ $(id -u) != 0 ]] || { echo 'Do not use sudo'; exit 1; }
mountpoint -q /mnt/oscartv-bitmagnet-disk || { echo 'HDD not mounted'; exit 1; }
[[ -f "$ROOT/env.sh" && -x "$ROOT/.venv/bin/python" && -x /usr/sbin/openvpn ]] || { echo 'Missing existing environment or OpenVPN'; exit 1; }
HERE=$(cd -- "$(dirname -- "$0")" && pwd)
install -d -m 700 "$ROOT/tools/openvpn" "$ROOT/data/openvpn" "$ROOT/data/openvpn/profiles" "$ROOT/data/openvpn/state" "$ROOT/data/openvpn/logs"
"$ROOT/.venv/bin/python" -m py_compile "$HERE/vpn_catalog.py"
if [[ -f "$ROOT/tools/openvpn/vpn_catalog.py" ]]; then
  cp -p "$ROOT/tools/openvpn/vpn_catalog.py" "$ROOT/tools/openvpn/vpn_catalog.py.bak-$(date +%Y%m%d-%H%M%S)"
fi
install -m 600 "$HERE/vpn_catalog.py" "$ROOT/tools/openvpn/vpn_catalog.py"
install -m 700 "$HERE/run.sh" "$ROOT/tools/openvpn/run.sh"
"$ROOT/.venv/bin/python" -m py_compile "$ROOT/tools/openvpn/vpn_catalog.py"
echo "Installed: $ROOT/tools/openvpn/run.sh"
