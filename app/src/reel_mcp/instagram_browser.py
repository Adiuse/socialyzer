"""Interactive, isolated Google Chrome login for the local Instagram account library."""
from __future__ import annotations

import asyncio
import os
import secrets
import shutil
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ReelError

LOGIN_URL = "https://www.instagram.com/accounts/login/"
LOGIN_TIMEOUT = 15 * 60
CHROME_EXECUTABLE_ENV = "REEL_INSTAGRAM_CHROME_EXECUTABLE"


def chrome_launch_options():
    """Select branded Google Chrome, never silently fall back to bundled Chromium."""
    configured = os.environ.get(CHROME_EXECUTABLE_ENV, "").strip()
    if configured:
        executable = shutil.which(configured) or str(Path(configured).expanduser())
        path = Path(executable)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ReelError(
                "chrome_missing",
                f"{CHROME_EXECUTABLE_ENV} must point to an executable Google Chrome binary.",
            )
        return {"executable_path": str(path.resolve())}

    if shutil.which("google-chrome-stable") or shutil.which("google-chrome"):
        # Playwright's branded channel lookup is preferable to a hard-coded
        # executable_path for the system Chrome installation.
        return {"channel": "chrome"}

    for candidate in (
        Path("/opt/google/chrome/google-chrome"),
        Path("/usr/bin/google-chrome-stable"),
        Path("/usr/bin/google-chrome"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return {"executable_path": str(candidate)}

    raise ReelError(
        "chrome_missing",
        "Google Chrome Stable was not found. Install Google Chrome or set "
        f"{CHROME_EXECUTABLE_ENV} to its executable path.",
    )


def prepare_chrome_profile(profile_dir):
    """Create a private automation profile and reject Chrome's everyday profile."""
    if profile_dir is None:
        raise ReelError(
            "chrome_profile_unavailable",
            "A dedicated Socialyzer Chrome profile directory is not configured.",
        )

    candidate = Path(profile_dir).expanduser()
    if candidate.is_symlink():
        raise ReelError(
            "chrome_profile_unavailable",
            "The dedicated Socialyzer Chrome profile must not be a symbolic link.",
        )
    profile = candidate.resolve()
    home_config = Path.home() / ".config"
    protected_roots = (
        home_config / "google-chrome",
        home_config / "chromium",
        home_config / "google-chrome-beta",
        home_config / "google-chrome-unstable",
    )
    if any(profile == root or root in profile.parents for root in protected_roots):
        raise ReelError(
            "unsafe_chrome_profile",
            "Socialyzer cannot use your everyday Chrome or Chromium profile. "
            "Use a separate dedicated profile directory.",
        )

    try:
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(profile, 0o700)
    except OSError:
        raise ReelError(
            "chrome_profile_unavailable",
            "Could not create or secure the dedicated Socialyzer Chrome profile directory.",
        ) from None
    return profile


def browser_options(route, *, headless=False, sandbox=True):
    parts = urlsplit(route)
    if parts.scheme != "socks5h" or not parts.hostname or parts.port is None:
        raise ReelError("proxy_required", "A selected SOCKS5 proxy is required.")
    # Chromium uses proxy-side DNS for SOCKS5. The proxy host is an IP
    # (validated by proxy_pool), so forbid target DNS from escaping locally.
    return {
        "headless": headless,
        "chromium_sandbox": sandbox,
        "proxy": {"server": "socks5://" + parts.netloc, "bypass": "<-loopback>"},
        # Restore Chrome's normal account/passkey behavior. Playwright's
        # automation defaults disable background networking and sync, force a
        # basic password store, and expose automation mode. Remove only those
        # switches; proxy, DNS and WebRTC protections below remain enforced.
        "ignore_default_args": [
            "--disable-background-networking",
            "--disable-sync",
            "--password-store=basic",
            "--enable-automation",
        ],
        "args": [
            # Exclude the proxy itself from the DNS guard; Chrome's host
            # resolver also processes literal-IP proxy endpoints.
            f"--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE {parts.hostname}",
            "--disable-quic",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ],
    }


def session_cookies(entries):
    """Import only cookies applicable to the official Instagram login origin."""
    cookies = {}
    for entry in entries:
        domain = entry.get("domain", "").lower()
        if domain not in ("instagram.com", ".instagram.com", "www.instagram.com", ".www.instagram.com"):
            continue
        expires = entry.get("expires", -1)
        if entry.get("path") != "/" or (expires not in (-1, 0) and expires <= time.time()):
            continue
        name, value = entry.get("name"), entry.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if name == "sessionid" and not entry.get("secure"):
            continue
        # Reject ambiguous identities rather than choose one silently.
        if name in cookies and cookies[name] != value:
            raise ReelError("session_unverified", "Ambiguous Instagram session. Start a new browser connection.")
        cookies[name] = value
    return cookies


async def launch_browser(route, profile_dir):
    """Launch branded Chrome with a persistent, isolated Socialyzer profile."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise ReelError("dependency_missing", "Install reel-mcp[instagram] and Playwright.") from None

    profile = prepare_chrome_profile(profile_dir)
    chrome_options = chrome_launch_options()
    manager = await async_playwright().start()
    context = None
    try:
        context = await manager.chromium.launch_persistent_context(
            str(profile),
            **chrome_options,
            **browser_options(route),
            ignore_https_errors=False,
            accept_downloads=False,
            viewport=None,
        )
        # Closing a persistent context also closes its browser process.
        return manager, context.browser, context
    except BaseException:
        if context is not None:
            with suppress(Exception):
                await context.close()
        with suppress(Exception):
            await manager.stop()
        raise


@dataclass
class PendingLogin:
    token: str
    route: str
    manager: object
    browser: object
    context: object
    expires: float
    expiry_task: asyncio.Task | None = None
    limited: bool = False


class InstagramBrowserLogin:
    """One explicitly initiated window using Socialyzer's own persistent Chrome profile."""
    def __init__(self, accounts, launcher=None, timeout=LOGIN_TIMEOUT, profile_dir=None):
        self.accounts = accounts
        self.profile_dir = Path(profile_dir) if profile_dir is not None else None
        self.launcher = launcher or (lambda route: launch_browser(route, self.profile_dir))
        self.timeout = timeout
        self.lock = asyncio.Lock()
        self.pending = None
        self.last_error = None

    def _active(self):
        entry = self.pending
        browser_alive = bool(entry and (entry.browser is None or entry.browser.is_connected()))
        return bool(entry and entry.expires > time.monotonic() and browser_alive
                    and any(not p.is_closed() for p in entry.context.pages))

    async def _close_locked(self):
        entry, self.pending = self.pending, None
        if not entry:
            return
        if entry.expiry_task and entry.expiry_task is not asyncio.current_task():
            entry.expiry_task.cancel()
        with suppress(Exception):
            await entry.context.close()
        if entry.browser is not None:
            with suppress(Exception):
                await entry.browser.close()
        with suppress(Exception):
            await entry.manager.stop()

    async def close(self):
        async with self.lock:
            await self._close_locked()

    async def _expire(self, entry):
        await asyncio.sleep(max(0, entry.expires - time.monotonic()))
        async with self.lock:
            if self.pending is entry:
                await self._close_locked()

    async def _rate_limited(self, entry):
        async with self.lock:
            if self.pending is entry:
                await asyncio.to_thread(self.accounts.pause_browser_login)
                self.last_error = "rate_limited"
                await self._close_locked()

    def _response(self, entry, response):
        host = urlsplit(response.url).hostname or ""
        if (response.status == 429 and (host == "instagram.com" or host.endswith(".instagram.com"))
                and not entry.limited):
            entry.limited = True
            asyncio.create_task(self._rate_limited(entry))

    def _public(self):
        if self.pending:
            return {"status": "browser_open", "token": self.pending.token}
        return {"status": "idle", "code": self.last_error}

    async def status(self):
        async with self.lock:
            if self.pending and not self._active():
                await self._close_locked()
            return self._public()

    async def start(self):
        async with self.lock:
            route = await asyncio.to_thread(self.accounts.browser_login_route)
            if self._active() and self.pending.route == route:
                return self._public()
            await self._close_locked()
            self.last_error = None
            manager = browser = context = None
            try:
                manager, browser, context = await self.launcher(route)
                entry = PendingLogin(secrets.token_urlsafe(24), route, manager, browser, context,
                                     time.monotonic() + self.timeout)
                self.pending = entry
                context.on("response", lambda response: self._response(entry, response))
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(LOGIN_URL, wait_until="commit", timeout=30000)
                if entry.limited:
                    await asyncio.to_thread(self.accounts.pause_browser_login)
                    self.last_error = "rate_limited"
                    raise ReelError("rate_limited", "Instagram limited requests; wait before retrying.")
                entry.expiry_task = asyncio.create_task(self._expire(entry))
                return self._public()
            except BaseException as exc:
                if self.pending:
                    await self._close_locked()
                else:
                    if context:
                        with suppress(Exception):
                            await context.close()
                    if browser:
                        with suppress(Exception):
                            await browser.close()
                    if manager:
                        with suppress(Exception):
                            await manager.stop()
                if isinstance(exc, (ReelError, asyncio.CancelledError)):
                    raise
                # Do not expose Playwright logs, URLs containing tokens or profile details.
                raise ReelError(
                    "browser_launch_failed",
                    "Could not open Google Chrome for Instagram login. Check the selected proxy, "
                    "desktop display, Chrome installation and dedicated profile permissions. "
                    "Close any other Socialyzer login window using the same profile.",
                ) from None

    async def finish(self, token):
        async with self.lock:
            if not self._active() or not isinstance(token, str) or token != self.pending.token:
                if not self._active():
                    await self._close_locked()
                raise ReelError("browser_expired", "The login window is no longer available. Open it again.")
            entry = self.pending
            if entry.limited:
                await asyncio.to_thread(self.accounts.pause_browser_login)
                self.last_error = "rate_limited"
                await self._close_locked()
                raise ReelError("rate_limited", "Instagram limited requests; wait before retrying.")
            try:
                if await asyncio.to_thread(self.accounts.browser_login_route) != entry.route:
                    raise ReelError("proxy_changed", "The selected proxy changed. Start a new browser connection.")
                cookies = session_cookies(await entry.context.cookies(["https://www.instagram.com/"]))
                result = await asyncio.to_thread(self.accounts.import_browser_session, cookies, entry.route)
            except ReelError as exc:
                if exc.code in ("proxy_changed", "rate_limited"):
                    await self._close_locked()
                raise
            except Exception:
                raise ReelError("browser_not_logged_in",
                                "Could not read the Instagram login window. Complete login and try again.") from None
            await self._close_locked()
            self.last_error = None
            return result

    async def cancel(self, token):
        async with self.lock:
            if self.pending and isinstance(token, str) and token == self.pending.token:
                await self._close_locked()
            return {"ok": True}
