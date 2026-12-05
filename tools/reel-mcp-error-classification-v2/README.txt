Instagram Reel MCP — Error Classification v2

Purpose
-------
Separate Instagram HTTP policy/status responses from transport/TLS failures and
extractor/content outcomes. This prevents a TLS timeout or HTTP 429 from being
misreported as a private/deleted reel.

Install
-------
1. Extract this ZIP anywhere on the HDD.
2. From the extracted directory, run without sudo:

   bash install.sh

The installer locates app/src/reel_mcp/errors.py (or app/reel_mcp/errors.py),
creates a one-time backup named errors.py.pre-error-classification-v2, patches
only classify_fetch_failure(), runs 11 offline unit tests, and compiles the file.
If the expected function is not present or a backup already exists, it stops
without modifying anything.

New error codes
---------------
rate_limited             HTTP 429 / explicit rate-limit response
http_forbidden           HTTP 403
http_not_found           HTTP 404 (not proof of deletion)
authentication_required  HTTP 401
upstream_server_error    HTTP 5xx
tls_handshake_timeout    TLS handshake timeout
tls_certificate_error   TLS certificate verification failure
tls_error                Other SSL/TLS errors
dns_error                DNS resolution failure
network_unreachable      No route / network unreachable
connection_timeout       Other connection timeout
connection_error         Reset/refused/aborted connection
private_account          Explicit extractor message that account is private
login_required           Explicit login-wall message
access_restricted        Explicit checkpoint/captcha/age/region/challenge message
content_unavailable     Explicit extractor unavailable/deleted message
no_video                 Post exposes no downloadable video
invalid_url              URL rejected by downloader
fetch_failed             Unclassified extractor failure

Safety and behavior
-------------------
- No cookies, credentials, API keys, or login behavior are added.
- No VPN or proxy routing changes are made.
- HTTP 429 is classified as rate_limited, not private/not_found. The caller must
  stop retries and respect the service's retry window.
- HTTP 403/404 do not make unsupported claims about privacy or deletion.
- The original file is backed up before replacement.
- Rollback: stop MCP/UI, then restore the backup over errors.py.

After install
-------------
Restart the process and perform at most one diagnostic request after the
platform's rate-limit window. Inspect the structured error code and message.
