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
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Event, Lock, RLock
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
MAX_CANDIDATE_ATTEMPTS = 20
MAX_BATCH_CANDIDATES = 20
PROBE_WORKERS = 4
TARGET_TIMEOUT = 7
VERIFIED_TTL = 1800
TARGET_HISTORY_LIMIT = 200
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


def _tested_from_state(state: dict) -> set[str]:
    """Return every endpoint that has actually started a probe in this pool."""
    tested: set[str] = set()
    raw_tested = state.get("tested_proxies", [])
    if isinstance(raw_tested, list):
        tested.update(
            endpoint for item in raw_tested
            if isinstance(item, str) and (endpoint := parse_proxy(item))
        )
    health = state.get("health", {})
    if isinstance(health, dict):
        for item, value in health.items():
            if isinstance(value, dict) and value.get("checked"):
                endpoint = parse_proxy(item)
                if endpoint:
                    tested.add(endpoint)
    return tested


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
    tested = _tested_from_state(state) & source_set
    verified_count = sum(
        1 for proxy, value in health.items()
        if proxy in source_set and isinstance(value, dict) and value.get("ok") is True
        and now - float(value.get("checked", 0) or 0) <= VERIFIED_TTL
    )
    failed_count = sum(
        1 for proxy, value in health.items()
        if proxy in source_set and isinstance(value, dict) and value.get("ok") is False
    )
    targets = load_targets(data_dir) if data_dir is not None else list(DEFAULT_TEST_TARGETS)
    active_batch = state.get("active_batch") if isinstance(state.get("active_batch"), dict) else None
    last_batch = state.get("last_batch") if isinstance(state.get("last_batch"), dict) else None
    last_test = state.get("last_target_test") if isinstance(state.get("last_target_test"), dict) else None
    return {
        "enabled": enabled(),
        "protocol": "SOCKS5/TCP",
        "candidate_count": len(source_set),
        "tested_count": len(tested),
        "verified_count": verified_count,
        "failed_count": failed_count,
        "untested_count": max(0, len(source_set) - len(tested)),
        "last_refresh_epoch": fetched or None,
        "last_refresh_age_s": max(0, int(now - fetched)) if fetched else None,
        "last_successful_saved": bool(last_success),
        "current_proxy": current,
        "manual_selection_active": bool(manual_selected),
        "selection_mode": "manual" if manual_selected else ("automatic" if last_success else "unselected"),
        "target_count": len(targets),
        "targets_file": str(_targets_path(data_dir)) if data_dir is not None else None,
        "active_batch": active_batch,
        "last_batch": last_batch,
        "last_target_test": last_test,
        "source_counts": state.get("source_counts", {}),
        "last_refresh_error": state.get("last_refresh_error", []),
    }

def status(data_dir: Path) -> dict:
    with _LOCK:
        return _status_from_state(_load(data_dir), data_dir=data_dir)


