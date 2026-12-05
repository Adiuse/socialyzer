# Reel Analyzer — SOCKS5 Proxy Manager v3

This patch is based on the exact source archive `reel-analyzer-proxy-source.tar.gz` supplied for this project. The installer checks SHA-256 fingerprints of the current production files and refuses to patch a different revision.

## What changes

- Changes the diagnosed `REEL_MAX_DURATION_S=120` override in `env.sh` to `300` seconds. The application already defaults to 300 seconds. The existing >120s analysis optimization (decode at up to 15 fps) remains an optimization, not a duration cap.
- Replaces the old HTTP proxy pool with SOCKS5-only sources:
  - `monosans/proxy-list` SOCKS5 list (ordered fastest-first by that project)
  - `TheSpeedX/PROXY-List` SOCKS5 list
- Refreshes only the GitHub lists when the Web UI Refresh button is clicked. Refresh does not probe proxies and does not contact Instagram.
- During a download, candidates are considered sequentially. A single candidate receives a neutral HTTPS/TCP probe. The first candidate that passes is immediately used for the Instagram metadata request and the entire download. No remaining candidates are tested in advance.
- If that actual request fails at the transport layer (e.g. connection reset or TLS timeout), the next candidate may be tried, one at a time, up to five candidates per job.
- HTTP 429, 403, 404, login walls, private-account indications and other HTTP/service responses stop the job; they never trigger proxy rotation. No direct-network fallback is used while the proxy pool is enabled.
- Adds local Web UI endpoints and a **بروزرسانی فهرست پروکسی‌ها** button, with candidate count and last refresh status.
- Keeps TLS certificate verification enabled and uses `socks5h://` for remote DNS.

## Install on Kubuntu

```bash
source /mnt/oscartv-bitmagnet-disk/instagram-mcp/env.sh
cd "$MCP_ROOT/tools"
unzip -o ~/Downloads/reel-analyzer-socks5-manager-v3.zip
cd reel-analyzer-socks5-manager-v3
bash install.sh
```

The installer:

- verifies the exact source revision;
- verifies `curl --socks5-hostname` is available;
- creates backups before changing files;
- updates the duration override to 300;
- compiles the changed Python files;
- runs the two new focused test modules if pytest is installed in the project venv;
- rolls back the production files and `env.sh` if installation checks fail.

## After installation

Restart the MCP and Web UI processes. In each start terminal, source the environment again:

```bash
source /mnt/oscartv-bitmagnet-disk/instagram-mcp/env.sh
```

Then start the services as usual. Open `http://127.0.0.1:8767/` and use the proxy refresh button. It only refreshes source lists. The first download performs sequential candidate checks and stops checking as soon as one candidate passes.

## Important security note

These are public, untrusted SOCKS5 proxies. Do not send login credentials, cookies, tokens, or personal data through them. This project remains anonymous and uses HTTPS with certificate verification. Public proxy availability and Instagram reachability are not guaranteed. Respect HTTP 429 and do not rotate around a rate limit.

## Test scope

The package includes tests for endpoint parsing, list refresh without probing, lazy candidate iteration, immediate use of the first connected proxy, sequential fallback after transport failures, and stopping on HTTP 429. The source archive did not include the local `env.sh`; the installer updates its diagnosed single `REEL_MAX_DURATION_S=120` export safely.
