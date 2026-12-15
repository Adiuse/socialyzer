"""Verify the Chrome-backed Instagram web transport and cookie-free SOCKS CDN path."""
from __future__ import annotations

import base64
import io
import json
import socket
import socketserver
from threading import Thread
from urllib.parse import urlsplit

import pytest
import requests

from reel_mcp import proxy_pool, instagram_transport
from reel_mcp.errors import ReelError
from reel_mcp.instagram_accounts import InstagramAccounts, download_cdn
from reel_mcp.instagram_transport import (
    InstagramCDNSession, InstagramSession, selected_proxy_route,
)


def select(data_dir, endpoint):
    state = {"sources": ["8.8.8.8:1080", "1.1.1.1:1081"], "manual_selected": endpoint}
    proxy_pool._save(data_dir, state)


class FakeBrowser:
    def __init__(self):
        self.calls = []

    def fetch(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "status": 200,
            "status_text": "OK",
            "url": kwargs["url"],
            "headers": [["content-type", "application/json; charset=utf-8"]],
            "body_base64": base64.b64encode(b'{"status":"ok","data":{}}').decode("ascii"),
        }


def test_instaloader_web_sessions_use_chrome_and_cdn_uses_selected_proxy(tmp_path, monkeypatch):
    instaloader = pytest.importorskip("instaloader")
    from instaloader import instaloadercontext

    data_dir = tmp_path / "pool"
    select(data_dir, "8.8.8.8:1080")
    service = InstagramAccounts(tmp_path / "accounts", proxy_data_dir=data_dir)
    original_session_class = requests.Session
    browser = FakeBrowser()
    monkeypatch.setattr(instagram_transport, "browser_manager", lambda: browser)
    cdn_calls = []

    def cdn_response(self, request, **kwargs):
        proxy = kwargs["proxies"]["https"]
        assert kwargs["verify"] is True and kwargs["cert"] is None
        cdn_calls.append((request.method, urlsplit(request.url).hostname, proxy))
        result = requests.Response()
        result.status_code = 200
        result.url = request.url
        result.request = request
        result.headers["Content-Type"] = "image/jpeg"
        result._content = b"image"
        result._content_consumed = True
        return result

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", cdn_response)

    with selected_proxy_route(data_dir):
        loader = service._new_loader()
        loader.context.sleep = False
        assert requests.Session is original_session_class
        assert isinstance(loader.context._session, InstagramSession)
        assert loader.context.iphone_support is False

        response = loader.context._session.get("https://www.instagram.com/api/v1/test/")
        assert response.json()["status"] == "ok"

        with loader.context._graphql_session("https://www.instagram.com/") as session:
            assert isinstance(session, InstagramSession)
            session.get("https://www.instagram.com/graphql/query/")

        with instaloadercontext.copy_session(loader.context._session, 2) as session:
            assert isinstance(session, InstagramSession)
            session.get("https://www.instagram.com/api/v1/copied-session/")

        with pytest.raises(ReelError) as err:
            loader.context.get_iphone_json("api/v1/mobile-only/", {})
        assert err.value.code == "access_denied"

        output = io.BytesIO()
        download_cdn("https://scontent.cdninstagram.com/example.jpg", output, 4096)
        assert output.getvalue() == b"image"

    assert len(browser.calls) == 3
    assert all(urlsplit(call["url"]).hostname == "www.instagram.com" for call in browser.calls)
    assert all("Cookie" not in call["headers"] and "User-Agent" not in call["headers"]
               for call in browser.calls)
    assert cdn_calls == [("GET", "scontent.cdninstagram.com", "socks5h://8.8.8.8:1080")]

    select(data_dir, "1.1.1.1:1081")
    with selected_proxy_route(data_dir):
        output = io.BytesIO()
        download_cdn("https://scontent.cdninstagram.com/next.jpg", output, 4096)
    assert cdn_calls[-1][2] == "socks5h://1.1.1.1:1081"


def test_transport_rejects_non_https_and_cross_domain_before_send(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unsafe destination reached HTTP adapter")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", forbidden)
    with InstagramSession() as session:
        for url in ("http://www.instagram.com/", "https://evil.example/",
                    "https://www.instagram.com:444/", "https://i.instagram.com/api/test/"):
            with pytest.raises(ReelError) as err:
                session.get(url)
            assert err.value.code == "access_denied"


def test_transport_429_is_not_retried_or_replaced(monkeypatch):
    seen = []

    class LimitedBrowser:
        def fetch(self, **kwargs):
            seen.append(kwargs["url"])
            return {
                "status": 429, "status_text": "Too Many Requests",
                "url": kwargs["url"], "headers": [], "body_base64": "",
            }

    monkeypatch.setattr(instagram_transport, "browser_manager", lambda: LimitedBrowser())
    with InstagramSession() as session:
        with pytest.raises(ReelError) as err:
            session.get("https://www.instagram.com/api/v1/test/")
        assert err.value.code == "rate_limited"
    assert seen == ["https://www.instagram.com/api/v1/test/"]


def test_socks5_wire_uses_remote_dns_and_no_direct_fallback(tmp_path, monkeypatch):
    pytest.importorskip("socks")
    select(tmp_path, "8.8.8.8:1080")
    seen = []

    class RejectingSOCKS(socketserver.StreamRequestHandler):
        def handle(self):
            greeting = self.rfile.read(2)
            assert greeting[0] == 5
            self.rfile.read(greeting[1])
            self.wfile.write(b"\x05\x00")
            self.wfile.flush()
            version, command, reserved, atyp = self.rfile.read(4)
            assert (version, command, reserved, atyp) == (5, 1, 0, 3)
            length = self.rfile.read(1)[0]
            host = self.rfile.read(length).decode()
            port = int.from_bytes(self.rfile.read(2), "big")
            seen.append((host, port))
            self.wfile.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            self.wfile.flush()

    with socketserver.TCPServer(("127.0.0.1", 0), RejectingSOCKS) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setattr(
            proxy_pool, "proxy_url",
            lambda endpoint: f"socks5h://127.0.0.1:{server.server_address[1]}",
        )
        original = socket.getaddrinfo

        def local_only(host, *args, **kwargs):
            assert host in ("127.0.0.1", b"127.0.0.1"), "Attempted target DNS resolution or direct fallback"
            return original(host, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", local_only)
        try:
            with selected_proxy_route(tmp_path), InstagramCDNSession() as session:
                with pytest.raises(ReelError) as err:
                    session.get("https://scontent.cdninstagram.com/example.jpg", timeout=3)
                assert err.value.code == "proxy_connection_failed"
            assert seen == [("scontent.cdninstagram.com", 443)]
        finally:
            server.shutdown()
            thread.join(timeout=3)
