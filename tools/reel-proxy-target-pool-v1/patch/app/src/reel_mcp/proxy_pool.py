"""Lazy SOCKS5/TCP proxy pool for anonymous public-media retrieval.

The pool refreshes source lists without probing proxies. Candidate checks use a
rotating, configurable set of HTTPS destinations (never Instagram). Each manual
click tests exactly one SOCKS5 candidate against exactly one destination. The
first candidate that completes TCP/TLS and receives an HTTP response is selected.
HTTP 429 and other Instagram service responses never trigger proxy rotation.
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
DEFAULT_TEST_TARGETS = (
    "pornhub.com", "xvideos.com", "xnxx.com", "xhamster.com", "spankbang.com",
    "youporn.com", "redtube.com", "eporner.com", "tnaflix.com", "ixxx.com",
    "stripchat.com", "chaturbate.com", "livejasmin.com", "bongacams.com",
    "xhamsterlive.com", "jerkmate.com", "beeg.com", "porntrex.com",
    "pornhat.com", "redgifs.com",
)
SOURCE_TTL = 1800
STALE_TTL = 86400
COOLDOWN = 900
REFRESH_MIN_INTERVAL = 30
MAX_CANDIDATE_ATTEMPTS = 5
PROBE_TIMEOUT = 7
TARGET_TIMEOUT = 7
VERIFIED_TTL = 1800
TARGET_HISTORY_LIMIT = 100
MAX_BYTES = 512 * 1024
MAX_ENTRIES = 10000
_LOCK = RLock()
_SELECTION_LOCK = RLock()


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


def _status_from_state(state: dict, now: float | None = None, data_dir: Path | None = None) -> dict:
    now = time.time() if now is None else now
    sources = [p for item in state.get("sources", []) if isinstance(item, str) and (p := parse_proxy(item))]
    fetched = float(state.get("fetched_at", 0) or 0)
    last_success = parse_proxy(state.get("last_successful", "")) if state.get("last_successful") else None
    manual_selected = parse_proxy(state.get("manual_selected", "")) if state.get("manual_selected") else None
    current = manual_selected or last_success
    health = state.get("health", {})
    health = health if isinstance(health, dict) else {}
    source_set = set(sources)
    verified_count = sum(
        1 for proxy, value in health.items()
        if proxy in source_set and isinstance(value, dict) and value.get("ok") is True
        and now - float(value.get("checked", 0) or 0) <= VERIFIED_TTL
    )
    failed_count = sum(
        1 for proxy, value in health.items()
        if proxy in source_set and isinstance(value, dict) and value.get("ok") is False
        and float(value.get("until", 0) or 0) > now
    )
    candidate_count = len(source_set)
    targets = load_targets(data_dir) if data_dir is not None else list(DEFAULT_TEST_TARGETS)
    active_targets, target_mode = _active_targets(state, targets)
    baseline = state.get("direct_baseline") if isinstance(state.get("direct_baseline"), dict) else None
    last_test = state.get("last_target_test") if isinstance(state.get("last_target_test"), dict) else None
    return {
        "enabled": enabled(),
        "protocol": "SOCKS5/TCP",
        "candidate_count": candidate_count,
        "verified_count": verified_count,
        "failed_count": failed_count,
        "untested_count": max(0, candidate_count - verified_count - failed_count),
        "last_refresh_epoch": fetched or None,
        "last_refresh_age_s": max(0, int(now - fetched)) if fetched else None,
        "last_successful_saved": bool(last_success),
        "current_proxy": current,
        "manual_selection_active": bool(manual_selected),
        "selection_mode": "manual" if manual_selected else ("automatic" if last_success else "unselected"),
        "target_count": len(targets),
        "active_target_count": len(active_targets),
        "target_mode": target_mode,
        "targets_file": str(_targets_path(data_dir)) if data_dir is not None else None,
        "direct_baseline": {
            "checked_at": baseline.get("checked_at"),
            "total": baseline.get("total", 0),
            "reachable_count": baseline.get("reachable_count", 0),
            "unreachable_count": baseline.get("unreachable_count", 0),
            "unreachable_targets": [
                item.get("target") for item in baseline.get("results", [])
                if isinstance(item, dict) and not item.get("reachable")
            ],
        } if baseline else None,
        "last_target_test": last_test,
        "source_counts": state.get("source_counts", {}),
        "last_refresh_error": state.get("last_refresh_error", []),
    }


def status(data_dir: Path) -> dict:
    with _LOCK:
        return _status_from_state(_load(data_dir), data_dir=data_dir)


def refresh(data_dir: Path, *, force: bool = True) -> dict:
    """Refresh GitHub lists only. Never probes proxies or contacts Instagram."""
    with _LOCK:
        now = time.time()
        state = _load(data_dir)
        updated = _refresh_state(state, now, force=force)
        _save(data_dir, state)
        result = _status_from_state(state, now, data_dir)
        result["updated"] = updated
        result["message"] = (
            "SOCKS5 lists refreshed; proxies have not been tested."
            if updated else "No new list was loaded; existing cached list was retained."
        )
        return result


def iter_candidates(data_dir: Path):
    """Yield candidates lazily, prioritizing an explicitly selected proxy."""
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
        manual = parse_proxy(state.get("manual_selected", "")) if state.get("manual_selected") else None
        last = parse_proxy(state.get("last_successful", "")) if state.get("last_successful") else None
        preferred = manual if manual in eligible else last if last in eligible else None
        if preferred in eligible:
            eligible.remove(preferred)
            eligible.insert(0, preferred)
        _save(data_dir, state)
    yield from eligible


def _targets_path(data_dir: Path) -> Path:
    return data_dir / "proxy_pool" / "test_targets.txt"


def _normalise_target(value: str) -> str | None:
    raw = str(value or "").strip().lower().rstrip(".")
    if not raw or raw.startswith("#") or "://" in raw or "/" in raw or ":" in raw or "@" in raw:
        return None
    if len(raw) > 253 or not re.fullmatch(
        r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", raw
    ):
        return None
    try:
        ipaddress.ip_address(raw)
        return None
    except ValueError:
        return raw


def load_targets(data_dir: Path) -> list[str]:
    """Load editable HTTPS test hostnames; create the default 20-domain list once."""
    path = _targets_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("\n".join(DEFAULT_TEST_TARGETS) + "\n", encoding="utf-8")
        path.chmod(0o600)
    values: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        target = _normalise_target(line)
        if target and target not in values:
            values.append(target)
        if len(values) >= 50:
            break
    return values


def _clean_proxy_env() -> dict:
    env = os.environ.copy()
    for key in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
        "all_proxy", "NO_PROXY", "no_proxy",
    ):
        env.pop(key, None)
    return env


def _curl_target(proxy: str | None, target: str) -> dict:
    """One lightweight HTTPS HEAD request; any HTTP response proves TCP/TLS reachability."""
    host = _normalise_target(target)
    endpoint = parse_proxy(proxy) if proxy else None
    if not host or (proxy and not endpoint):
        return {"ok": False, "target": target, "http_status": None, "error": "invalid_target_or_proxy"}

    command = [
        "curl", "-q", "--silent", "--show-error", "--head", "--location",
        "--max-redirs", "5", "--proto", "=https", "--proto-redir", "=https",
        "--output", os.devnull, "--write-out", "%{http_code}",
        "--connect-timeout", "3", "--max-time", str(TARGET_TIMEOUT),
    ]
    if endpoint:
        command.extend(["--socks5-hostname", endpoint])
    command.append(f"https://{host}/")

    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=TARGET_TIMEOUT + 2,
            check=False, env=_clean_proxy_env(),
        )
        raw_code = result.stdout.strip()[-3:]
        code = int(raw_code) if raw_code.isdigit() else None
        connected = result.returncode == 0 and code is not None and 100 <= code <= 599
        error = "" if connected else (result.stderr.strip()[:180] or f"curl_exit_{result.returncode}")
        return {
            "ok": connected,
            "target": host,
            "http_status": code,
            "error": error,
            "curl_exit": result.returncode,
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False, "target": host, "http_status": None,
            "error": type(exc).__name__,
        }


def probe_target(proxy: str, target: str) -> dict:
    """Probe one SOCKS5 proxy against one configured destination, using remote DNS."""
    return _curl_target(proxy, target)


def probe(proxy: str) -> bool:
    """Compatibility helper: test the first default destination only."""
    return bool(probe_target(proxy, DEFAULT_TEST_TARGETS[0])["ok"])


def _active_targets(state: dict, targets: list[str]) -> tuple[list[str], str]:
    baseline = state.get("direct_baseline")
    if isinstance(baseline, dict) and isinstance(baseline.get("results"), list):
        blocked = [
            item.get("target") for item in baseline["results"]
            if isinstance(item, dict) and not item.get("reachable")
            and item.get("target") in targets
        ]
        if blocked:
            return blocked, "direct_unreachable"
        return [], "baseline_found_no_unreachable_targets"
    return targets, "baseline_not_run"


def _reserve_target(data_dir: Path) -> tuple[str | None, str]:
    with _LOCK:
        state = _load(data_dir)
        targets = load_targets(data_dir)
        active, mode = _active_targets(state, targets)
        if not active:
            return None, mode
        cursor = int(state.get("target_cursor", 0) or 0)
        target = active[cursor % len(active)]
        state["target_cursor"] = cursor + 1
        state["last_target_assignment"] = {
            "target": target, "mode": mode, "assigned_at": time.time(),
        }
        _save(data_dir, state)
        return target, mode


def _record_target_test(data_dir: Path, result: dict) -> None:
    with _LOCK:
        state = _load(data_dir)
        state["last_target_test"] = result
        history = state.get("target_history", [])
        if not isinstance(history, list):
            history = []
        history.append(result)
        state["target_history"] = history[-TARGET_HISTORY_LIMIT:]
        _save(data_dir, state)


def test_candidate(data_dir: Path, proxy: str, *, force: bool = False) -> dict:
    """Test one candidate against one rotating destination; reuse fresh verified results."""
    endpoint = parse_proxy(proxy)
    if not endpoint:
        return {"ok": False, "proxy": proxy, "error": "invalid_proxy"}

    with _SELECTION_LOCK:
        now = time.time()
        if not force:
            state = _load(data_dir)
            health = state.get("health", {}).get(endpoint, {})
            checked = float(health.get("checked", 0) or 0) if isinstance(health, dict) else 0
            if isinstance(health, dict) and health.get("ok") is True and now - checked <= VERIFIED_TTL:
                last = state.get("last_target_test", {})
                last_for_proxy = last if isinstance(last, dict) and last.get("proxy") == endpoint else {}
                return {
                    "ok": True, "reused": True, "proxy": endpoint,
                    "target": last_for_proxy.get("target"),
                    "http_status": last_for_proxy.get("http_status"),
                    "message": "Reusing a recently verified SOCKS5 connection.",
                }

        target, mode = _reserve_target(data_dir)
        if not target:
            return {"ok": False, "proxy": endpoint, "error": "no_test_targets"}

        result = probe_target(endpoint, target)
        result.update({
            "proxy": endpoint,
            "tested_at": time.time(),
            "target_mode": mode,
            "reused": False,
        })
        if result["ok"]:
            succeeded(data_dir, endpoint)
            result["message"] = (
                f"TCP/TLS reached {target}; destination returned HTTP {result['http_status']}."
            )
        else:
            failed(data_dir, endpoint, "target_probe_failed")
            result["message"] = f"Could not complete HTTPS to {target}: {result.get('error') or 'no response'}."
        _record_target_test(data_dir, result)
        return result


def _probe_direct(target: str) -> dict:
    result = _curl_target(None, target)
    return {
        "target": result["target"],
        "reachable": bool(result["ok"]),
        "http_status": result["http_status"],
        "error": result["error"],
    }


def check_direct_baseline(data_dir: Path) -> dict:
    """Check each configured domain once directly; no proxy and no Instagram calls."""
    with _SELECTION_LOCK:
        targets = load_targets(data_dir)
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(_probe_direct, targets))
        reachable = sum(1 for item in results if item["reachable"])
        baseline = {
            "checked_at": time.time(),
            "total": len(results),
            "reachable_count": reachable,
            "unreachable_count": len(results) - reachable,
            "results": results,
        }
        with _LOCK:
            state = _load(data_dir)
            state["direct_baseline"] = baseline
            state["target_cursor"] = 0
            _save(data_dir, state)
            current = _status_from_state(state, data_dir=data_dir)
        return {
            "ok": True,
            "message": (
                f"Direct baseline completed: {baseline['unreachable_count']} of {len(results)} "
                "destinations did not return an HTTPS response."
            ),
            "baseline": baseline,
            "status": current,
        }


def select_next(data_dir: Path) -> dict:
    """Probe exactly one next eligible SOCKS5 candidate against one rotating destination."""
    with _SELECTION_LOCK:
        with _LOCK:
            now = time.time()
            state = _load(data_dir)
            _refresh_state(state, now, force=False)
            fetched = float(state.get("fetched_at", 0) or 0)
            if now - fetched >= STALE_TTL:
                state["sources"] = []
            configured_targets = load_targets(data_dir)
            active_targets, target_mode = _active_targets(state, configured_targets)
            if target_mode == "baseline_not_run":
                return {
                    "ok": False,
                    "message": "Run Check direct network first. No proxy was tested.",
                    "status": _status_from_state(state, now, data_dir),
                }
            if not active_targets:
                return {
                    "ok": False,
                    "message": "The direct baseline found no unreachable configured destinations. No proxy was tested.",
                    "status": _status_from_state(state, now, data_dir),
                }
            sources = list(dict.fromkeys(
                proxy for item in state.get("sources", [])
                if isinstance(item, str) and (proxy := parse_proxy(item))
            ))
            health = state.get("health", {})
            health = health if isinstance(health, dict) else {}
            eligible = {
                proxy for proxy in sources
                if now >= float(health.get(proxy, {}).get("until", 0) or 0)
            }
            cursor_value = (
                state.get("manual_cursor")
                or state.get("manual_selected")
                or state.get("last_successful")
                or ""
            )
            cursor = parse_proxy(cursor_value) if cursor_value else None
            if not sources:
                _save(data_dir, state)
                return {
                    "ok": False,
                    "message": "No SOCKS5 candidates are available. Refresh the proxy list first.",
                    "status": _status_from_state(state, now, data_dir),
                }
            start = (sources.index(cursor) + 1) % len(sources) if cursor in sources else 0
            candidate = None
            for offset in range(len(sources)):
                item = sources[(start + offset) % len(sources)]
                if item in eligible and item != cursor:
                    candidate = item
                    break
            if candidate is None:
                _save(data_dir, state)
                return {
                    "ok": False,
                    "message": "No other eligible proxy is available right now. No proxy was tested.",
                    "status": _status_from_state(state, now, data_dir),
                }
            state["manual_cursor"] = candidate
            _save(data_dir, state)

        # Exactly one candidate and one target are tested per click.
        result = test_candidate(data_dir, candidate, force=True)
        if result["ok"]:
            with _LOCK:
                state = _load(data_dir)
                state["manual_selected"] = candidate
                state["manual_cursor"] = candidate
                _save(data_dir, state)
            http_status = result.get("http_status")
            status_note = f"HTTP {http_status}" if http_status is not None else "HTTP response received"
            return {
                "ok": True,
                "message": (
                    f"Selected {candidate}. HTTPS connection to {result.get('target')} succeeded "
                    f"({status_note}); the same proxy will be preferred for the next download."
                ),
                "proxy": candidate,
                "test": result,
                "status": status(data_dir),
            }

        return {
            "ok": False,
            "message": (
                f"Candidate {candidate} failed against {result.get('target')}. "
                "No other proxy was tested; click Next Proxy to test exactly one more candidate."
            ),
            "tested_proxy": candidate,
            "test": result,
            "status": status(data_dir),
        }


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
        if state.get("manual_selected") == endpoint:
            state.pop("manual_selected", None)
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
    """Only transport failures may advance; HTTP/TLS access denials stop."""
    if code in {
        "rate_limited", "http_forbidden", "http_not_found", "authentication_required",
        "login_required", "private_account", "access_restricted", "not_public", "not_found",
        "upstream_server_error", "tls_access_denied",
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
