#!/usr/bin/env python3
"""Safely replace reel_mcp.errors.classify_fetch_failure with precise classification."""
from __future__ import annotations

import ast
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

NEW_FUNCTION = r'''def classify_fetch_failure(raw: str) -> ReelError:
    """Classify downloader failures without guessing why Instagram withheld a reel.

    Keep HTTP policy responses, TLS/transport failures, and content/extractor
    outcomes separate. In particular, HTTP 429 is never reported as private or
    deleted content and must not trigger proxy rotation/retry.
    """
    raw = str(raw or "").strip()
    low = raw.lower()
    excerpt = raw[:300] or "No error detail was provided."

    # Explicit HTTP status codes take precedence over generic extractor wording.
    status_match = re.search(
        r"\bHTTP(?:\s+Error)?\s*(?:status(?:\s+code)?\s*)?[:=]?\s*(\d{3})\b",
        raw,
        flags=re.IGNORECASE,
    )
    if status_match is None:
        status_match = re.search(
            r"\bstatus(?:\s+code)?\s*[:=]?\s*(429|403|401|404|5\d\d)\b",
            raw,
            flags=re.IGNORECASE,
        )
    status = int(status_match.group(1)) if status_match else None

    if status == 429 or any(s in low for s in (
        "too many requests", "rate limit", "rate-limit", "rate limited", "rate-limited"
    )):
        return ReelError(
            "rate_limited",
            "Instagram explicitly rate-limited this request (HTTP 429 or equivalent). "
            "This does not establish that the reel is private or deleted. Stop automatic "
            "retries and respect the service's retry window.",
            UPLOAD_HINT,
        )

    if status == 401:
        return ReelError(
            "authentication_required",
            "Instagram returned HTTP 401. Anonymous access was not accepted; this does not "
            "by itself prove that the account or reel is private.",
            UPLOAD_HINT,
        )
    if status == 403:
        return ReelError(
            "http_forbidden",
            "Instagram returned HTTP 403 (Forbidden). The request was refused; the response "
            "does not identify whether the cause is account privacy, a platform policy, or IP access.",
            UPLOAD_HINT,
        )
    if status == 404:
        return ReelError(
            "http_not_found",
            "Instagram returned HTTP 404. This response alone does not prove that the reel was deleted; "
            "anonymous access restrictions can also affect what the server returns.",
            UPLOAD_HINT,
        )
    if status is not None and 500 <= status <= 599:
        return ReelError(
            "upstream_server_error",
            f"Instagram or an upstream endpoint returned HTTP {status}. This is a server-side response, "
            "not evidence that the reel is private or deleted.",
            "Wait before retrying. If the problem persists, upload a video file you are authorised to use.",
        )

    # Explicit access states only; do not infer them from generic timeouts or 403/404 text.
    if any(s in low for s in (
        "this account is private", "private account", "account is private", "private profile"
    )):
        return ReelError(
            "private_account",
            "The extractor explicitly reported that the account is private. This MCP only retrieves "
            "public reels anonymously and does not log in.",
            UPLOAD_HINT,
        )
    if any(s in low for s in (
        "login required", "log in to view", "login to view", "sign in to view",
        "you must be logged in", "please log in", "authentication required"
    )):
        return ReelError(
            "login_required",
            "Instagram requires a logged-in session to serve this content. This MCP intentionally "
            "does not use account cookies or credentials.",
            UPLOAD_HINT,
        )
    if any(s in low for s in (
        "checkpoint", "captcha", "challenge required", "challenge page", "not granting access",
        "age-restricted", "age restricted", "region-restricted", "region restricted"
    )):
        return ReelError(
            "access_restricted",
            "Instagram or its extractor reported an access restriction or challenge. The exact reason "
            "cannot be determined from this response.",
            UPLOAD_HINT,
        )

    # TLS errors must be checked before generic timeout/connection matching.
    if any(s in low for s in (
        "certificate verify failed", "cert_verify_failed", "certificate_verify_failed",
        "unable to get local issuer certificate", "self signed certificate"
    )):
        return ReelError(
            "tls_certificate_error",
            f"TLS certificate validation failed while contacting Instagram or its media host: {excerpt}",
            "Check system CA certificates and the VPN/proxy TLS path. Certificate verification remains enabled.",
        )
    if any(s in low for s in (
        "handshake operation timed out", "tls handshake timeout", "ssl handshake timeout",
        "handshake timed out", "ssl handshake operation timed out"
    )):
        return ReelError(
            "tls_handshake_timeout",
            f"The TLS handshake timed out before Instagram could be reached: {excerpt}",
            "Check VPN route quality, packet loss and MTU. No conclusion about reel privacy or HTTP rate limits can be drawn.",
        )
    if any(s in low for s in ("ssl", "tls", "_ssl.c:")):
        return ReelError(
            "tls_error",
            f"A TLS/SSL transport error occurred before the reel could be retrieved: {excerpt}",
            "Inspect the VPN route, system clock and certificate chain. No content-access conclusion can be drawn.",
        )

    if any(s in low for s in (
        "temporary failure in name resolution", "name or service not known", "name resolution",
        "getaddrinfo failed", "nodename nor servname", "dns lookup failed"
    )):
        return ReelError(
            "dns_error",
            f"DNS resolution failed while contacting Instagram or its media host: {excerpt}",
            "Check DNS configuration inside the active network namespace/VPN.",
        )
    if any(s in low for s in ("network is unreachable", "no route to host", "network unreachable")):
        return ReelError(
            "network_unreachable",
            f"No network route was available for the request: {excerpt}",
            "Check the VPN tunnel and its namespace routing. The host default route was not necessarily involved.",
        )
    if any(s in low for s in ("timed out", "timeout", "timedout")):
        return ReelError(
            "connection_timeout",
            f"The connection timed out before the reel could be retrieved: {excerpt}",
            "Check VPN latency, packet loss and the remote endpoint. This is not evidence that the reel is private.",
        )
    if any(s in low for s in (
        "connection refused", "connection reset", "connection aborted", "connection closed",
        "remote end closed", "broken pipe", "connection failed", "proxyerror", "proxy error"
    )):
        return ReelError(
            "connection_error",
            f"The network connection failed before the reel could be retrieved: {excerpt}",
            "Check the active VPN/proxy connection and retry only after connectivity is stable.",
        )

    if any(s in low for s in (
        "no video", "no downloadable video", "post has no video", "no media formats"
    )):
        return ReelError("no_video", f"The post did not expose a downloadable video: {excerpt}", UPLOAD_HINT)
    if any(s in low for s in ("unsupported url", "unsupported url scheme", "invalid url")):
        return ReelError("invalid_url", f"The downloader rejected the supplied URL: {excerpt}")
    if any(s in low for s in (
        "does not exist", "content not found", "reel not found", "post not found", "has been deleted",
        "content is unavailable", "media not found", "removed by the user"
    )):
        return ReelError(
            "content_unavailable",
            f"The extractor explicitly reported that the content is unavailable: {excerpt}. "
            "This may reflect deletion or visibility restrictions; the cause is not independently verified.",
            UPLOAD_HINT,
        )

    return ReelError(
        "fetch_failed",
        f"The downloader could not retrieve the reel; the cause was not classified: {excerpt}",
        UPLOAD_HINT,
    )
'''


