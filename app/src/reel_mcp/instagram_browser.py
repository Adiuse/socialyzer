"""Attach Instagram login to the user's already-running Google Chrome profile."""
from __future__ import annotations

import asyncio
import os
import secrets
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ReelError

LOGIN_URL = "https://www.instagram.com/accounts/login/"
LOGIN_TIMEOUT = 15 * 60
CHROME_PROFILE_ENV = "REEL_INSTAGRAM_CHROME_PROFILE"
CHROME_CDP_URL_ENV = "REEL_INSTAGRAM_CHROME_CDP_URL"
DEFAULT_CHROME_CDP_URL = "http://127.0.0.1:9222"


def chrome_profile_path(profile_dir=None):
    """Resolve the existing Chrome profile Socialyzer is allowed to attach to."""
    configured = profile_dir or os.environ.get(CHROME_PROFILE_ENV, "").strip()
    candidate = Path(configured).expanduser() if configured else (
        Path.home() / ".config" / "google-chrome" / "Default"
    )
    if candidate.is_symlink():
        raise ReelError("chrome_profile_unavailable", "The selected Chrome profile path must not be a symbolic link.")
    try:
        profile = candidate.resolve(strict=True)
    except OSError:
        raise ReelError(
            "chrome_profile_unavailable",
            "The selected Chrome profile does not exist. Check REEL_INSTAGRAM_CHROME_PROFILE.",
        ) from None
    if not profile.is_dir():
        raise ReelError("chrome_profile_unavailable", "The selected Chrome profile is not a directory.")
    return profile


def chrome_cdp_url():
    """Only permit a loopback DevTools endpoint; it grants full browser control."""
    value = os.environ.get(CHROME_CDP_URL_ENV, DEFAULT_CHROME_CDP_URL).strip()
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        port = None
        parts = urlsplit("")
    if (parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1")
            or port is None or parts.username or parts.password or parts.query or parts.fragment):
        raise ReelError(
            "chrome_cdp_unsafe",
            "The Chrome DevTools endpoint must be a local HTTP address such as http://127.0.0.1:9222.",
        )
    return value.rstrip("/")


def validate_attached_chrome_route(route):
    """An already-running Chrome cannot be given a per-tab Playwright proxy."""
    try:
        parts = urlsplit(route)
        port = parts.port
    except (TypeError, ValueError):
        port = None
        parts = urlsplit("")
    if parts.scheme != "socks5h" or parts.hostname != "127.0.0.1" or port is None:
        raise ReelError(
            "chrome_route_unsupported",
            "Login uses the network route already configured in your existing Chrome. "
            "Select System V2Ray in Socialyzer and configure Chrome to use the same local V2Ray proxy. "
            "A public SOCKS5 proxy cannot be applied to an already-running Chrome profile.",
        )


async def _read_profile_path(context):
    """Read Chrome's own chrome://version value before touching any user tab."""
    probe = await context.new_page()
    try:
        await probe.goto("chrome://version", wait_until="domcontentloaded", timeout=10000)
        value = await probe.locator("#profile_path").inner_text(timeout=5000)
        return Path(value.strip()).expanduser().resolve(strict=True)
    except Exception:
        raise ReelError(
            "chrome_profile_unverified",
            "Could not verify the Chrome profile attached on port 9222. "
            "Open chrome://version in the intended Chrome profile and check its Profile Path.",
        ) from None
    finally:
        with suppress(Exception):
            await probe.close()


