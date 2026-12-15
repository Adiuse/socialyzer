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
from reel_mcp.instagram_browser import InstagramBrowserLogin, browser_options, session_cookies, LOGIN_URL


def cookie(name, value, domain=".instagram.com", **extra):
    return {"name": name, "value": value, "domain": domain, "path": "/",
            "expires": -1, "secure": True, **extra}


def entries():
    return [cookie("sessionid", "secret-cookie"), cookie("csrftoken", "fake-csrf"),
            cookie("ds_user_id", "42")]


class FakePage:
    closed = False
    async def goto(self, url, **kwargs):
        assert url == LOGIN_URL
    def is_closed(self):
        return self.closed


class FakeContext:
    def __init__(self):
        self.pages = []
        self.closed = False
        self.entries = entries()
        self.listeners = {}
    def on(self, event, callback):
        self.listeners[event] = callback
    async def new_page(self):
        page = FakePage()
        self.pages.append(page)
        return page
    async def cookies(self, urls):
        assert urls == ["https://www.instagram.com/"]
        return self.entries
    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.closed = False
        self.context = FakeContext()
    def is_connected(self):
        return not self.closed
    async def new_context(self, **kwargs):
        assert kwargs == {"ignore_https_errors": False, "accept_downloads": False}
        return self.context
    async def close(self):
        self.closed = True


class FakeManager:
    stopped = False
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


def test_browser_login_finish_and_reuse_pending_window():
    async def exercise():
        accounts, opened = Accounts(), []
        flow = InstagramBrowserLogin(accounts, launcher=fake_launcher(opened))
        result = await flow.start()
        assert result["status"] == "browser_open"
        assert await flow.start() == result and len(opened) == 1
        assert await flow.status() == result
        assert accounts.imports == []
        route, manager, browser = opened[0]
        browser.context.entries += [cookie("secret", "not-for-instagram", domain=".example.com")]
        account = await flow.finish(result["token"])
        assert account == {"id": "42", "username": "owner"}
        assert accounts.imports == [({"sessionid": "secret-cookie", "csrftoken": "fake-csrf",
                                      "ds_user_id": "42"}, route)]
        assert browser.context.closed and browser.closed and manager.stopped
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
        opened[0][2].context.entries = []
        with pytest.raises(ReelError) as err:
            await flow.finish(start["token"])
        assert err.value.code == "browser_not_logged_in"
        assert not opened[0][2].closed
        with pytest.raises(ReelError):
            await flow.finish("wrong-token")
        assert not opened[0][2].closed
        accounts.route = "socks5h://1.1.1.1:1081"
        with pytest.raises(ReelError) as err:
            await flow.finish(start["token"])
        assert err.value.code == "proxy_changed" and opened[0][2].closed
        start = await flow.start()
        await flow.cancel(start["token"])
        assert opened[1][2].closed and not accounts.imports
    asyncio.run(exercise())


def test_browser_expiration_close_and_rate_limit():
    async def exercise():
        accounts, opened = Accounts(), []
        flow = InstagramBrowserLogin(accounts, launcher=fake_launcher(opened), timeout=.02)
        await flow.start()
        await asyncio.sleep(.06)
        assert opened[0][2].closed
        await flow.start()
        context = opened[1][2].context
        context.listeners["response"](SimpleNamespace(status=429, url="https://www.instagram.com/api/test"))
        for _ in range(50):
            if opened[1][2].closed:
                break
            await asyncio.sleep(.01)
        assert accounts.paused and opened[1][2].closed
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
            # Sandbox is disabled ONLY in the CI smoke test; the real
            # interactive login always enables the Chromium sandbox.
            browser = await pw.chromium.launch(**browser_options(
                f"socks5h://127.0.0.1:{port}", headless=True, sandbox=False))
            try:
                context = await browser.new_context(ignore_https_errors=False)
                page = await context.new_page()
                with pytest.raises(playwright.Error) as err:
                    await page.goto("https://www.instagram.com/accounts/login/", timeout=8000)
                assert ("www.instagram.com", 443) in seen, str(err.value)
                assert "ERR_SOCKS_CONNECTION_FAILED" in str(err.value)
                # A private temporary context starts without user cookies.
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


