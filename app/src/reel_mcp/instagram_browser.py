"""Attach to the user's existing Chrome profile using the Hubsup Puppeteer bridge.

Chrome owns its cookies and storage. Socialyzer never exports or persists them.
Instagram requests execute with fetch() inside the authenticated Chrome page.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import ReelError

CHROME_PROFILE_ENV = "REEL_INSTAGRAM_CHROME_PROFILE"
BRIDGE_DIR = Path(__file__).resolve().parents[2] / "browser_bridge"
BRIDGE_SCRIPT = BRIDGE_DIR / "bridge.mjs"
PACKAGE_FILE = BRIDGE_DIR / "node_modules" / "puppeteer-core" / "package.json"
PROFILE_DEFAULT = Path.home() / ".config" / "google-chrome" / "Default"
SAFE_ERROR_TYPES = frozenset({
    "Error", "TypeError", "ReferenceError", "SyntaxError", "ProtocolError",
    "TimeoutError", "NetworkError", "TargetCloseError", "AbortError", "SecurityError",
})


def chrome_profile_path(profile_dir=None):
    configured = profile_dir or os.environ.get(CHROME_PROFILE_ENV, "").strip()
    candidate = Path(configured).expanduser() if configured else PROFILE_DEFAULT
    if candidate.is_symlink():
        raise ReelError("chrome_profile_unavailable", "The selected Chrome profile path must not be a symbolic link.")
    try:
        profile = candidate.resolve(strict=True)
    except OSError:
        raise ReelError("chrome_profile_unavailable", "The selected Chrome profile does not exist.") from None
    if not profile.is_dir():
        raise ReelError("chrome_profile_unavailable", "The selected Chrome profile is not a directory.")
    return profile


def validate_attached_chrome_route(route):
    """An attached Chrome uses its own proxy; only the configured local V2Ray route is supported."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(route)
        port = parts.port
    except (TypeError, ValueError):
        parts, port = urlsplit(""), None
    if (parts.scheme != "socks5h" or parts.hostname != "127.0.0.1" or port is None
            or parts.username or parts.password or parts.path not in ("", "/")):
        raise ReelError(
            "chrome_route_unsupported",
            "Chrome authentication uses the network route configured in Chrome. "
            "Select System V2Ray in Socialyzer and configure Chrome to use the same local V2Ray listener.",
        )


class BrowserBridgeError(RuntimeError):
    def __init__(self, code: str, *, stage: str | None = None, error_type: str | None = None):
        self.code = code if isinstance(code, str) and re.fullmatch(r"browser_[a-z0-9_]{1,48}", code) else "browser_transport_error"
        self.stage = stage if isinstance(stage, str) and re.fullmatch(r"[a-z0-9_]{1,48}", stage) else "unknown"
        self.error_type = error_type if isinstance(error_type, str) and error_type in SAFE_ERROR_TYPES else "UnknownError"
        super().__init__(self.code)


@dataclass
class _Pending:
    event: threading.Event
    response: dict | None = None


