"""Shared local routing: verified public SOCKS5 or the local V2Ray SOCKS inbound.

The system route is deliberately loopback-only. It does not depend on OS proxy
inheritance or TUN mode: public video downloads and Instagram's cookie-free CDN
requests connect to the local V2Ray SOCKS5/Mixed listener explicitly. Attached
Chrome continues to use its own configured network route.
"""
from __future__ import annotations

import json
import os
import socket
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import proxy_pool
from .errors import UPLOAD_HINT, ReelError

DEFAULT_SYSTEM_PROXY_PORT = 10808
_VALID_MODES = {"public", "system"}


def _settings_path(data_dir: Path) -> Path:
    return Path(data_dir) / "instagram_proxy.json"


def _valid_port(value) -> bool:
    return type(value) is int and 1 <= value <= 65535


def load_route_settings(data_dir: Path) -> dict:
    """Load the local Instagram route choice; public proxy remains the default."""
    try:
        raw = json.loads(_settings_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        raw = {}
    mode = raw.get("mode") if isinstance(raw, dict) else None
    port = raw.get("system_port") if isinstance(raw, dict) else None
    return {
        "mode": mode if mode in _VALID_MODES else "public",
        "system_port": port if _valid_port(port) else DEFAULT_SYSTEM_PROXY_PORT,
    }


def save_route_settings(data_dir: Path, mode: str, system_port: int) -> dict:
    """Persist a validated route choice without accepting arbitrary proxy hosts."""
    if mode not in _VALID_MODES:
        raise ReelError("invalid_proxy_mode", "Choose either a public proxy or System V2Ray.")
    if not _valid_port(system_port):
        raise ReelError("invalid_proxy_port", "The local V2Ray port must be an integer from 1 to 65535.")

    directory = Path(data_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    path = _settings_path(directory)
    temporary = path.with_name(path.name + ".tmp")
    payload = json.dumps(
        {"mode": mode, "system_port": system_port},
        separators=(",", ":"),
    )
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)
    return route_status(directory)


def system_v2ray_available(port: int, *, timeout: float = 0.6) -> bool:
    """Verify a local SOCKS5 listener, not merely an arbitrary open TCP port."""
    if not _valid_port(port):
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as client:
            client.settimeout(timeout)
            client.sendall(b"\x05\x01\x00")
            return client.recv(2) == b"\x05\x00"
    except OSError:
        return False


def route_status(data_dir: Path) -> dict:
    settings = load_route_settings(data_dir)
    return {
        **settings,
        "public_available": bool(proxy_pool.selected_proxy(data_dir)),
        "system_available": system_v2ray_available(settings["system_port"]),
    }


def _system_route(port: int) -> str:
    if not system_v2ray_available(port):
        raise ReelError(
            "system_proxy_unavailable",
            f"V2Ray SOCKS5/Mixed listener is not available at 127.0.0.1:{port}. "
            "Start V2Ray and verify its local inbound port.",
        )
    return f"socks5h://127.0.0.1:{port}"


def resolve_route(data_dir: Path) -> str:
    """Resolve the currently selected route, failing closed when unavailable."""
    settings = load_route_settings(data_dir)
    if settings["mode"] == "system":
        return _system_route(settings["system_port"])

    endpoint = proxy_pool.selected_proxy(data_dir)
    if not endpoint:
        raise ReelError(
            "proxy_required",
            "Select a verified public SOCKS5 proxy with Next Proxy, or choose System V2Ray.",
        )
    return proxy_pool.proxy_url(endpoint)


@dataclass(frozen=True)
class DownloadRoute:
    proxy: str | None = None
    # Only public pool endpoints may be passed to pool health bookkeeping.
    pool_endpoint: str | None = None


def resolve_download_route(data_dir: Path) -> DownloadRoute:
    """Pin one route for an anonymous Instagram or YouTube download.

    System V2Ray takes precedence over REEL_PROXY_ROTATION; its failure must
    never trigger public pool selection or a direct/environment-proxy request.
    In public mode retain the original pool-enabled/lazy-selection behavior.
    """
    settings = load_route_settings(data_dir)
    if settings["mode"] == "system":
        return DownloadRoute(proxy=_system_route(settings["system_port"]))
    if not proxy_pool.enabled():
        return DownloadRoute()

    endpoint = proxy_pool.selected_proxy(data_dir)
    if not endpoint:
        selection = proxy_pool.select_next(data_dir)
        endpoint = selection.get("proxy")
        if not endpoint:
            raise ReelError(
                "network_error",
                selection.get("message", "No SOCKS5 proxy completed a verified HTTPS probe."),
                UPLOAD_HINT,
            )
    return DownloadRoute(proxy=proxy_pool.proxy_url(endpoint), pool_endpoint=endpoint)


@contextmanager
def instagram_proxy_route(data_dir: Path):
    """Pin the selected Instagram route for one complete network operation."""
    from .instagram_transport import proxy_route

    route = resolve_route(data_dir)
    with proxy_route(route):
        yield route