def test_chrome_launch_options_prefers_installed_google_chrome(monkeypatch):
    monkeypatch.delenv("REEL_INSTAGRAM_CHROME_EXECUTABLE", raising=False)
    monkeypatch.setattr(
        instagram_browser.shutil, "which",
        lambda name: "/usr/bin/google-chrome-stable" if name == "google-chrome-stable" else None,
    )
    assert instagram_browser.chrome_launch_options() == {"channel": "chrome"}


def test_chrome_launch_options_accepts_explicit_executable(monkeypatch, tmp_path):
    executable = tmp_path / "google-chrome"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("REEL_INSTAGRAM_CHROME_EXECUTABLE", str(executable))
    assert instagram_browser.chrome_launch_options() == {"executable_path": str(executable.resolve())}


def test_chrome_launch_options_fails_closed_when_chrome_is_missing(monkeypatch):
    monkeypatch.delenv("REEL_INSTAGRAM_CHROME_EXECUTABLE", raising=False)
    monkeypatch.setattr(instagram_browser.shutil, "which", lambda _name: None)
    # CI images may have Chrome installed outside PATH; simulate a machine
    # without any of the standard executable locations as well.
    monkeypatch.setattr(instagram_browser.Path, "is_file", lambda _self: False)
    with pytest.raises(ReelError) as err:
        instagram_browser.chrome_launch_options()
    assert err.value.code == "chrome_missing"


def test_prepare_chrome_profile_is_private_and_never_uses_default_profile(tmp_path, monkeypatch):
    profile = instagram_browser.prepare_chrome_profile(tmp_path / "socialyzer-profile")
    assert profile.is_dir()
    assert profile.stat().st_mode & 0o777 == 0o700

    home = tmp_path / "home"
    (home / ".config" / "google-chrome").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    with pytest.raises(ReelError) as err:
        instagram_browser.prepare_chrome_profile(home / ".config" / "google-chrome" / "Default")
    assert err.value.code == "unsafe_chrome_profile"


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


def test_launch_browser_uses_persistent_branded_chrome_profile(monkeypatch, tmp_path):
    playwright_api = pytest.importorskip("playwright.async_api")
    calls = {}
    context = FakeContext()
    browser = FakeBrowser()
    context.browser = browser

    class FakeChromium:
        async def launch_persistent_context(self, user_data_dir, **kwargs):
            calls["user_data_dir"] = user_data_dir
            calls["kwargs"] = kwargs
            return context

    class LaunchManager(FakeManager):
        chromium = FakeChromium()

    manager = LaunchManager()

    class PlaywrightFactory:
        async def start(self):
            return manager

    monkeypatch.setattr(playwright_api, "async_playwright", lambda: PlaywrightFactory())
    monkeypatch.setattr(instagram_browser, "chrome_launch_options", lambda: {"channel": "chrome"})

    profile = tmp_path / "socialyzer-chrome-profile"
    result_manager, result_browser, result_context = asyncio.run(
        instagram_browser.launch_browser("socks5h://8.8.8.8:1080", profile)
    )

    assert result_manager is manager
    assert result_browser is browser
    assert result_context is context
    assert calls["user_data_dir"] == str(profile.resolve())
    assert calls["kwargs"]["channel"] == "chrome"
    assert calls["kwargs"]["viewport"] is None
    assert calls["kwargs"]["accept_downloads"] is False
    assert calls["kwargs"]["ignore_https_errors"] is False
    assert calls["kwargs"]["ignore_default_args"] == [
        "--disable-background-networking",
        "--disable-sync",
        "--password-store=basic",
        "--enable-automation",
    ]
    assert calls["kwargs"]["proxy"]["server"] == "socks5://8.8.8.8:1080"
    assert profile.stat().st_mode & 0o777 == 0o700
