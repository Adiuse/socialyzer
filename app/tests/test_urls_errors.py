import pytest

from reel_mcp.errors import ReelError, classify_fetch_failure
from reel_mcp.urls import parse_reel_url


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/reel/CDUMkliABpa/",
    "https://instagram.com/reel/CDUMkliABpa",
    "instagram.com/reels/CDUMkliABpa/?igsh=abc123",
    "https://www.instagram.com/p/CDUMkliABpa/",
    "https://m.instagram.com/tv/CDUMkliABpa/",
    "https://www.instagram.com/some.user/reel/CDUMkliABpa/",
])
def test_accepts_reel_links(url):
    ref = parse_reel_url(url)
    assert ref.shortcode == "CDUMkliABpa"
    assert ref.url == "https://www.instagram.com/reel/CDUMkliABpa/"


@pytest.mark.parametrize("url", [
    "https://example.com/reel/CDUMkliABpa/",
    "https://instagram.com.evil.net/reel/CDUMkliABpa/",
    "https://www.instagram.com/someone/",
    "https://www.instagram.com/stories/someone/123/",
    "ftp://www.instagram.com/reel/CDUMkliABpa/",
    "https://user:pw@www.instagram.com/reel/CDUMkliABpa/",
    "https://www.instagram.com:8443/reel/CDUMkliABpa/",
    "",
])
def test_rejects_everything_else(url):
    with pytest.raises(ReelError) as exc:
        parse_reel_url(url)
    assert exc.value.code == "invalid_url"


@pytest.mark.parametrize("message, code", [
    # The imported Error Classification V2 contract separates platform policy,
    # transport failures and unknown extractor responses.
    ("[Instagram] X: Requested content is not available, rate-limit reached or login required", "rate_limited"),
    ("[Instagram] X: Instagram sent an empty media response", "fetch_failed"),
    ("This account is private", "private_account"),
    ("Login required to view this content", "login_required"),
    ("HTTP Error 429: Too Many Requests", "rate_limited"),
    ("HTTP Error 403: Forbidden", "http_forbidden"),
    ("HTTP Error 404: Not Found", "http_not_found"),
    ("Connection reset by peer", "connection_error"),
    ("Something odd", "fetch_failed"),
])
def test_fetch_failure_classification(message, code):
    err = classify_fetch_failure(message)
    assert err.code == code
    if code in ("rate_limited", "private_account", "login_required", "http_forbidden", "http_not_found", "fetch_failed"):
        assert "video_file" in err.hint
    if code == "http_not_found":
        assert "does not prove" in err.message
    if code == "rate_limited":
        assert "does not establish" in err.message