def refresh(data_dir: Path, *, force: bool = True) -> dict:
    """Refresh GitHub lists only; keep history for endpoints already tested."""
    with _LOCK:
        now = time.time()
        state = _load(data_dir)
        updated = _refresh_state(state, now, force=force)
        state.pop("direct_baseline", None)
        if updated:
            current_sources = {
                endpoint for item in state.get("sources", [])
                if isinstance(item, str) and (endpoint := parse_proxy(item))
            }
            state["tested_proxies"] = [
                endpoint for endpoint in _tested_from_state(state)
                if endpoint in current_sources
            ]
        _save(data_dir, state)
        result = _status_from_state(state, now, data_dir)
        result["updated"] = updated
        result["message"] = (
            "SOCKS5 lists refreshed. Previously tested endpoints remain marked; newly received endpoints are untested."
            if updated else "No new list was loaded; the existing cached list and test history were retained."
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


def _stop_process(process: subprocess.Popen) -> None:
    """Terminate a curl process promptly when another worker has already won."""
    try:
        if process.poll() is None:
            process.terminate()
    except OSError:
        pass
    try:
        process.communicate(timeout=0.5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.communicate(timeout=0.5)
        except subprocess.SubprocessError:
            pass
    except (OSError, subprocess.SubprocessError):
        pass


def _curl_target(proxy: str | None, target: str, cancel_event: Event | None = None) -> dict:
    """Make one verified HTTPS HEAD request; any HTTP response proves path reachability.

    Redirects are deliberately not followed: the probe is assigned one hostname and
    must not silently fan out to another destination. HTTP 3xx/4xx/5xx are valid
    reachability responses; TLS verification and SOCKS5 remote DNS stay enabled.
    """
    host = _normalise_target(target)
    endpoint = parse_proxy(proxy) if proxy else None
    if not host or (proxy and not endpoint):
        return {"ok": False, "target": target, "http_status": None, "error": "invalid_target_or_proxy"}
    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "cancelled": True, "target": host, "http_status": None, "error": "cancelled"}

    command = [
        "curl", "-q", "--silent", "--show-error", "--head",
        "--proto", "=https", "--output", os.devnull,
        "--write-out", "%{http_code}\\t%{ssl_verify_result}\\t%{time_appconnect}\\t%{remote_ip}",
        "--connect-timeout", "4", "--max-time", str(TARGET_TIMEOUT),
    ]
    if endpoint:
        command.extend(["--socks5-hostname", endpoint])
    command.append(f"https://{host}/")

    process = None
    deadline = time.monotonic() + TARGET_TIMEOUT + 2
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=_clean_proxy_env(),
        )
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _stop_process(process)
                return {"ok": False, "cancelled": True, "target": host, "http_status": None, "error": "cancelled"}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _stop_process(process)
                return {"ok": False, "target": host, "http_status": None, "error": "probe_timeout"}
            try:
                stdout, stderr = process.communicate(timeout=min(0.15, remaining))
                break
            except subprocess.TimeoutExpired:
                continue

        parts = (stdout or "").strip().split("\t")
        parts += [""] * (4 - len(parts))
        code = int(parts[0]) if parts[0].isdigit() else None
        ssl_verify = int(parts[1]) if parts[1].isdigit() else None
        try:
            appconnect = float(parts[2]) if parts[2] else 0.0
        except ValueError:
            appconnect = 0.0
        connected = (
            process.returncode == 0
            and code is not None and 100 <= code <= 599
            and ssl_verify == 0 and appconnect > 0
        )
        error = "" if connected else ((stderr or "").strip()[:180] or f"curl_exit_{process.returncode}")
        return {
            "ok": connected,
            "target": host,
            "http_status": code,
            "ssl_verify_result": ssl_verify,
            "remote_ip": parts[3] or None,
            "error": error,
            "curl_exit": process.returncode,
        }
    except (OSError, subprocess.SubprocessError) as exc:
        if process is not None:
            _stop_process(process)
        return {"ok": False, "target": host, "http_status": None, "error": type(exc).__name__}


def probe_target(proxy: str, target: str, cancel_event: Event | None = None) -> dict:
    """Probe one SOCKS5 proxy against one configured destination, using remote DNS."""
    return _curl_target(proxy, target, cancel_event)


def probe(proxy: str) -> bool:
    """Compatibility helper: test the first default destination only."""
    return bool(probe_target(proxy, DEFAULT_TEST_TARGETS[0])["ok"])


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


def _mark_candidate_started(data_dir: Path, batch_id: str, proxy: str, targets: list[str]) -> str | None:
    """Atomically reserve a unique target and persist that this proxy really started."""
    with _LOCK:
        state = _load(data_dir)
        batch = state.get("active_batch")
        if not isinstance(batch, dict) or batch.get("id") != batch_id or batch.get("status") != "running":
            return None
        endpoint = parse_proxy(proxy)
        if not endpoint:
            return None
        tested = _tested_from_state(state)
        if endpoint in tested:
            return None
        cursor = int(state.get("target_cursor", 0) or 0)
        if not targets:
            return None
        target = targets[cursor % len(targets)]
        state["target_cursor"] = cursor + 1
        raw_tested = state.get("tested_proxies", [])
        if not isinstance(raw_tested, list):
            raw_tested = []
        if endpoint not in raw_tested:
            raw_tested.append(endpoint)
        state["tested_proxies"] = raw_tested[-MAX_ENTRIES:]
        batch["started_count"] = int(batch.get("started_count", 0)) + 1
        batch["last_started_proxy"] = endpoint
        batch["last_started_target"] = target
        _save(data_dir, state)
        return target


def _record_batch_result(data_dir: Path, batch_id: str, result: dict, *, cancelled: bool = False) -> None:
    with _LOCK:
        state = _load(data_dir)
        batch = state.get("active_batch")
        if isinstance(batch, dict) and batch.get("id") == batch_id:
            if cancelled:
                batch["cancelled_running_count"] = int(batch.get("cancelled_running_count", 0)) + 1
            else:
                batch["completed_count"] = int(batch.get("completed_count", 0)) + 1
        if not cancelled:
            state["last_target_test"] = result
            history = state.get("target_history", [])
            if not isinstance(history, list):
                history = []
            history.append(result)
            state["target_history"] = history[-TARGET_HISTORY_LIMIT:]
        _save(data_dir, state)


