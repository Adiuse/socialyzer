import shutil
import subprocess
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
    assert opts["no_warnings"] is False


def _synthetic_formats():
    # A public YouTube client providing adaptive streams but no pre-merged file.
    return [
        {"format_id": "137", "url": "https://example.invalid/video.mp4", "ext": "mp4",
         "vcodec": "avc1.640028", "acodec": "none", "width": 1920, "height": 1080, "tbr": 1500},
        {"format_id": "140", "url": "https://example.invalid/audio.m4a", "ext": "m4a",
         "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128},
        {"format_id": "299", "url": "https://example.invalid/4k.mp4", "ext": "mp4",
         "vcodec": "avc1.640028", "acodec": "none", "width": 3840, "height": 2160, "tbr": 5000},
    ]


def _synthetic_info(formats):
    return {"id": "test", "title": "Synthetic video", "extractor": "youtube",
            "extractor_key": "Youtube", "webpage_url": "https://example.invalid/watch",
            "duration": 12, "formats": formats}


@pytest.mark.parametrize("vertical", [False, True])
def test_real_yt_dlp_selects_separate_audio_and_video(tmp_path, vertical):
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import ExtractorError

    formats = _synthetic_formats()
    if vertical:
        for fmt in formats:
            if "width" in fmt:
                fmt["width"], fmt["height"] = fmt["height"], fmt["width"]
    options = dict(youtube_public._ydl_options(Settings(), tmp_path), simulate=True)

    # The original selector reproduces the reported error with the real library.
    with YoutubeDL(dict(options, format="best[height<=1080]/best")) as ydl:
        with pytest.raises(ExtractorError, match="Requested format is not available"):
            ydl.process_ie_result(_synthetic_info([dict(fmt) for fmt in formats]), download=False)

    # The fix selects both streams while preferring 1080p, including Shorts.
    with YoutubeDL(options) as ydl:
        info = ydl.process_ie_result(_synthetic_info(formats), download=False)
    assert [fmt["format_id"] for fmt in info["requested_formats"]] == ["137", "140"]


def test_real_yt_dlp_accepts_premerged_format(tmp_path):
    from yt_dlp import YoutubeDL

    formats = [{"format_id": "18", "url": "https://example.invalid/combined.mp4", "ext": "mp4",
                "vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "width": 640, "height": 360}]
    options = dict(youtube_public._ydl_options(Settings(), tmp_path), simulate=True)
    with YoutubeDL(options) as ydl:
        info = ydl.process_ie_result(_synthetic_info(formats), download=False)
    assert info["format_id"] == "18"


def test_real_yt_dlp_merges_streams_and_caches_final_file(tmp_path, monkeypatch):
    import yt_dlp
    from reel_mcp import media, proxy_pool

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are required to test merging")
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    video = tmp_path / "source.mp4"
    audio = tmp_path / "source.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=10:d=1",
                    "-an", "-c:v", "libx264", str(video)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=400:duration=1",
                    "-vn", "-c:a", "aac", str(audio)], check=True)
    formats = _synthetic_formats()[:2]
    formats[0].update(url=video.as_uri(), width=160, height=90)
    formats[1].update(url=audio.as_uri())
    ref = parse_youtube_url("https://youtu.be/dQw4w9WgXcQ")

    def fake_extract(self, url, download, process):
        assert url == ref.url and not download and not process
        return _synthetic_info(formats)

    # No network: only extraction is faked. Real yt-dlp downloads both local
    # files and invokes FFmpeg. File URLs are enabled ONLY in this test.
    options = youtube_public._ydl_options
    monkeypatch.setattr(youtube_public, "_ydl_options",
                        lambda s, p: dict(options(s, p), enable_file_urls=True))
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", fake_extract)
    monkeypatch.setattr(proxy_pool, "enabled", lambda: False)

    result = youtube_public.fetch_public_video(ref, settings)
    assert result.video_path.name == "video.mp4"
    assert media.probe(result.video_path)["audio"] is not None
    assert list(result.video_path.parent.glob("video.*")) == [result.video_path]
    cached = youtube_public.fetch_public_video(ref, settings)
    assert cached.video_path == result.video_path and cached.notes == ["Served from cache."]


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
        def extract_info(self, url, download, process):
            observed["url"] = url
            observed["download_flag"] = download
            observed["process_flag"] = process
            return {"id": "dQw4w9WgXcQ", "formats": [{"format_id": "18"}], "duration": 12,
                    "title": "Test video", "ext": "mp4"}
        def process_ie_result(self, info, download):
            target = Path(observed["outtmpl"].replace("%(ext)s", "mp4"))
            target.with_name("video.f137.mp4").write_bytes(b"unfinished stream")
            target.write_bytes(b"video")
            return info

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(proxy_pool, "enabled", lambda: True)
    monkeypatch.setattr(proxy_pool, "selected_proxy", lambda data_dir: "217.12.209.4:1080")
    monkeypatch.setattr(proxy_pool, "proxy_url", lambda endpoint: "socks5h://" + endpoint)
    monkeypatch.setattr(proxy_pool, "succeeded", lambda data_dir, endpoint: succeeded.append(endpoint))

    media = youtube_public.fetch_public_video(parse_youtube_url("https://youtu.be/dQw4w9WgXcQ"), settings)
    assert observed["proxy"] == "socks5h://217.12.209.4:1080"
    assert observed["socket_timeout"] == 30
    assert observed["retries"] == 2
    assert observed["extractor_retries"] == 2
    assert observed["fragment_retries"] == 2
    assert observed["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert observed["download_flag"] is False and observed["process_flag"] is False
    assert media.source == "youtube_public"
    assert media.video_path.is_file()
    assert media.video_path.name == "video.mp4"
    assert succeeded == ["217.12.209.4:1080"]


@pytest.mark.parametrize("case, expected_code", [
    ("format_error", "format_unavailable"), ("bot_check", "access_restricted"),
    ("incomplete_merge", "too_large"), ("oversize_merge", "too_large"),
])
def test_youtube_failed_merges_are_not_cached(tmp_path, monkeypatch, case, expected_code):
    import yt_dlp
    from reel_mcp import proxy_pool

    settings = Settings(data_dir=tmp_path, max_video_mb=1)
    settings.ensure_dirs()
    ref = parse_youtube_url("https://youtu.be/dQw4w9WgXcQ")

    class FakeYDL:
        def __init__(self, options):
            self.out_dir = Path(options["outtmpl"]).parent
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None
        def extract_info(self, url, download, process):
            return _synthetic_info(_synthetic_formats())
        def process_ie_result(self, info, download):
            if case == "format_error":
                raise yt_dlp.utils.ExtractorError("Requested format is not available", expected=True)
            if case == "bot_check":
                raise yt_dlp.utils.ExtractorError("Sign in to confirm you’re not a bot", expected=True)
            (self.out_dir / "video.f137.mp4").write_bytes(b"video-only")
            (self.out_dir / "video.f140.m4a").write_bytes(b"audio-only")
            if case == "oversize_merge":
                (self.out_dir / "video.mp4").write_bytes(b"x" * (1024 * 1024 + 1))
            return info

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(proxy_pool, "enabled", lambda: False)
    with pytest.raises(ReelError) as exc:
        youtube_public.fetch_public_video(ref, settings)
    assert exc.value.code == expected_code
    assert not (settings.cache_dir / f"youtube_{ref.video_id}").exists()
