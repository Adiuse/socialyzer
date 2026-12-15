from datetime import datetime, timezone
from types import SimpleNamespace
import json
import pytest

from reel_mcp.instagram_accounts import InstagramAccounts, metrics, cdn_url, parse_instagram_cookies
from reel_mcp.errors import ReelError
from reel_mcp.config import Settings
from reel_mcp import proxy_pool
from reel_mcp.instagram_transport import current_proxy_url

    
@pytest.fixture(autouse=True)
def selected_account_proxy(monkeypatch):
    selection = {"value": "8.8.8.8:1080", "reads": []}
    def selected(data_dir):
        selection["reads"].append(data_dir)
        return selection["value"]
    def forbidden(*args, **kwargs):
        pytest.fail("Account operations must never select or rotate a proxy automatically")
    monkeypatch.setattr(proxy_pool, "selected_proxy", selected)
    monkeypatch.setattr(proxy_pool, "select_next", forbidden)
    return selection


COOKIE_DATA = {"sessionid": "secret-cookie", "csrftoken": "fake-csrf", "ds_user_id": "42"}


def connect(service):
    return service.import_browser_session(COOKIE_DATA, service.browser_login_route())


def test_parse_manual_cookie_header():
    raw = "Cookie: sessionid=secret-cookie; csrftoken=fake-csrf; ds_user_id=42; mid=example"
    assert parse_instagram_cookies(raw) == {
        "sessionid": "secret-cookie", "csrftoken": "fake-csrf",
        "ds_user_id": "42", "mid": "example",
    }


def test_parse_chrome_json_cookie_export_filters_other_domains():
    raw = json.dumps([
        {"name": "sessionid", "value": "secret-cookie", "domain": ".instagram.com", "path": "/"},
        {"name": "csrftoken", "value": "fake-csrf", "domain": ".instagram.com", "path": "/"},
        {"name": "ds_user_id", "value": "42", "domain": "www.instagram.com", "path": "/"},
        {"name": "c_user", "value": "facebook-cookie", "domain": ".facebook.com", "path": "/"},
    ])
    cookies = parse_instagram_cookies(raw)
    assert cookies == {
        "sessionid": "secret-cookie", "csrftoken": "fake-csrf", "ds_user_id": "42",
    }
    assert "c_user" not in cookies


def test_parse_netscape_cookie_export():
    raw = "\n".join([
        "# Netscape HTTP Cookie File",
        "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tsecret-cookie",
        ".instagram.com\tTRUE\t/\tTRUE\t0\tcsrftoken\tfake-csrf",
        ".instagram.com\tTRUE\t/\tTRUE\t0\tds_user_id\t42",
        ".facebook.com\tTRUE\t/\tTRUE\t0\tc_user\tfacebook-cookie",
    ])
    assert parse_instagram_cookies(raw) == {
        "sessionid": "secret-cookie", "csrftoken": "fake-csrf", "ds_user_id": "42",
    }


def test_parse_cookie_header_requires_instagram_session_cookies():
    with pytest.raises(ReelError) as err:
        parse_instagram_cookies("mid=example; ig_did=example")
    assert err.value.code == "browser_not_logged_in"
    with pytest.raises(ReelError) as err:
        parse_instagram_cookies("not a cookie")
    assert err.value.code == "browser_not_logged_in"
    with pytest.raises(ReelError) as err:
        parse_instagram_cookies("x" * 32769)
    assert err.value.code == "invalid_cookie_format"


def test_manual_cookie_import_verifies_and_persists_session(tmp_path, provider):
    service = InstagramAccounts(tmp_path, provider)
    result = service.import_cookie_text(
        "sessionid=secret-cookie; csrftoken=fake-csrf"
    )
    assert result["id"] == "42"
    assert result["status"] == "connected"
    assert service.accounts()[0]["id"] == "42"
    saved = json.loads((tmp_path / "42" / "account.json").read_text())
    assert saved["session"]["sessionid"] == "secret-cookie"
    assert "secret-cookie" not in json.dumps(service.accounts())