class BrowserSessionManager:
    """One local Node bridge; requests share a Chrome page and the real browser session."""
    def __init__(self):
        self._lifecycle = threading.RLock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}
        self._process: subprocess.Popen | None = None
        self._configured_profile_dir = None

    def configure_profile(self, profile_dir=None):
        if profile_dir is not None:
            self._configured_profile_dir = profile_dir

    def _expected_profile(self):
        return chrome_profile_path(self._configured_profile_dir)

    def check_installed(self):
        node = shutil.which("node")
        if not node:
            raise ReelError("browser_bridge_node_missing", "Node.js 22.12 or newer is required for the Chrome bridge.")
        try:
            version = subprocess.run([node, "--version"], check=True, capture_output=True,
                                     text=True, timeout=5).stdout.strip().lstrip("v").split(".")
            major, minor = int(version[0]), int(version[1])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            raise ReelError("browser_bridge_node_unsupported", "Could not verify the installed Node.js version.") from None
        if major < 22 or (major == 22 and minor < 12):
            raise ReelError("browser_bridge_node_unsupported", "Node.js 22.12 or newer is required.")
        if not BRIDGE_SCRIPT.is_file() or not PACKAGE_FILE.is_file():
            raise ReelError(
                "browser_bridge_not_installed",
                f"Chrome bridge dependencies are missing. Run: cd {BRIDGE_DIR} && npm ci",
            )

    @staticmethod
    def _minimal_env():
        keep = ("HOME", "USER", "LOGNAME", "PATH", "DISPLAY", "WAYLAND_DISPLAY",
                "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "DBUS_SESSION_BUS_ADDRESS",
                "LANG", "LC_ALL")
        env = {key: os.environ[key] for key in keep if key in os.environ}
        env["PATH"] = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        return env

    def _ensure_process(self):
        with self._lifecycle:
            if self._process is not None and self._process.poll() is None:
                return self._process
            self.check_installed()
            node = shutil.which("node")
            try:
                process = subprocess.Popen(
                    [node, str(BRIDGE_SCRIPT)], cwd=str(BRIDGE_DIR), env=self._minimal_env(),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, encoding="utf-8", bufsize=1, close_fds=True,
                )
            except OSError:
                raise ReelError("browser_bridge_start_failed", "Could not start the local Chrome bridge.") from None
            self._process = process
            threading.Thread(target=self._read_responses, args=(process,),
                             name="socialyzer-chrome-bridge-reader", daemon=True).start()
            return process

    def _read_responses(self, process):
        try:
            assert process.stdout is not None
            for line in process.stdout:
                try:
                    message = json.loads(line)
                    request_id = message.get("id")
                except (ValueError, AttributeError):
                    continue
                if not isinstance(request_id, str):
                    continue
                with self._pending_lock:
                    pending = self._pending.get(request_id)
                    if pending is not None:
                        pending.response = message
                        pending.event.set()
        finally:
            with self._pending_lock:
                for pending in self._pending.values():
                    if pending.response is None:
                        pending.response = {"ok": False, "error": "browser_bridge_exited", "stage": "bridge_io"}
                        pending.event.set()

    def call(self, action, *, timeout=60, **payload):
        process = self._ensure_process()
        request_id = uuid.uuid4().hex
        pending = _Pending(threading.Event())
        with self._pending_lock:
            self._pending[request_id] = pending
        message = {"id": request_id, "action": action, **payload}
        try:
            with self._write_lock:
                if process.poll() is not None or process.stdin is None:
                    raise BrowserBridgeError("browser_bridge_exited", stage="bridge_io")
                process.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
                process.stdin.flush()
            if not pending.event.wait(timeout):
                raise BrowserBridgeError("browser_bridge_timeout", stage="bridge_wait")
            response = pending.response or {}
            if response.get("ok") is not True:
                raise BrowserBridgeError(
                    response.get("error", "browser_transport_error"),
                    stage=response.get("stage"),
                    error_type=response.get("error_type"),
                )
            result = response.get("result")
            if not isinstance(result, dict):
                raise BrowserBridgeError("browser_bridge_invalid_response", stage="bridge_protocol")
            return result
        except (BrokenPipeError, OSError):
            raise BrowserBridgeError("browser_bridge_exited", stage="bridge_io") from None
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)

    def open_instagram(self, profile_dir=None):
        self.configure_profile(profile_dir)
        profile = self._expected_profile()
        try:
            result = self.call("open_instagram", timeout=45, expected_profile=str(profile))
        except BrowserBridgeError as exc:
            if exc.code == "browser_profile_mismatch":
                raise ReelError(
                    "chrome_profile_mismatch",
                    "The attached Chrome process is not using the selected Default profile. Socialyzer did not read or change another profile.",
                ) from None
            if exc.code == "browser_profile_unverified":
                raise ReelError("chrome_profile_unverified", "Could not verify the profile attached to Chrome.") from None
            raise ReelError(
                "chrome_attach_failed",
                "Could not attach to the existing Google Chrome using Puppeteer's Chrome channel. "
                "Keep the intended Chrome profile open.",
            ) from None
        if result.get("connected") is not True:
            raise ReelError("chrome_attach_failed", "Chrome did not report an active browser connection.")
        return result

    def viewer_id(self):
        try:
            result = self.call("viewer_id", timeout=45, expected_profile=str(self._expected_profile()))
        except BrowserBridgeError as exc:
            if exc.code == "browser_profile_mismatch":
                raise ReelError("chrome_profile_mismatch", "The attached Chrome process is not using the selected Default profile.") from None
            if exc.code == "browser_profile_unverified":
                raise ReelError("chrome_profile_unverified", "Could not verify the profile attached to Chrome.") from None
            raise ReelError("browser_identity_unavailable", "Could not read the signed-in identity from the Instagram page in Chrome.") from None
        value = result.get("viewer_id")
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,24}", value) or value == "0":
            raise ReelError(
                "browser_not_logged_in",
                "Instagram is not signed in within the selected Chrome profile. Sign in there, then connect again.",
            )
        return value

    def fetch(self, *, url, method, headers, body_base64="", referer="", timeout=60):
        try:
            return self.call(
                "fetch", timeout=timeout, url=url, method=method,
                headers=headers, body_base64=body_base64, referer=referer,
                expected_profile=str(self._expected_profile()),
            )
        except BrowserBridgeError as exc:
            if exc.code == "browser_profile_mismatch":
                raise ReelError("chrome_profile_mismatch", "The attached Chrome process is not using the selected Default profile.") from None
            if exc.code == "browser_profile_unverified":
                raise ReelError("chrome_profile_unverified", "Could not verify the profile attached to Chrome.") from None
            if exc.code in ("browser_session_lost", "browser_connection_unavailable", "browser_bridge_exited"):
                raise ReelError("chrome_session_lost", "The existing Chrome connection was lost. Reconnect Chrome.") from None
            if exc.code == "browser_response_too_large":
                raise ReelError("instagram_response_too_large", "Instagram returned an unexpectedly large response.") from None
            raise ReelError("browser_transport_error", "The Instagram request could not run inside the Chrome session.") from None

    def status(self):
        process = self._process
        if process is None or process.poll() is not None:
            return {"connected": False, "page_open": False}
        try:
            result = self.call("status", timeout=5)
            return {"connected": result.get("connected") is True, "page_open": result.get("page_open") is True}
        except (BrowserBridgeError, ReelError):
            return {"connected": False, "page_open": False}

    def shutdown(self):
        with self._lifecycle:
            process = self._process
        if process is None:
            return
        try:
            if process.poll() is None:
                try:
                    self.call("shutdown", timeout=8)
                except (BrowserBridgeError, ReelError):
                    pass
                if process.stdin is not None:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
        finally:
            with self._lifecycle:
                if self._process is process:
                    self._process = None


_SESSION = BrowserSessionManager()


def manager():
    return _SESSION


class InstagramBrowserLogin:
    """Compatibility wrapper for the WebUI's Connect Chrome action."""
    def __init__(self, accounts, profile_dir=None):
        self.accounts = accounts
        self.profile_dir = profile_dir
        manager().configure_profile(profile_dir)

    async def status(self):
        return await asyncio.to_thread(manager().status)

    async def start(self):
        return await asyncio.to_thread(self.accounts.connect_chrome, self.profile_dir)

    async def close(self):
        await asyncio.to_thread(manager().shutdown)