def _record_nonwinning_success(data_dir: Path, batch_id: str, result: dict) -> None:
    """Remember a near-simultaneous success without replacing the first winner."""
    endpoint = parse_proxy(result.get("proxy", ""))
    with _LOCK:
        state = _load(data_dir)
        if endpoint:
            state.setdefault("health", {})[endpoint] = {
                "ok": True, "checked": time.time(), "until": 0, "reason": "parallel_probe_ok"
            }
        batch = state.get("active_batch")
        if isinstance(batch, dict) and batch.get("id") == batch_id:
            batch["completed_count"] = int(batch.get("completed_count", 0)) + 1
        state["last_target_test"] = result
        history = state.get("target_history", [])
        if not isinstance(history, list):
            history = []
        history.append(result)
        state["target_history"] = history[-TARGET_HISTORY_LIMIT:]
        _save(data_dir, state)


def _claim_winner(data_dir: Path, batch_id: str, result: dict) -> bool:
    """Atomically select the first worker that obtained a verified HTTP response."""
    endpoint = parse_proxy(result.get("proxy", ""))
    if not endpoint:
        return False
    with _LOCK:
        state = _load(data_dir)
        batch = state.get("active_batch")
        if not isinstance(batch, dict) or batch.get("id") != batch_id or batch.get("winner_proxy"):
            return False
        now = time.time()
        state.setdefault("health", {})[endpoint] = {"ok": True, "checked": now, "until": 0}
        state["last_successful"] = endpoint
        state["last_successful_at"] = now
        state["manual_selected"] = endpoint
        batch["winner_proxy"] = endpoint
        batch["winner_target"] = result.get("target")
        batch["winner_http_status"] = result.get("http_status")
        batch["status"] = "winner_found"
        batch["completed_count"] = int(batch.get("completed_count", 0)) + 1
        state["last_target_test"] = result
        history = state.get("target_history", [])
        if not isinstance(history, list):
            history = []
        history.append(result)
        state["target_history"] = history[-TARGET_HISTORY_LIMIT:]
        _save(data_dir, state)
        return True


def _finish_batch(data_dir: Path, batch_id: str, winner: dict | None) -> dict:
    with _LOCK:
        state = _load(data_dir)
        batch = state.get("active_batch")
        if not isinstance(batch, dict) or batch.get("id") != batch_id:
            return _status_from_state(state, data_dir=data_dir)
        batch = dict(batch)
        batch["finished_at"] = time.time()
        batch["status"] = "selected" if winner else "exhausted"
        batch["not_started_count"] = max(0, int(batch.get("candidate_count", 0)) - int(batch.get("started_count", 0)))
        batch["duration_s"] = round(batch["finished_at"] - float(batch.get("started_at", batch["finished_at"])), 2)
        state["last_batch"] = batch
        state.pop("active_batch", None)
        _save(data_dir, state)
        return _status_from_state(state, data_dir=data_dir)


def selected_proxy(data_dir: Path) -> str | None:
    """Return the explicitly selected or most recently verified endpoint, if present."""
    with _LOCK:
        state = _load(data_dir)
        sources = {
            endpoint for item in state.get("sources", [])
            if isinstance(item, str) and (endpoint := parse_proxy(item))
        }
        manual = parse_proxy(state.get("manual_selected", "")) if state.get("manual_selected") else None
        last = parse_proxy(state.get("last_successful", "")) if state.get("last_successful") else None
        candidate = manual or last
        if candidate and candidate in sources:
            return candidate
        return None


def _test_one_candidate(data_dir: Path, batch_id: str, proxy: str, targets: list[str], cancel_event: Event, winner_lock: Lock) -> dict:
    if cancel_event.is_set():
        return {"ok": False, "cancelled": True, "proxy": proxy, "error": "cancelled_before_start"}
    target = _mark_candidate_started(data_dir, batch_id, proxy, targets)
    if not target:
        return {"ok": False, "cancelled": True, "proxy": proxy, "error": "not_started"}
    try:
        result = probe_target(proxy, target, cancel_event=cancel_event)
    except Exception as exc:
        result = {"ok": False, "target": target, "http_status": None, "error": type(exc).__name__}
    result.update({"proxy": proxy, "tested_at": time.time(), "reused": False})
    if result.get("cancelled"):
        _record_batch_result(data_dir, batch_id, result, cancelled=True)
        return result
    if result.get("ok"):
        with winner_lock:
            won = _claim_winner(data_dir, batch_id, result)
            if won:
                cancel_event.set()
                result["winner"] = True
                return result
        _record_nonwinning_success(data_dir, batch_id, result)
        result["winner"] = False
        return result
    failed(data_dir, proxy, "target_probe_failed")
    _record_batch_result(data_dir, batch_id, result)
    return result