def item(code, owner=42, video=True):
    return SimpleNamespace(shortcode=code, owner_id=owner, owner_username="owner",
                           is_video=video, typename="GraphVideo" if video else "GraphImage",
                           date_utc=datetime(2026, 1, 1, tzinfo=timezone.utc),
                           caption="Example #tag", caption_hashtags=["tag"], likes=20,
                           comments=5, video_view_count=None, url="https://scontent.cdninstagram.com/a.jpg",
                           video_url="https://scontent.cdninstagram.com/a.mp4", video_duration=10)


class Profile:
    userid = 42
    username = "owner"
    full_name = "Owner"
    biography = "Bio"
    followers = 100
    followees = 20
    mediacount = 15
    is_private = True
    is_verified = False
    profile_pic_url_no_iphone = "https://scontent.cdninstagram.com/avatar.jpg"

    @staticmethod
    def from_username(context, username):
        return Profile()

    def get_posts(self):
        return iter([item("post%02d" % i) for i in range(15)])

    def get_reels(self):
        return iter([item("reel01")])

    def get_saved_posts(self):
        return iter([item("saved1", owner=99), item("image1", owner=99, video=False)])


class FakeCookieJar(dict):
    def set(self, name, value, **kwargs):
        self[name] = value


class Loader:
    def __init__(self, **kwargs):
        assert kwargs["max_connection_attempts"] == 1
        self.options = dict(kwargs)
        self.context = self
        self._session = self
        self.username = None
        self.cookies = FakeCookieJar()

    def update_cookies(self, cookies):
        self.cookies = FakeCookieJar(cookies)

    def test_login(self):
        self.username_at_test_login = self.username
        valid_cookie_import = self.cookies.get("sessionid") == "secret-cookie"
        valid_chrome_identity = getattr(self, "_reel_auth_mode", None) == "chrome" and self.cookies.get("ds_user_id") == "42"
        return "owner" if valid_cookie_import or valid_chrome_identity else None

    def save_session(self):
        return dict(self.cookies)

    def load_session(self, username, session):
        self.cookies = FakeCookieJar(session)
        self.username = username


@pytest.fixture
def provider():
    return SimpleNamespace(Instaloader=Loader, Profile=Profile,
                           exceptions=SimpleNamespace(InvalidArgumentException=ValueError),
                           Post=SimpleNamespace(from_shortcode=lambda ctx, code: item(code, owner=99)))


def test_new_loader_uses_web_api_without_mobile_iphone_support(tmp_path, provider):
    loader = InstagramAccounts(tmp_path, provider)._new_loader()
    assert loader.options["iphone_support"] is False


class FakeBrowser:
    def __init__(self, viewer_id="42"):
        self.viewer_id_value = viewer_id
        self.opened_profile = None

    def open_instagram(self, profile_dir=None):
        self.opened_profile = profile_dir
        return {"connected": True, "page_url": "https://www.instagram.com/"}

    def viewer_id(self):
        return self.viewer_id_value


def test_connect_chrome_uses_page_identity_without_exporting_cookies(tmp_path, provider, monkeypatch):
    from reel_mcp import instagram_accounts
    browser = FakeBrowser()
    monkeypatch.setattr(instagram_accounts, "validate_attached_chrome_route", lambda route: None)
    service = InstagramAccounts(tmp_path, provider, browser=browser)
    result = service.connect_chrome(tmp_path / "Default")
    assert result["id"] == "42"
    assert result["status"] == "connected"
    assert browser.opened_profile == tmp_path / "Default"
    state = json.loads((tmp_path / "42" / "account.json").read_text())
    assert state["auth_mode"] == "chrome"
    assert state["session"] == {"ds_user_id": "42"}
    assert "sessionid" not in json.dumps(state)
    assert service.check("42")["status"] == "connected"


