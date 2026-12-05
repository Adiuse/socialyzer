"""Lazy SOCKS5/TCP proxy pool for anonymous public-media retrieval.

The pool refreshes source lists without probing proxies. During a download job,
proxies are tried sequentially: the first proxy that passes one neutral HTTPS
probe is used immediately for that same job. No bulk health scan is performed.
HTTP 429 and other service responses never trigger proxy rotation.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

import httpx

LOG = logging.getLogger(__name__)
SOURCES = (
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt",
)
SOURCE_TTL = 1800
STALE_TTL = 86400
COOLDOWN = 900
REFRESH_MIN_INTERVAL = 30
MAX_CANDIDATE_ATTEMPTS = 5
PROBE_TIMEOUT = 7
MAX_BYTES = 512 * 1024
MAX_ENTRIES = 10000
_LOCK = RLock()


def enabled() -> bool:
    return os.environ.get("REEL_PROXY_ROTATION", "0").strip().lower() in ("1", "true", "yes", "on")


def parse_proxy(value: str) -> str | None:
    """Return a public IPv4/IPv6 SOCKS5 endpoint as host:port; reject credentials."""
    raw = str(value or "").strip()
    if not raw or raw.startswith("#"):
        return None
    if raw.startswith(("socks5://", "socks5h://")):
        try:
            parsed = urlsplit(raw)
            if parsed.username is not None or parsed.password is not None or parsed.path not in ("", "/"):
                return None
            host, port = parsed.hostname, parsed.port
        except ValueError:
            return None
        if not host or port is None:
            return None
    else:
        if "://" in raw or "@" in raw:
            return None
        if raw.startswith("["):
            match = re.fullmatch(r"\[([^]]+)\]:(\d{1,5})", raw)
            if not match:
                return None
            host, port = match.group(1), int(match.group(2))
        else:
            host_raw, sep, port_raw = raw.rpartition(":")
            if not sep or not port_raw.isdigit():
                return None
            host, port = host_raw, int(port_raw)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if not address.is_global or address.is_multicast or address.is_reserved or not 1 <= int(port) <= 65535:
        return None
    host_part = f"[{address}]" if address.version == 6 else str(address)
    return f"{host_part}:{int(port)}"


def proxy_url(proxy: str) -> str:
    """Use remote DNS so target hostnames are resolved by the SOCKS5 endpoint."""
    endpoint = parse_proxy(proxy)
    if not endpoint:
        raise ValueError("Invalid public SOCKS5 endpoint")
    return f"socks5h://{endpoint}"


def _state_path(data_dir: Path) -> Path:
    return data_dir / "proxy_pool" / "state.json"


def _load(data_dir: Path) -> dict:
    try:
        state = json.loads(_state_path(data_dir).read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save(data_dir: Path, state: dict) -> None:
    path = _state_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def _fetch_source(url: str) -> list[str]:
    """Fetch one plain-text SOCKS5 list. This does not connect to any proxy."""
    with httpx.Client(timeout=httpx.Timeout(8.0), trust_env=False, follow_redirects=True) as client:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            buf = bytearray()
            for chunk in response.iter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_BYTES:
                    raise ValueError("SOCKS5 source exceeds byte limit")
    return list(dict.fromkeys(
        proxy for line in buf.decode("utf-8", "replace").splitlines()
        if (proxy := parse_proxy(line))
    ))[:MAX_ENTRIES]


def _refresh_state(state: dict, now: float, *, force: bool = False) -> bool:
    age = now - float(state.get("fetched_at", 0) or 0)
    if not force and state.get("sources") and age < SOURCE_TTL:
        return False
    if now - float(state.get("refresh_attempt", 0) or 0) < REFRESH_MIN_INTERVAL:
        return False

    state["refresh_attempt"] = now
    counts: dict[str, int] = {}
    entries: list[str] = []
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as executor:
        futures = [(url, executor.submit(_fetch_source, url)) for url in SOURCES]
        for url, future in futures:
            try:
                values = future.result()
                counts[url] = len(values)
                entries.extend(values)
            except (httpx.HTTPError, OSError, ValueError, TimeoutError) as exc:
                counts[url] = 0
                LOG.warning("SOCKS5 source unavailable (%s): %s", urlsplit(url).netloc, type(exc).__name__)

    merged = list(dict.fromkeys(entries))[:MAX_ENTRIES]
    if merged:
        state["sources"] = merged
        state["fetched_at"] = now
        state["source_counts"] = counts
        state["last_refresh_error"] = []
        return True

    state["last_refresh_error"] = [urlsplit(url).netloc for url, count in counts.items() if not count]
    if age >= STALE_TTL:
        state["sources"] = []
        state["source_counts"] = counts
    return False


def _status_from_state(state: dict, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    sources = [p for item in state.get("sources", []) if isinstance(item, str) and (p := parse_proxy(item))]
    fetched = float(state.get("fetched_at", 0) or 0)
    last_success = state.get("last_successful")
    return {
        "enabled": enabled(),
        "protocol": "SOCKS5/TCP",
        "candidate_count": len(set(sources)),
        "last_refresh_epoch": fetched or None,
        "last_refresh_age_s": max(0, int(now - fetched)) if fetched else None,
        "last_successful_saved": bool(last_success and parse_proxy(last_success)),
        "source_counts": state.get("source_counts", {}),
        "last_refresh_error": state.get("last_refresh_error", []),
    }


def status(data_dir: Path) -> dict:
    with _LOCK:
        return _status_from_state(_load(data_dir))


def refresh(data_dir: Path, *, force: bool = True) -> dict:
    """Refresh GitHub lists only. Never probes proxies or contacts Instagram."""
    with _LOCK:
        now = time.time()
        state = _load(data_dir)
        updated = _refresh_state(state, now, force=force)
        _save(data_dir, state)
        result = _status_from_state(state, now)
        result["updated"] = updated
        result["message"] = (
            "SOCKS5 lists refreshed; proxies have not been tested."
            if updated else "No new list was loaded; existing cached list was retained."
        )
        return result


def iter_candidates(data_dir: Path):
    """Yield candidates lazily in source order; no proxy is tested here."""
    with _LOCK:
        now = time.time()
        state = _load(data_dir)
        _refresh_state(state, now, force=False)
        if now - float(state.get("fetched_at", 0) or 0) >= STALE_TTL:
            state["sources"] = []
        sources = list(dict.fromkeys(
            proxy for item in state.get("sources", [])
            if isinstance(item, str) and (proxy := parse_proxy(item))
        ))
        health = state.get("health", {})
        health = {p: v for p, v in health.items() if p in sources and isinstance(v, dict)}
        state["health"] = health
        eligible = [p for p in sources if now >= float(health.get(p, {}).get("until", 0) or 0)]
        last = parse_proxy(state.get("last_successful", "")) if state.get("last_successful") else None
        if last in eligible:
            eligible.remove(last)
            eligible.insert(0, last)
        _save(data_dir, state)
    yield from eligible


def probe(proxy: str) -> bool:
    """Probe exactly one SOCKS5 proxy over TCP+TLS, with remote DNS and verified TLS."""
    endpoint = parse_proxy(proxy)
    if not endpoint:
        return False
    env = os.environ.copy()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "NO_PROXY", "no_proxy"):
        env.pop(key, None)
    command = [
        "curl", "--silent", "--show-error", "--output", os.devnull,
        "--write-out", "%{http_code}", "--connect-timeout", "4", "--max-time", str(PROBE_TIMEOUT),
        "--socks5-hostname", endpoint, "https://example.com/",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=PROBE_TIMEOUT + 1,
                                check=False, env=env)
        return result.returncode == 0 and result.stdout.strip() == "200"
    except (OSError, subprocess.SubprocessError):
        return False


def failed(data_dir: Path, proxy: str, reason: str = "network_failure") -> None:
    endpoint = parse_proxy(proxy)
    if not endpoint:
        return
    with _LOCK:
        state = _load(data_dir)
        now = time.time()
        state.setdefault("health", {})[endpoint] = {
            "ok": False, "checked": now, "until": now + COOLDOWN, "reason": reason[:48]
        }
        if state.get("last_successful") == endpoint:
            state.pop("last_successful", None)
        _save(data_dir, state)


def succeeded(data_dir: Path, proxy: str) -> None:
    endpoint = parse_proxy(proxy)
    if not endpoint:
        return
    with _LOCK:
        state = _load(data_dir)
        now = time.time()
        state.setdefault("health", {})[endpoint] = {"ok": True, "checked": now, "until": 0}
        state["last_successful"] = endpoint
        state["last_successful_at"] = now
        _save(data_dir, state)


def retryable(raw: str, code: str) -> bool:
    """Only transport failures may advance to the next candidate; HTTP denials stop."""
    if code in {
        "rate_limited", "http_forbidden", "http_not_found", "authentication_required",
        "login_required", "private_account", "access_restricted", "not_public", "not_found",
        "upstream_server_error",
    }:
        return False
    low = str(raw or "").lower()
    stop = (
        "403", "401", "429", "forbidden", "unauthorized", "login", "log in", "private", "restricted",
        "rate limit", "rate-limit", "too many requests", "checkpoint", "captcha", "challenge",
        "not granting access", "empty media response", "blocked", "access denied", "not available",
    )
    if any(token in low for token in stop):
        return False
    return any(token in low for token in (
        "timed out", "timeout", "connection refused", "connection reset", "connection aborted",
        "connection closed", "remote end closed", "network is unreachable", "no route to host",
        "name resolution", "proxyerror", "proxy error", "socks", "tunnel connection failed",
        "certificate verify failed", "sslerror", "ssl error", "broken pipe", "connection failed",
        "handshake operation timed out",
    ))


def main() -> None:
    from .config import load_settings
    logging.basicConfig(level=logging.INFO)
    result = refresh(load_settings().data_dir, force=False)
    print(f"SOCKS5 candidates available: {result['candidate_count']}")
    print("No proxy health scan was run; candidates are tested one-at-a-time during a download.")
    if not result["candidate_count"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
