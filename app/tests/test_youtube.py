from pathlib import Path

import pytest

from reel_mcp.config import Settings
from reel_mcp.errors import ReelError
from reel_mcp.providers import youtube_public
from reel_mcp.sources import resolve_media
from reel_mcp.urls import YouTubeRef, parse_media_url, parse_youtube_url


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtube.com/shorts/dQw4w9WgXcQ?feature=share",
    "https://youtu.be/dQw4w9WgXcQ?t=10",
    "https://m.youtube.com/live/dQw4w9WgXcQ",
    "https://www.youtube.com/embed/dQw4w9WgXcQ",
])
def test_parse_youtube_links(url):
    ref = parse_youtube_url(url)
    assert ref.video_id == "dQw4w9WgXcQ"
    assert ref.url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert isinstance(parse_media_url(url), YouTubeRef)


@pytest.mark.parametrize("url", [
    "https://youtube.com.evil.example/shorts/dQw4w9WgXcQ",
    "https://youtu.be.evil.example/dQw4w9WgXcQ",
    "https://youtube.com/shorts/not-an-id",
    "ftp://youtube.com/watch?v=dQw4w9WgXcQ",
    "https://user:pass@youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtube.com:8443/watch?v=dQw4w9WgXcQ",
    "https://youtube.com/playlist?list=PL1234567890",
])
def test_reject_unsupported_youtube_urls(url):
    with pytest.raises(ReelError):
        parse_youtube_url(url)


def test_existing_instagram_parser_still_routes_to_instagram():
    ref = parse_media_url("https://www.instagram.com/reel/CDUMkliABpa/")
    assert ref.shortcode == "CDUMkliABpa"


def test_youtube_provider_is_anonymous(tmp_path):
    settings = Settings(data_dir=tmp_path)
    opts = youtube_public._ydl_options(settings, tmp_path)
    assert opts["cookiefile"] is None
    assert opts["cookiesfrombrowser"] is None
    assert opts["usenetrc"] is False
    assert opts["username"] is None and opts["password"] is None
    assert opts["noplaylist"] is True


def test_resolver_routes_youtube_without_meta_oembed(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    expected = object()
    called = {}

    def fake_fetch(ref, received_settings):
        called["ref"] = ref
        called["settings"] = received_settings
        return expected

    monkeypatch.setattr("reel_mcp.sources.fetch_public_video", fake_fetch)
    monkeypatch.setattr("reel_mcp.sources.fetch_oembed", lambda *a, **k: pytest.fail("oEmbed must not run for YouTube"))
    result = resolve_media("https://youtube.com/shorts/dQw4w9WgXcQ", None, settings)
    assert result is expected
    assert called["ref"].video_id == "dQw4w9WgXcQ"


def test_public_fetch_setting_disables_youtube_too(tmp_path):
    settings = Settings(data_dir=tmp_path, public_fetch=False)
    with pytest.raises(ReelError) as exc:
        resolve_media("https://youtu.be/dQw4w9WgXcQ", None, settings)
    assert exc.value.code == "public_fetch_disabled"


def test_youtube_download_uses_the_selected_socks5_proxy(tmp_path, monkeypatch):
    import yt_dlp
    from reel_mcp import proxy_pool

    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    observed = {}
    succeeded = []

    class FakeYDL:
        def __init__(self, options):
            observed.update(options)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None
        def extract_info(self, url, download):
            observed["url"] = url
            observed["download_flag"] = download
            return {"id": "dQw4w9WgXcQ", "formats": [{"format_id": "18"}], "duration": 12,
                    "title": "Test video", "ext": "mp4"}
        def process_ie_result(self, info, download):
            target = Path(observed["outtmpl"].replace("%(ext)s", "mp4"))
            target.write_bytes(b"video")
            return info

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(proxy_pool, "enabled", lambda: True)
    monkeypatch.setattr(proxy_pool, "selected_proxy", lambda data_dir: "217.12.209.4:1080")
    monkeypatch.setattr(proxy_pool, "proxy_url", lambda endpoint: "socks5h://" + endpoint)
    monkeypatch.setattr(proxy_pool, "succeeded", lambda data_dir, endpoint: succeeded.append(endpoint))

    media = youtube_public.fetch_public_video(parse_youtube_url("https://youtu.be/dQw4w9WgXcQ"), settings)
    assert observed["proxy"] == "socks5h://217.12.209.4:1080"
    assert observed["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert media.source == "youtube_public"
    assert media.video_path.is_file()
    assert succeeded == ["217.12.209.4:1080"]