def test_cookie_import_verifies_before_marking_context_logged_in(tmp_path, provider):
    service = InstagramAccounts(tmp_path, provider)
    result = connect(service)
    loader = service.loaders[result["id"]]
    assert loader.username_at_test_login is None
    assert loader.username == "owner"


def test_connect_persist_restore_disconnect(tmp_path, provider):
    a = InstagramAccounts(tmp_path, provider)
    result = connect(a)
    assert result["id"] == "42" and "session" not in result
    path = tmp_path / "42" / "account.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert "correct" not in path.read_text()
    assert "secret-cookie" not in json.dumps(a.accounts())
    restored = InstagramAccounts(tmp_path, provider)
    assert restored.check("42")["status"] == "connected"
    restored.disconnect("42")
    assert restored.accounts() == []


def test_browser_session_requires_verified_identity(tmp_path, provider):
    a = InstagramAccounts(tmp_path, provider)
    route = a.browser_login_route()
    with pytest.raises(ReelError) as err:
        a.import_browser_session({}, route)
    assert err.value.code == "browser_not_logged_in"
    with pytest.raises(ReelError) as err:
        a.import_browser_session({**COOKIE_DATA, "sessionid": "invalid"}, route)
    assert err.value.code == "session_unverified"
    with pytest.raises(ReelError) as err:
        a.import_browser_session({**COOKIE_DATA, "ds_user_id": "99"}, route)
    assert err.value.code == "session_unverified"
    assert a.accounts() == []
    assert a.import_browser_session(COOKIE_DATA, route)["id"] == "42"


def test_catalogs_metrics_and_unknowns(tmp_path, provider):
    a = InstagramAccounts(tmp_path, provider)
    connect(a)
    first = a.fetch_page("42", "posts", True)
    assert first["loaded"] == 12 and not first["complete"]
    second = a.fetch_page("42", "posts")
    assert second["loaded"] == 15 and second["complete"]
    assert a.fetch_page("42", "reels", True)["items"][0]["kind"] == "reel"
    saved = a.fetch_page("42", "saved", True)
    assert saved["loaded"] == 2 and saved["items"][0]["owner_id"] == "99"
    assert "_thumbnail" not in saved["items"][0]
    overview = a.overview("42")
    assert overview["metrics"]["posts"]["engagement_rate"]["value"] == 25
    assert overview["metrics"]["posts"]["view_count"]["value"] is None
    assert len(overview["history"]) == 1
    with pytest.raises(ReelError, match="standalone"):
        a.validate_video("42", "saved", "image1")
    with pytest.raises(ReelError):
        a.validate_video("42", "saved", "absent1")
    with pytest.raises(ReelError):
        a.catalog("../", "saved")


def test_authenticated_handoff_metadata(tmp_path, provider, monkeypatch):
    from reel_mcp import instagram_accounts
    a = InstagramAccounts(tmp_path / "accounts", provider)
    connect(a)
    a.fetch_page("42", "saved", True)
    monkeypatch.setattr(instagram_accounts, "download_cdn", lambda url, out, cap: out.write(b"video"))
    dest = tmp_path / "video.mp4"
    media = a.fetch_video("42", "saved", "saved1", dest, Settings())
    assert media.video_path.read_bytes() == b"video"
    assert media.source == "instagram_account"
    assert media.metadata["account_id"] == "42"
    assert media.metadata["owner_id"] == "99"
    assert "_thumbnail" not in media.metadata


@pytest.mark.parametrize("url", ["http://cdninstagram.com/x", "https://cdninstagram.com.evil.test/x",
                                 "https://evil.test/x", "https://user@cdninstagram.com/x"])
def test_cdn_rejects_untrusted_urls(url):
    with pytest.raises(ReelError):
        cdn_url(url)