def select_next(data_dir: Path) -> dict:
    """Test up to 20 never-tested SOCKS5 candidates with four workers; first HTTP response wins."""
    with _SELECTION_LOCK:
        with _LOCK:
            now = time.time()
            state = _load(data_dir)
            _refresh_state(state, now, force=False)
            if now - float(state.get("fetched_at", 0) or 0) >= STALE_TTL:
                state["sources"] = []
            sources = list(dict.fromkeys(
                endpoint for item in state.get("sources", [])
                if isinstance(item, str) and (endpoint := parse_proxy(item))
            ))
            tested = _tested_from_state(state)
            untested = [endpoint for endpoint in sources if endpoint not in tested]
            targets = load_targets(data_dir)
            if not sources:
                _save(data_dir, state)
                return {"ok": False, "message": "No SOCKS5 candidates are available. Refresh the proxy list first.", "status": _status_from_state(state, now, data_dir)}
            if not untested:
                _save(data_dir, state)
                return {"ok": False, "message": "All currently loaded SOCKS5 candidates have already been tested. Refresh the list to receive new candidates.", "status": _status_from_state(state, now, data_dir)}
            if not targets:
                return {"ok": False, "message": "No valid HTTPS test destinations are configured in test_targets.txt.", "status": _status_from_state(state, now, data_dir)}

            # Keep one unique destination per candidate even if the editable list is shortened.
            batch_candidates = untested[:min(MAX_BATCH_CANDIDATES, len(targets))]
            batch_id = uuid.uuid4().hex
            state.pop("direct_baseline", None)
            state["active_batch"] = {
                "id": batch_id,
                "status": "running",
                "worker_count": min(PROBE_WORKERS, len(batch_candidates)),
                "candidate_count": len(batch_candidates),
                "started_count": 0,
                "completed_count": 0,
                "cancelled_running_count": 0,
                "started_at": now,
                "winner_proxy": None,
                "winner_target": None,
            }
            _save(data_dir, state)

        cancel_event = Event()
        winner_lock = Lock()
        winner: dict | None = None
        executor = ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(batch_candidates)))
        futures = [
            executor.submit(_test_one_candidate, data_dir, batch_id, proxy, targets, cancel_event, winner_lock)
            for proxy in batch_candidates
        ]
        try:
            for future in as_completed(futures):
                try:
                    result = future.result()
                except Exception as exc:
                    LOG.warning("Proxy batch worker failed: %s", type(exc).__name__)
                    continue
                if result.get("winner"):
                    winner = result
                    cancel_event.set()
                    break
        finally:
            if winner:
                cancel_event.set()
            for future in futures:
                if not future.done():
                    future.cancel()
            executor.shutdown(wait=True, cancel_futures=True)

        current_status = _finish_batch(data_dir, batch_id, winner)
        batch = current_status.get("last_batch") or {}
        if winner:
            http_status = winner.get("http_status")
            return {
                "ok": True,
                "message": (
                    f"Selected {winner['proxy']} via {winner.get('target')} (HTTP {http_status}). "
                    f"Stopped the remaining probes; {batch.get('not_started_count', 0)} queued candidates were not tested. "
                    "This exact SOCKS5 proxy will be used for the Instagram download."
                ),
                "proxy": winner["proxy"],
                "test": winner,
                "batch": batch,
                "status": current_status,
            }
        return {
            "ok": False,
            "message": (
                f"No candidate in this batch returned a verified HTTPS response. "
                f"Started {batch.get('started_count', 0)} of {batch.get('candidate_count', 0)} candidates. "
                "Click Next Proxy to test the next untested batch."
            ),
            "batch": batch,
            "status": current_status,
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
    """Identify transport failures for health marking; this helper never rotates proxies."""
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
    print("No bulk scan was run; Next Proxy tests up to 20 untested candidates with four workers.")
    if not result["candidate_count"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
