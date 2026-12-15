"""Tests for the Hubsup-style attached Chrome transport; no real browser or account."""
import asyncio
import base64
from pathlib import Path

import pytest
import requests

from reel_mcp.errors import ReelError
from reel_mcp import instagram_browser, instagram_transport
from reel_mcp.instagram_browser import (
    BrowserBridgeError,
    BrowserSessionManager,
    InstagramBrowserLogin,
    chrome_profile_path,
    validate_attached_chrome_route,
)
from reel_mcp.instagram_transport import InstagramSession


def test_chrome_profile_path_is_exact_and_must_exist(tmp_path, monkeypatch):
    profile = tmp_path / "Default"
    profile.mkdir()
    monkeypatch.setenv(instagram_browser.CHROME_PROFILE_ENV, str(profile))
    assert chrome_profile_path() == profile.resolve()
    with pytest.raises(ReelError) as err:
        chrome_profile_path(tmp_path / "missing")
    assert err.value.code == "chrome_profile_unavailable"


def test_chrome_profile_symlink_is_rejected(tmp_path):
    actual = tmp_path / "actual"
    actual.mkdir()
    link = tmp_path / "Default"
    link.symlink_to(actual, target_is_directory=True)
    with pytest.raises(ReelError) as err:
        chrome_profile_path(link)
    assert err.value.code == "chrome_profile_unavailable"


def test_attached_chrome_requires_system_v2ray_route():
    validate_attached_chrome_route("socks5h://127.0.0.1:10808")
    with pytest.raises(ReelError) as err:
        validate_attached_chrome_route("socks5h://8.8.8.8:1080")
    assert err.value.code == "chrome_route_unsupported"
    with pytest.raises(ReelError) as err:
        validate_attached_chrome_route("https://127.0.0.1:10808")
    assert err.value.code == "chrome_route_unsupported"


def test_browser_session_uses_chrome_and_never_forwards_python_cookies(monkeypatch):
    captured = {}

    class FakeManager:
        def fetch(self, **kwargs):
            captured.update(kwargs)
            return {
                "status": 200,
                "status_text": "OK",
                "url": kwargs["url"],
                "headers": [["content-type", "application/json; charset=utf-8"]],
                "body_base64": base64.b64encode(b'{"status":"ok"}').decode("ascii"),
            }

    monkeypatch.setattr(instagram_transport, "browser_manager", lambda: FakeManager())
    session = InstagramSession()
    request = requests.Request(
        "GET",
        "https://www.instagram.com/api/v1/accounts/current_user/?edit=true",
        headers={
            "Cookie": "sessionid=must-not-leave-python",
            "User-Agent": "Python requests",
            "X-IG-App-ID": "936619743392459",
            "Referer": "https://www.instagram.com/",
        },
    ).prepare()

    response = session.send(request)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert "Cookie" not in captured["headers"]
    assert "User-Agent" not in captured["headers"]
    assert captured["headers"]["X-IG-App-ID"] == "936619743392459"
    assert captured["referer"] == "https://www.instagram.com/"


@pytest.mark.parametrize("url", [
    "http://www.instagram.com/api/test",
    "https://i.instagram.com/api/test",
    "https://instagram.com/api/test",
    "https://www.instagram.com.evil.test/api/test",
    "https://user@www.instagram.com/api/test",
])
def test_browser_transport_rejects_non_web_origin(url):
    session = InstagramSession()
    request = requests.Request("GET", url).prepare()
    with pytest.raises(ReelError) as err:
        session.send(request)
    assert err.value.code == "access_denied"


def test_browser_bridge_maps_connection_and_profile_errors(monkeypatch, tmp_path):
    manager = BrowserSessionManager()
    monkeypatch.setattr(manager, "call", lambda *args, **kwargs: (_ for _ in ()).throw(
        BrowserBridgeError("browser_profile_mismatch", stage="profile_check")
    ))
    with pytest.raises(ReelError) as err:
        manager.open_instagram(tmp_path)
    assert err.value.code == "chrome_profile_mismatch"


def test_browser_bridge_requires_numeric_viewer_identity(monkeypatch, tmp_path):
    manager = BrowserSessionManager()
    monkeypatch.setattr(manager, "_expected_profile", lambda: tmp_path)
    monkeypatch.setattr(manager, "call", lambda *args, **kwargs: {"viewer_id": None, "login_required": True})
    with pytest.raises(ReelError) as err:
        manager.viewer_id()
    assert err.value.code == "browser_not_logged_in"


def test_connect_chrome_wrapper_runs_account_connection_in_thread():
    class FakeAccounts:
        def connect_chrome(self, profile_dir):
            return {"id": "42", "username": "owner", "status": "connected"}

    flow = InstagramBrowserLogin(FakeAccounts(), Path("/tmp/Default"))
    result = asyncio.run(flow.start())
    assert result == {"id": "42", "username": "owner", "status": "connected"}