def test_rate_limit_blocks_later_requests_and_survives_restart(tmp_path, provider, monkeypatch):
    a = InstagramAccounts(tmp_path, provider)
    connect(a)
    def limited(self):
        raise RuntimeError("HTTP 429 Too Many Requests")
    monkeypatch.setattr(Profile, "get_reels", limited)
    with pytest.raises(ReelError) as err:
        a.fetch_page("42", "reels", True)
    assert err.value.code == "rate_limited"
    calls = []
    monkeypatch.setattr(Loader, "update_cookies", lambda *args: calls.append(args))
    b = InstagramAccounts(tmp_path, provider)
    with pytest.raises(ReelError) as err:
        connect(b)
    assert err.value.code == "rate_limited" and not calls
    assert b.accounts()[0]["id"] == "42"


def test_interrupted_scan_does_not_replace_catalog(tmp_path, provider):
    a = InstagramAccounts(tmp_path, provider)
    connect(a)
    a.fetch_page("42", "posts", True)
    b = InstagramAccounts(tmp_path, provider)
    assert not b.catalog("42", "posts")["can_continue"]
    with pytest.raises(ReelError) as err:
        b.fetch_page("42", "posts")
    assert err.value.code == "refresh_required"
    assert b.catalog("42", "posts")["loaded"] == 12
    assert b.fetch_page("42", "posts", True)["loaded"] == 12
    assert b.fetch_page("42", "posts")["complete"]


def test_resume_frozen_catalog(tmp_path, provider, monkeypatch):
    from collections import namedtuple
    import time
    Frozen = namedtuple("Frozen", "offset best_before")
    class Iterator:
        def __init__(self):
            self.offset = 0
        def __iter__(self):
            return self
        def __next__(self):
            if self.offset >= 15:
                raise StopIteration
            result = item("post%02d" % self.offset)
            self.offset += 1
            return result
        def freeze(self):
            return Frozen(self.offset, time.time() + 3600)
        def thaw(self, cursor):
            self.offset = cursor.offset
    provider.FrozenNodeIterator = Frozen
    monkeypatch.setattr(Profile, "get_posts", lambda self: Iterator())
    a = InstagramAccounts(tmp_path, provider)
    connect(a)
    assert a.fetch_page("42", "posts", True)["loaded"] == 12
    b = InstagramAccounts(tmp_path, provider)
    assert b.catalog("42", "posts")["can_continue"]
    result = b.fetch_page("42", "posts")
    assert result["complete"] and result["loaded"] == 15
    assert "cursor" not in result


def test_expired_session_is_not_used_for_another_fetch(tmp_path, provider, monkeypatch):
    a = InstagramAccounts(tmp_path, provider)
    connect(a)
    a.fetch_page("42", "saved", True)
    class LoginRequiredException(Exception):
        pass
    def expired(*args):
        raise LoginRequiredException()
    monkeypatch.setattr(provider.Post, "from_shortcode", expired)
    with pytest.raises(ReelError) as err:
        a.fetch_video("42", "saved", "saved1", tmp_path / "out.mp4", Settings())
    assert err.value.code == "session_unverified"
    assert a.accounts()[0]["status"] == "unverified"
    assert not (tmp_path / "out.mp4").exists()
    assert a.check("42")["status"] == "connected"


