"""Browser authorization tests: no real account, credentials or external network."""
import asyncio
import socketserver
import time
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest

from reel_mcp.errors import ReelError
from reel_mcp import instagram_browser
from reel_mcp.instagram_browser import (
    InstagramBrowserLogin, browser_options, session_cookies, LOGIN_URL,
)


def cookie(name, value, domain=".instagram.com", **extra):
    return {"name": name, "value": value, "domain": domain, "path": "/",
            "expires": -1, "secure": True, **extra}


def entries():
    return [cookie("sessionid", "secret-cookie"), cookie("csrftoken", "fake-csrf"),
            cookie("ds_user_id", "42")]


class FakeLocator:
    def __init__(self, value):
        self.value = value

    async def inner_text(self, **kwargs):
        return self.value


class FakePage:
    def __init__(self, profile_path=None):
        self.closed = False
        self.listeners = {}
        self.profile_path = profile_path

    async def goto(self, url, **kwargs):
        if url == "chrome://version":
            assert self.profile_path is not None
            return
        assert url == LOGIN_URL

    def locator(self, selector):
        assert selector == "#profile_path"
        return FakeLocator(self.profile_path)

    def on(self, event, callback):
        self.listeners[event] = callback

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, profile_path=None):
        self.pages = [FakePage()]  # An existing user tab that Socialyzer must preserve.
        self.closed = False
        self.entries = entries()
        self.listeners = {}
        self.profile_path = profile_path

    def on(self, event, callback):
        self.listeners[event] = callback

    async def new_page(self):
        page = FakePage(self.profile_path)
        self.pages.append(page)
        return page

    async def cookies(self, urls):
        assert urls == ["https://www.instagram.com/"]
        return self.entries

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, context=None):
        self.closed = False
        self.context = context or FakeContext()
        self.contexts = [self.context]

    def is_connected(self):
        return not self.closed

    async def new_context(self, **kwargs):
        assert kwargs == {"ignore_https_errors": False, "accept_downloads": False}
        return self.context

    async def close(self):
        self.closed = True


class FakeManager:
    def __init__(self):
        self.stopped = False

    async def stop(self):
        self.stopped = True


def fake_launcher(opened=None):
    async def launch(route):
        assert route.startswith("socks5h://")
        manager, browser = FakeManager(), FakeBrowser()
        if opened is not None:
            opened.append((route, manager, browser))
        return manager, browser, browser.context
    return launch


class Accounts:
    def __init__(self):
        self.route = "socks5h://8.8.8.8:1080"
        self.imports = []
        self.paused = False

    def browser_login_route(self):
        if self.paused:
            raise ReelError("rate_limited", "Paused")
        if not self.route:
            raise ReelError("proxy_required", "Select a proxy")
        return self.route

    def import_browser_session(self, cookies, route):
        assert route == self.route
        if not cookies.get("sessionid"):
            raise ReelError("browser_not_logged_in", "Sign in first")
        self.imports.append((cookies, route))
        return {"id": "42", "username": "owner"}

    def pause_browser_login(self):
        self.paused = True


def test_browser_login_finish_and_reuse_pending_tab_without_closing_chrome():
    async def exercise():
        accounts, opened = Accounts(), []
        flow = InstagramBrowserLogin(accounts, launcher=fake_launcher(opened))
        result = await flow.start()
        assert result["status"] == "browser_open"
        assert await flow.start() == result and len(opened) == 1
        assert await flow.status() == result
        assert accounts.imports == []
        route, manager, browser = opened[0]
        existing_tab = browser.context.pages[0]
        login_tab = browser.context.pages[-1]
        browser.context.entries += [cookie("secret", "not-for-instagram", domain=".example.com")]
        account = await flow.finish(result["token"])
        assert account == {"id": "42", "username": "owner"}
        assert accounts.imports == [({"sessionid": "secret-cookie", "csrftoken": "fake-csrf",
                                      "ds_user_id": "42"}, route)]
        assert login_tab.closed and not existing_tab.closed
        assert not browser.context.closed and not browser.closed and manager.stopped
        assert (await flow.status())["status"] == "idle"
        with pytest.raises(ReelError) as err:
            await flow.finish(result["token"])
        assert err.value.code == "browser_expired"
    asyncio.run(exercise())


