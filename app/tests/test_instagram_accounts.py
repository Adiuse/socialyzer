from datetime import datetime, timezone
from types import SimpleNamespace
import json
import pytest

from reel_mcp.instagram_accounts import InstagramAccounts, metrics, cdn_url
from reel_mcp.errors import ReelError
from reel_mcp.config import Settings


class TwoFactorAuthRequiredException(Exception):
    pass


class BadCredentialsException(Exception):
    pass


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


class Loader:
    context = object()
    username = None

    def __init__(self, **kwargs):
        assert kwargs["max_connection_attempts"] == 1

    def login(self, username, password):
        self.username = username
        if password == "2fa":
            raise TwoFactorAuthRequiredException()
        if password != "correct":
            raise BadCredentialsException("sensitive exception")

    def two_factor_login(self, code):
        if code != "123456":
            raise BadCredentialsException()

    def test_login(self):
        return self.username

    def save_session(self):
        return {"sessionid": "secret-cookie"}

    def load_session(self, username, session):
        assert session["sessionid"] == "secret-cookie"
        self.username = username


@pytest.fixture
def provider():
    return SimpleNamespace(Instaloader=Loader, Profile=Profile,
                           exceptions=SimpleNamespace(TwoFactorAuthRequiredException=TwoFactorAuthRequiredException),
                           Post=SimpleNamespace(from_shortcode=lambda ctx, code: item(code, owner=99)))


def test_connect_persist_restore_disconnect(tmp_path, provider):
    a = InstagramAccounts(tmp_path, provider)
    result = a.connect("owner", "correct")
    assert result["id"] == "42" and "session" not in result
    path = tmp_path / "42" / "account.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert "correct" not in path.read_text()
    assert "secret-cookie" not in json.dumps(a.accounts())
    restored = InstagramAccounts(tmp_path, provider)
    assert restored.check("42")["status"] == "connected"
    restored.disconnect("42")
    assert restored.accounts() == []


def test_two_factor_and_bad_credentials(tmp_path, provider):
    a = InstagramAccounts(tmp_path, provider)
    with pytest.raises(ReelError, match="Incorrect"):
        a.connect("owner", "wrong")
    pending = a.connect("owner", "2fa")
    assert a.accounts() == []
    with pytest.raises(ReelError, match="Incorrect"):
        a.verify_two_factor(pending["token"], "000000")
    assert a.verify_two_factor(pending["token"], "123456")["id"] == "42"
    with pytest.raises(ReelError):
        a.verify_two_factor(pending["token"], "123456")


def test_catalogs_metrics_and_unknowns(tmp_path, provider):
    a = InstagramAccounts(tmp_path, provider)
    a.connect("owner", "correct")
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
    a.connect("owner", "correct")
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