def test_webui_account_to_report_pipeline(tmp_path, provider, monkeypatch, clips, selected_account_proxy):
    """Exercise HTTP routes, real video analysis and report linkage without live credentials."""
    import importlib.util
    import shutil
    import time
    from pathlib import Path
    from starlette.testclient import TestClient
    from reel_mcp import instagram_accounts

    monkeypatch.setenv("MCP_ROOT", str(tmp_path))
    monkeypatch.setenv("REEL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("REEL_MAX_DURATION_S", "300")
    monkeypatch.setenv("REEL_MAX_VIDEO_MB", "150")
    path = Path(__file__).resolve().parents[2] / "webui" / "app.py"
    spec = importlib.util.spec_from_file_location("socialyzer_webui_test", path)
    webui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(webui)
    webui.INSTAGRAM.provider = provider
    from reel_mcp import instagram_accounts
    webui.INSTAGRAM.browser = FakeBrowser()
    monkeypatch.setattr(instagram_accounts, "validate_attached_chrome_route", lambda route: None)
    base = "http://127.0.0.1:8767"
    headers = {"Origin": base, "X-Reel-UI": "1"}
    client = TestClient(webui.app, base_url=base)
    client.__enter__()
    try:
        # Same-origin protection also covers new GET endpoints.
        assert client.get("/instagram").status_code == 200
        assert client.get("/api/instagram/accounts", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.post("/api/instagram/browser-start", json={}).status_code == 403
        assert client.post("/api/instagram/connect", headers=headers,
                           json={"username": "owner", "password": "correct"}).status_code == 404
        assert client.post("/api/instagram/two-factor", headers=headers, json={}).status_code == 404
        assert client.post("/api/instagram/browser-start", headers=headers, json={"password": "wrong"}).status_code == 404
        start = client.post("/api/instagram/browser-start", headers=headers, json={})
        assert start.status_code == 200, start.text
        assert start.json()["id"] == "42"
        assert start.json()["status"] == "connected"
        assert client.post("/api/instagram/browser-finish", headers=headers, json={"token": "unused"}).status_code == 404
        assert selected_account_proxy["reads"][-1] == webui.SETTINGS.data_dir
        assert "secret-cookie" not in start.text
        response = client.post("/api/instagram/42/catalog?collection=saved", headers=headers,
                               json={"refresh": True})
        assert response.status_code == 200, response.text
        items = client.get("/api/instagram/42/catalog?collection=saved").json()["items"]
        assert len(items) == 2 and items[0]["report_id"] is None
        def copy_video(url, out, cap):
            with clips["cuts"].open("rb") as source:
                shutil.copyfileobj(source, out)
        monkeypatch.setattr(instagram_accounts, "download_cdn", copy_video)
        ref = {"account_id": "42", "collection": "saved", "shortcode": "saved1"}
        # Mixing source types must fail before any job is started.
        bad = client.post("/api/jobs", headers=headers,
                          json={"instagram": ref, "url": "https://www.instagram.com/reel/saved1/"})
        assert bad.status_code == 400
        bad = client.post("/api/jobs", headers=headers,
                          json={"instagram": {**ref, "shortcode": "image1"}})
        assert bad.status_code == 400
        result = client.post("/api/jobs", headers=headers,
                             json={"instagram": ref, "max_frames": 4,
                                   "frame_width": 256, "transcribe": False,
                                   "include_frames": True, "keep_video": False})
        assert result.status_code == 202, result.text
        jid = result.json()["id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            job = client.get("/api/jobs/" + jid).json()
            if job["status"] != "running":
                break
            time.sleep(.1)
        assert job["status"] == "done", job
        assert job["instagram"] == ref
        assert not (tmp_path / "reports" / jid / ".source.mp4").exists()
        report = client.get("/api/files/" + jid + "/report.json").json()
        assert report["source"] == "instagram_account"
        assert report["metadata"]["shortcode"] == "saved1"
        assert report["metadata"]["account_id"] == "42"
        assert "secret-cookie" not in json.dumps(report)
        assert client.get("/api/files/" + jid + "/analysis.zip").status_code == 200
        saved = client.get("/api/instagram/42/catalog?collection=saved").json()["items"]
        assert next(x for x in saved if x["shortcode"] == "saved1")["report_id"] == jid
        assert client.post("/api/instagram/42/disconnect", headers=headers, json={}).status_code == 200
        assert client.get("/api/instagram/accounts").json() == []
        assert client.get("/api/jobs/" + jid).status_code == 200
    finally:
        webui.EXEC.shutdown(wait=True)
        client.__exit__(None, None, None)


def test_webui_connect_chrome_endpoint_replaces_cookie_import(tmp_path, provider, monkeypatch):
    import importlib.util
    from pathlib import Path
    from starlette.testclient import TestClient
    from reel_mcp import instagram_accounts

    monkeypatch.setenv("MCP_ROOT", str(tmp_path))
    monkeypatch.setenv("REEL_DATA_DIR", str(tmp_path / "data"))
    path = Path(__file__).resolve().parents[2] / "webui" / "app.py"
    spec = importlib.util.spec_from_file_location("socialyzer_chrome_connect_test", path)
    webui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(webui)
    webui.INSTAGRAM.provider = provider
    webui.INSTAGRAM.browser = FakeBrowser()
    monkeypatch.setattr(instagram_accounts, "validate_attached_chrome_route", lambda route: None)

    base = "http://127.0.0.1:8767"
    headers = {"Origin": base, "X-Reel-UI": "1"}
    client = TestClient(webui.app, base_url=base)
    client.__enter__()
    try:
        assert client.post("/api/instagram/cookie-import", headers=headers,
                           json={"cookies": "sessionid=secret; csrftoken=secret"}).status_code == 404
        response = client.post("/api/instagram/browser-start", headers=headers, json={})
        assert response.status_code == 200, response.text
        assert response.json()["id"] == "42"
        assert response.json()["status"] == "connected"
        saved = json.loads((tmp_path / "data" / "instagram_accounts" / "42" / "account.json").read_text())
        assert saved["auth_mode"] == "chrome"
        assert saved["session"] == {"ds_user_id": "42"}
        assert "secret-cookie" not in response.text
    finally:
        client.__exit__(None, None, None)


def test_instaloader_api_contract():
    """Check the installed library's public API rather than just the fake provider."""
    import inspect
    instaloader = pytest.importorskip("instaloader")
    for method in ("login", "two_factor_login", "test_login", "save_session", "load_session"):
        assert callable(getattr(instaloader.Instaloader, method))
    for method in ("get_posts", "get_reels", "get_saved_posts"):
        assert callable(getattr(instaloader.Profile, method))
    for field in ("video_view_count", "video_play_count", "video_url", "video_duration"):
        assert hasattr(instaloader.Post, field)
    assert hasattr(instaloader.NodeIterator, "freeze")
    assert hasattr(instaloader.NodeIterator, "thaw")
    assert "fatal_status_codes" in inspect.signature(instaloader.Instaloader).parameters


def test_all_account_operations_use_current_selection(tmp_path, provider, monkeypatch, selected_account_proxy):
    from reel_mcp import instagram_accounts
    from PIL import Image
    from io import BytesIO
    observed = []
    def track(cls, name):
        original = getattr(cls, name)
        def wrapper(*args, **kwargs):
            observed.append((name, current_proxy_url()))
            return original(*args, **kwargs)
        monkeypatch.setattr(cls, name, wrapper)
    for method in ("update_cookies", "test_login", "load_session"):
        track(Loader, method)
    for method in ("get_posts", "get_reels", "get_saved_posts"):
        track(Profile, method)
    def from_username(context, username):
        observed.append(("profile", current_proxy_url()))
        return Profile()
    monkeypatch.setattr(Profile, "from_username", staticmethod(from_username))
    def post_from_code(ctx, code):
        observed.append(("post", current_proxy_url()))
        post = item(code, owner=99)
        def comments():
            observed.append(("comments", current_proxy_url()))
            return iter([])
        post.get_comments = comments
        return post
    monkeypatch.setattr(provider.Post, "from_shortcode", post_from_code)
    def download(url, out, cap):
        observed.append(("cdn", current_proxy_url()))
        if url.endswith(".jpg"):
            picture = BytesIO()
            Image.new("RGB", (20, 20)).save(picture, format="JPEG")
            out.write(picture.getvalue())
        else:
            out.write(b"video")
    monkeypatch.setattr(instagram_accounts, "download_cdn", download)
    service = InstagramAccounts(tmp_path / "accounts", provider, proxy_data_dir=tmp_path / "shared")
    connect(service)
    assert all(route == "socks5h://8.8.8.8:1080" for _, route in observed)
    assert ("update_cookies", "socks5h://8.8.8.8:1080") in observed
    assert ("test_login", "socks5h://8.8.8.8:1080") in observed
    # Change the persisted selection (as Next Proxy would). No login again.
    observed.clear()
    selected_account_proxy["value"] = "1.1.1.1:1081"
    service.check("42")
    for collection in ("posts", "reels", "saved"):
        service.fetch_page("42", collection, True)
    service.comments("42", "saved", "saved1", True)
    service.thumbnail("42")
    service.thumbnail("42", "saved", "saved1")
    service.fetch_video("42", "saved", "saved1", tmp_path / "out.mp4", Settings())
    assert all(route == "socks5h://1.1.1.1:1081" for _, route in observed)
    assert {name for name, _ in observed} >= {"test_login", "profile", "get_posts", "get_reels",
                                            "get_saved_posts", "post", "comments", "cdn"}
    assert sum(name == "cdn" for name, _ in observed) == 3
    assert "update_cookies" not in {name for name, _ in observed}
    restored = InstagramAccounts(tmp_path / "accounts", provider, proxy_data_dir=tmp_path / "shared")
    restored.check("42")
    assert ("load_session", "socks5h://1.1.1.1:1081") in observed
    assert all(path == tmp_path / "shared" for path in selected_account_proxy["reads"])


def test_missing_proxy_blocks_account_network_but_preserves_local_data(tmp_path, provider, monkeypatch, selected_account_proxy):
    service = InstagramAccounts(tmp_path, provider)
    route = service.browser_login_route()
    selected_account_proxy["value"] = None
    with pytest.raises(ReelError) as err:
        service.import_browser_session(COOKIE_DATA, route)
    assert err.value.code == "proxy_required"
    selected_account_proxy["value"] = "1.1.1.1:1081"
    with pytest.raises(ReelError) as err:
        service.import_browser_session(COOKIE_DATA, route)
    assert err.value.code == "proxy_changed"
    assert connect(service)["id"] == "42"
    service.fetch_page("42", "saved", True)
    selected_account_proxy["value"] = None
    monkeypatch.setattr(Loader, "update_cookies", lambda *args: pytest.fail("Direct login attempted"))
    assert service.accounts()[0]["id"] == "42"
    assert service.catalog("42", "saved")["loaded"] == 2
    assert service.overview("42")["profile"]["id"] == "42"
    for operation in (lambda: connect(service),
                      lambda: service.check("42"),
                      lambda: service.fetch_page("42", "saved", True),
                      lambda: service.comments("42", "saved", "saved1"),
                      lambda: service.thumbnail("42"),
                      lambda: service.validate_video("42", "saved", "saved1"),
                      lambda: service.fetch_video("42", "saved", "saved1", tmp_path / "out.mp4", Settings())):
        with pytest.raises(ReelError) as err:
            operation()
        assert err.value.code == "proxy_required"
    assert service.accounts()[0]["status"] == "connected"
    assert not (tmp_path / "out.mp4").exists()


def test_selection_change_mid_operation_does_not_change_bound_route(tmp_path, provider, monkeypatch, selected_account_proxy):
    from reel_mcp import instagram_accounts
    service = InstagramAccounts(tmp_path, provider)
    connect(service)
    service.fetch_page("42", "saved", True)
    def post_from_code(ctx, code):
        assert current_proxy_url() == "socks5h://8.8.8.8:1080"
        selected_account_proxy["value"] = "1.1.1.1:1081"
        return item(code, owner=99)
    monkeypatch.setattr(provider.Post, "from_shortcode", post_from_code)
    def download(url, out, cap):
        assert current_proxy_url() == "socks5h://8.8.8.8:1080"
        out.write(b"video")
    monkeypatch.setattr(instagram_accounts, "download_cdn", download)
    service.fetch_video("42", "saved", "saved1", tmp_path / "out.mp4", Settings())
    assert selected_account_proxy["value"] == "1.1.1.1:1081"