def test_browser_missing_login_cancel_and_proxy_change():
    async def exercise():
        accounts, opened = Accounts(), []
        flow = InstagramBrowserLogin(accounts, launcher=fake_launcher(opened))
        accounts.route = None
        with pytest.raises(ReelError) as err:
            await flow.start()
        assert err.value.code == "proxy_required" and opened == []
        accounts.route = "socks5h://8.8.8.8:1080"
        start = await flow.start()
        login_tab = opened[0][2].context.pages[-1]
        opened[0][2].context.entries = []
        with pytest.raises(ReelError) as err:
            await flow.finish(start["token"])
        assert err.value.code == "browser_not_logged_in"
        assert not login_tab.closed
        with pytest.raises(ReelError):
            await flow.finish("wrong-token")
        assert not login_tab.closed
        accounts.route = "socks5h://1.1.1.1:1081"
        with pytest.raises(ReelError) as err:
            await flow.finish(start["token"])
        assert err.value.code == "proxy_changed" and login_tab.closed
        assert not opened[0][2].closed and not opened[0][2].context.closed
        start = await flow.start()
        second_tab = opened[1][2].context.pages[-1]
        await flow.cancel(start["token"])
        assert second_tab.closed and not opened[1][2].closed
        assert not accounts.imports
    asyncio.run(exercise())


def test_browser_expiration_close_and_rate_limit_only_close_login_tab():
    async def exercise():
        accounts, opened = Accounts(), []
        flow = InstagramBrowserLogin(accounts, launcher=fake_launcher(opened), timeout=.02)
        await flow.start()
        first_browser = opened[0][2]
        first_tab = first_browser.context.pages[-1]
        existing_tab = first_browser.context.pages[0]
        await asyncio.sleep(.06)
        assert first_tab.closed and not existing_tab.closed
        assert not first_browser.closed and not first_browser.context.closed

        await flow.start()
        browser = opened[1][2]
        login_tab = browser.context.pages[-1]
        login_tab.listeners["response"](
            SimpleNamespace(status=429, url="https://www.instagram.com/api/test")
        )
        for _ in range(50):
            if login_tab.closed:
                break
            await asyncio.sleep(.01)
        assert accounts.paused and login_tab.closed
        assert not browser.closed and not browser.context.closed
        assert (await flow.status())["code"] == "rate_limited"
        await flow.close()
    asyncio.run(exercise())


def test_cookie_scope_and_expiry():
    result = session_cookies(entries() + [
        cookie("foreign", "ignore", domain=".evil.instagram.com"),
        cookie("foreign", "ignore", domain="instagram.com.evil.test"),
        cookie("old", "ignore", expires=time.time() - 10),
    ])
    assert result == {"sessionid": "secret-cookie", "csrftoken": "fake-csrf", "ds_user_id": "42"}
    with pytest.raises(ReelError):
        session_cookies(entries() + [cookie("sessionid", "different", "www.instagram.com")])
    assert not session_cookies([cookie("sessionid", "insecure", secure=False)])


def test_real_chromium_uses_selected_socks5_and_remote_dns():
    """Real Chromium network test against a loopback SOCKS server, no Internet."""
    playwright = pytest.importorskip("playwright.async_api")
    seen = []

    class RejectingSOCKS(socketserver.StreamRequestHandler):
        def handle(self):
            greeting = self.rfile.read(2)
            if not greeting:
                return
            assert greeting[0] == 5
            self.rfile.read(greeting[1])
            self.wfile.write(b"\x05\x00")
            self.wfile.flush()
            version, command, reserved, atyp = self.rfile.read(4)
            assert (version, command, reserved, atyp) == (5, 1, 0, 3)
            host = self.rfile.read(self.rfile.read(1)[0]).decode()
            port = int.from_bytes(self.rfile.read(2), "big")
            seen.append((host, port))
            self.wfile.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            self.wfile.flush()

    async def exercise(port):
        async with playwright.async_playwright() as pw:
            browser = await pw.chromium.launch(**browser_options(
                f"socks5h://127.0.0.1:{port}", headless=True, sandbox=False))
            try:
                context = await browser.new_context(ignore_https_errors=False)
                page = await context.new_page()
                with pytest.raises(playwright.Error) as err:
                    await page.goto("https://www.instagram.com/accounts/login/", timeout=8000)
                assert ("www.instagram.com", 443) in seen, str(err.value)
                assert "ERR_SOCKS_CONNECTION_FAILED" in str(err.value)
                assert await context.cookies() == []
            finally:
                await browser.close()

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), RejectingSOCKS) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(exercise(server.server_address[1]))
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_attached_chrome_profile_path_must_exist_and_match_configured_path(tmp_path, monkeypatch):
    profile = tmp_path / "Default"
    profile.mkdir()
    monkeypatch.setenv(instagram_browser.CHROME_PROFILE_ENV, str(profile))
    assert instagram_browser.chrome_profile_path() == profile.resolve()
    with pytest.raises(ReelError) as err:
        instagram_browser.chrome_profile_path(tmp_path / "missing")
    assert err.value.code == "chrome_profile_unavailable"