def atomic_write(path: Path, text: str) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(temp_name, path.stat().st_mode & 0o777)
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def patch(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    matches = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
               and node.name == "classify_fetch_failure"]
    if len(matches) != 1:
        raise SystemExit(f"Expected exactly one top-level classify_fetch_failure() in {path}; found {len(matches)}. Nothing changed.")
    if "ERROR_CLASSIFICATION_V2" in source:
        raise SystemExit("Error classification v2 is already installed. Nothing changed.")
    node = matches[0]
    lines = source.splitlines(keepends=True)
    start, end = node.lineno - 1, node.end_lineno
    replacement = NEW_FUNCTION.replace('def classify_fetch_failure', '# ERROR_CLASSIFICATION_V2\ndef classify_fetch_failure', 1)
    replacement = replacement.rstrip() + "\n"
    updated = "".join(lines[:start]) + replacement + "".join(lines[end:])

    if not re.search(r"(?m)^import\s+re(?:\s|$)", updated) and not re.search(r"(?m)^from\s+re\s+import\s+", updated):
        future = re.search(r"(?m)^from __future__ import annotations\s*$", updated)
        if future:
            pos = future.end()
            updated = updated[:pos] + "\nimport re" + updated[pos:]
        else:
            raise SystemExit("Could not safely locate import insertion point. Nothing changed.")

    ast.parse(updated, filename=str(path))
    backup = path.with_name(path.name + ".pre-error-classification-v2")
    if backup.exists():
        raise SystemExit(f"Backup already exists: {backup}. Inspect it before proceeding. Nothing changed.")
    shutil.copy2(path, backup)
    atomic_write(path, updated)
    try:
        compile(path.read_text(encoding="utf-8"), str(path), "exec")
    except Exception:
        shutil.copy2(backup, path)
        raise
    print(f"Patched: {path}")
    print(f"Backup:  {backup}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: classify_error_patch.py /path/to/reel_mcp/errors.py")
    patch(Path(sys.argv[1]))