def browser_options(route, *, headless=False, sandbox=True):
    """Options for the isolated Chromium proxy smoke test; interactive login attaches to Chrome."""
    parts = urlsplit(route)
    if parts.scheme != "socks5h" or not parts.hostname or parts.port is None:
        raise ReelError("proxy_required", "A selected SOCKS5 proxy is required.")
    return {
        "headless": headless,
        "chromium_sandbox": sandbox,
        "proxy": {"server": "socks5://" + parts.netloc, "bypass": "<-loopback>"},
        "ignore_default_args": [
            "--disable-background-networking",
            "--disable-sync",
            "--password-store=basic",
            "--enable-automation",
        ],
        "args": [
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
        if name in cookies and cookies[name] != value:
            raise ReelError("session_unverified", "Ambiguous Instagram session. Start a new browser connection.")
        cookies[name] = value
    return cookies


async def launch_browser(route, profile_dir=None):
    """Attach to the existing Chrome profile and never launch or close a browser process."""
    validate_attached_chrome_route(route)
    profile = chrome_profile_path(profile_dir)
    endpoint = chrome_cdp_url()
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise ReelError("dependency_missing", "Install reel-mcp[instagram] and Playwright.") from None

    manager = await async_playwright().start()
    try:
        browser = await manager.chromium.connect_over_cdp(endpoint, timeout=10000)
        if not browser.contexts:
            raise ReelError("chrome_context_unavailable", "The existing Chrome browser has no attachable profile.")
        # The first context is Chrome's regular profile; incognito contexts are not used.
        context = browser.contexts[0]
        actual_profile = await _read_profile_path(context)
        if actual_profile != profile:
            raise ReelError(
                "chrome_profile_mismatch",
                "The Chrome window on port 9222 is not using the selected Default profile. "
                "Socialyzer did not open another browser or access a different profile.",
            )
        return manager, browser, context
    except BaseException as exc:
        with suppress(Exception):
            await manager.stop()
        if isinstance(exc, (ReelError, asyncio.CancelledError)):
            raise
        raise ReelError(
            "chrome_attach_failed",
            "Could not attach to your existing Google Chrome on 127.0.0.1:9222. "
            "Keep the intended Chrome profile open with remote debugging enabled.",
        ) from None


@dataclass
class PendingLogin:
    token: str
    route: str
    manager: object
    browser: object
    context: object
    page: object
    expires: float
    expiry_task: asyncio.Task | None = None
    limited: bool = False


class InstagramBrowserLogin:
    """One Instagram login tab in the user's existing Chrome profile."""
    def __init__(self, accounts, launcher=None, timeout=LOGIN_TIMEOUT, profile_dir=None):
        self.accounts = accounts
        self.profile_dir = Path(profile_dir).expanduser() if profile_dir is not None else None
        self.launcher = launcher or (lambda route: launch_browser(route, self.profile_dir))
        self.timeout = timeout
        self.lock = asyncio.Lock()
        self.pending = None
        self.last_error = None

    def _active(self):
        entry = self.pending
        browser_alive = bool(entry and entry.browser and entry.browser.is_connected())
        page_alive = bool(entry and entry.page and not entry.page.is_closed())
        return bool(entry and entry.expires > time.monotonic() and browser_alive and page_alive)

    async def _close_locked(self):
        entry, self.pending = self.pending, None
        if not entry:
            return
        if entry.expiry_task and entry.expiry_task is not asyncio.current_task():
            entry.expiry_task.cancel()
        # This is an attached browser: close only Socialyzer's login tab.
        # Never close the default context or the user's Chrome process.
        with suppress(Exception):
            await entry.page.close()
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
            manager = browser = context = page = None
            try:
                manager, browser, context = await self.launcher(route)
                # Always create a new tab; never navigate or reuse the user's tabs.
                page = await context.new_page()
                entry = PendingLogin(
                    secrets.token_urlsafe(24), route, manager, browser, context, page,
                    time.monotonic() + self.timeout,
                )
                self.pending = entry
                page.on("response", lambda response: self._response(entry, response))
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
                    if page:
                        with suppress(Exception):
                            await page.close()
                    if manager:
                        with suppress(Exception):
                            await manager.stop()
                if isinstance(exc, (ReelError, asyncio.CancelledError)):
                    raise
                raise ReelError(
                    "browser_launch_failed",
                    "Could not open a new Instagram tab in the existing Chrome profile. "
                    "Check the selected System V2Ray route and the Chrome DevTools connection.",
                ) from None

    async def finish(self, token):
        async with self.lock:
            if not self._active() or not isinstance(token, str) or token != self.pending.token:
                if not self._active():
                    await self._close_locked()
                raise ReelError("browser_expired", "The login tab is no longer available. Open it again.")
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
                                "Could not read the Instagram login tab. Complete login and try again.") from None
            await self._close_locked()
            self.last_error = None
            return result

    async def cancel(self, token):
        async with self.lock:
            if self.pending and isinstance(token, str) and token == self.pending.token:
                await self._close_locked()
            return {"ok": True}