def test_chrome_cdp_endpoint_must_be_loopback(monkeypatch):
    monkeypatch.setenv(instagram_browser.CHROME_CDP_URL_ENV, "http://127.0.0.1:9222")
    assert instagram_browser.chrome_cdp_url() == "http://127.0.0.1:9222"
    monkeypatch.setenv(instagram_browser.CHROME_CDP_URL_ENV, "http://192.0.2.10:9222")
    with pytest.raises(ReelError) as err:
        instagram_browser.chrome_cdp_url()
    assert err.value.code == "chrome_cdp_unsafe"


def test_attached_chrome_requires_system_v2ray_route():
    instagram_browser.validate_attached_chrome_route("socks5h://127.0.0.1:10808")
    with pytest.raises(ReelError) as err:
        instagram_browser.validate_attached_chrome_route("socks5h://8.8.8.8:1080")
    assert err.value.code == "chrome_route_unsupported"


def test_browser_options_keep_google_sync_inside_selected_proxy():
    options = browser_options("socks5h://8.8.8.8:1080")
    assert options["proxy"] == {"server": "socks5://8.8.8.8:1080", "bypass": "<-loopback>"}
    assert options["ignore_default_args"] == [
        "--disable-background-networking",
        "--disable-sync",
        "--password-store=basic",
        "--enable-automation",
    ]
    assert "--disable-background-networking" not in options["args"]
    assert "--disable-quic" in options["args"]
    assert any(arg.startswith("--host-resolver-rules=") for arg in options["args"])


def test_launch_browser_attaches_to_existing_chrome_and_verifies_profile(monkeypatch, tmp_path):
    playwright_api = pytest.importorskip("playwright.async_api")
    profile = tmp_path / "Default"
    profile.mkdir()
    context = FakeContext(profile_path=str(profile))
    browser = FakeBrowser(context)
    manager = FakeManager()
    calls = {}

    class FakeChromium:
        async def connect_over_cdp(self, endpoint, timeout):
            calls["endpoint"] = endpoint
            calls["timeout"] = timeout
            return browser

    manager.chromium = FakeChromium()

    class PlaywrightFactory:
        async def start(self):
            return manager

    monkeypatch.setattr(playwright_api, "async_playwright", lambda: PlaywrightFactory())
    monkeypatch.setenv(instagram_browser.CHROME_CDP_URL_ENV, "http://127.0.0.1:9222")
    result_manager, result_browser, result_context = asyncio.run(
        instagram_browser.launch_browser("socks5h://127.0.0.1:10808", profile)
    )
    assert result_manager is manager and result_browser is browser and result_context is context
    assert calls == {"endpoint": "http://127.0.0.1:9222", "timeout": 10000}
    assert context.pages[-1].closed  # Temporary chrome://version verification tab.
    assert not context.closed and not browser.closed and not manager.stopped


def test_launch_browser_rejects_wrong_chrome_profile_without_closing_browser(monkeypatch, tmp_path):
    playwright_api = pytest.importorskip("playwright.async_api")
    expected = tmp_path / "Default"
    actual = tmp_path / "Profile 1"
    expected.mkdir()
    actual.mkdir()
    context = FakeContext(profile_path=str(actual))
    browser = FakeBrowser(context)
    manager = FakeManager()

    class FakeChromium:
        async def connect_over_cdp(self, endpoint, timeout):
            return browser

    manager.chromium = FakeChromium()

    class PlaywrightFactory:
        async def start(self):
            return manager

    monkeypatch.setattr(playwright_api, "async_playwright", lambda: PlaywrightFactory())
    with pytest.raises(ReelError) as err:
        asyncio.run(instagram_browser.launch_browser("socks5h://127.0.0.1:10808", expected))
    assert err.value.code == "chrome_profile_mismatch"
    assert context.pages[-1].closed
    assert not context.closed and not browser.closed and manager.stopped


def test_launch_browser_rejects_public_proxy_before_connecting(tmp_path):
    profile = tmp_path / "Default"
    profile.mkdir()
    with pytest.raises(ReelError) as err:
        asyncio.run(instagram_browser.launch_browser("socks5h://8.8.8.8:1080", profile))
    assert err.value.code == "chrome_route_unsupported"
