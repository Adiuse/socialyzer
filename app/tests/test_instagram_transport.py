"""Verify the actual Instaloader session factory and SOCKS5 transport offline."""
from __future__ import annotations

import io
import json
import socket
import socketserver
from threading import Thread
from urllib.parse import urlsplit

import pytest
import requests

from reel_mcp import proxy_pool
from reel_mcp.errors import ReelError
from reel_mcp.instagram_accounts import InstagramAccounts, download_cdn
from reel_mcp.instagram_transport import (
    InstagramSession, current_proxy_url, selected_proxy_route,
)


def select(data_dir, endpoint):
    state = {"sources": ["8.8.8.8:1080", "1.1.1.1:1081"], "manual_selected": endpoint}
    proxy_pool._save(data_dir, state)


def test_instaloader_real_login_and_session_copies_use_selected_proxy(tmp_path, monkeypatch):
    instaloader = pytest.importorskip("instaloader")
    from instaloader import instaloadercontext
    data_dir = tmp_path / "pool"
    select(data_dir, "8.8.8.8:1080")
    service = InstagramAccounts(tmp_path / "accounts", proxy_data_dir=data_dir)
    original_session_class = requests.Session
    calls = []

    def response(self, request, **kwargs):
        proxy = current_proxy_url()
        assert kwargs["proxies"] == {"http": proxy, "https": proxy, "all": proxy}
        assert kwargs["verify"] is True and kwargs["cert"] is None
        calls.append((request.method, urlsplit(request.url).hostname, urlsplit(request.url).path, proxy))
        result = requests.Response()
        result.status_code = 200
        result.url = request.url
        result.request = request
        result.raw = io.BytesIO()
        result.cookies.set("csrftoken", "fake-csrf")
        result.headers["Content-Type"] = "application/json"
        path = urlsplit(request.url).path
        if path == "/api/v1/web/accounts/login/ajax/":
            data = {"two_factor_required": True, "two_factor_info": {"two_factor_identifier": "test"}}
        elif path == "/accounts/login/ajax/two_factor/":
            data = {"status": "ok"}
        else:
            data = {"status": "ok", "data": {}}
        result._content = json.dumps(data).encode()
        result._content_consumed = True
        return result

    # No real Instagram credentials or network traffic. Intercept the real
    # requests adapter, after Instaloader's Session.request/send logic.
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", response)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("NO_PROXY", "*")
    with selected_proxy_route(data_dir):
        loader = service._new_loader()
        loader.context.sleep = False
        assert requests.Session is original_session_class
        assert isinstance(loader.context._session, InstagramSession)
        with pytest.raises(instaloader.exceptions.TwoFactorAuthRequiredException):
            loader.login("example", "dummy-password")
        assert [x[2] for x in calls] == ["/", "/api/v1/web/accounts/login/ajax/"]
        assert all(x[3] == "socks5h://8.8.8.8:1080" for x in calls)
    select(data_dir, "1.1.1.1:1081")
    calls.clear()
    with selected_proxy_route(data_dir):
        loader.two_factor_login("123456")
        loader.load_session("example", {"csrftoken": "fake-csrf", "sessionid": "test", "ds_user_id": "42"})
        assert isinstance(loader.context._session, InstagramSession)
        # Existing sessions, restored sessions, GraphQL copies and mobile API
        # copies all use the current route rather than the old login route.
        loader.context.get_json("api/test/", {})
        with loader.context._graphql_session("https://www.instagram.com/") as session:
            assert isinstance(session, InstagramSession)
            session.get("https://www.instagram.com/graphql/query/", proxies={}, verify=False)
        loader.context.get_iphone_json("api/v1/test/", {})
        with instaloadercontext.copy_session(loader.context._session, 2) as session:
            session.get("https://i.instagram.com/api/test/")
        with loader.context.get_anonymous_session() as session:
            session.get("https://www.instagram.com/")
        output = io.BytesIO()
        download_cdn("https://scontent.cdninstagram.com/example.jpg", output, 4096)
        assert output.getvalue()
    assert {x[1] for x in calls} >= {"www.instagram.com", "i.instagram.com", "scontent.cdninstagram.com"}
    assert calls[0][2] == "/accounts/login/ajax/two_factor/"
    assert all(x[3] == "socks5h://1.1.1.1:1081" for x in calls)
    before = len(calls)
    with pytest.raises(ReelError) as err:
        loader.context._session.get("https://www.instagram.com/")
    assert err.value.code == "proxy_required"
    assert len(calls) == before


def test_transport_rejects_non_https_and_cross_domain_before_send(tmp_path, monkeypatch):
    select(tmp_path, "8.8.8.8:1080")
    def forbidden(*args, **kwargs):
        pytest.fail("Unsafe destination reached HTTP adapter")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", forbidden)
    with selected_proxy_route(tmp_path), InstagramSession() as session:
        for url in ("http://www.instagram.com/", "https://evil.example/", "https://www.instagram.com:444/"):
            with pytest.raises(ReelError) as err:
                session.get(url)
            assert err.value.code == "access_denied"


def test_transport_429_is_not_retried_or_replaced(tmp_path, monkeypatch):
    select(tmp_path, "8.8.8.8:1080")
    seen = []
    def denied(self, request, **kwargs):
        seen.append(kwargs["proxies"]["https"])
        result = requests.Response()
        result.status_code = 429
        result.request = request
        result.url = request.url
        result._content = b"{}"
        result._content_consumed = True
        return result
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", denied)
    with selected_proxy_route(tmp_path), InstagramSession() as session:
        with pytest.raises(ReelError) as err:
            session.get("https://www.instagram.com/")
        assert err.value.code == "rate_limited"
    assert seen == ["socks5h://8.8.8.8:1080"]
    assert proxy_pool.selected_proxy(tmp_path) == "8.8.8.8:1080"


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
            # Refuse the connection before TLS. The client must fail, not
            # attempt a direct connection or pick another public proxy.
            self.wfile.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            self.wfile.flush()
    with socketserver.TCPServer(("127.0.0.1", 0), RejectingSOCKS) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setattr(proxy_pool, "proxy_url", lambda endpoint: f"socks5h://127.0.0.1:{server.server_address[1]}")
        original = socket.getaddrinfo
        def local_only(host, *args, **kwargs):
            assert host in ("127.0.0.1", b"127.0.0.1"), "Attempted target DNS resolution or direct fallback"
            return original(host, *args, **kwargs)
        monkeypatch.setattr(socket, "getaddrinfo", local_only)
        try:
            with selected_proxy_route(tmp_path), InstagramSession() as session:
                with pytest.raises(ReelError) as err:
                    session.get("https://www.instagram.com/", timeout=3)
                assert err.value.code == "proxy_connection_failed"
            assert seen == [("www.instagram.com", 443)]
        finally:
            server.shutdown()
            thread.join(timeout=3)
