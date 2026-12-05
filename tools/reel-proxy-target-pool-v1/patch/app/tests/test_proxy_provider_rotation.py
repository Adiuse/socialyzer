import sys
import types
from pathlib import Path

import pytest

from reel_mcp.config import Settings
from reel_mcp.errors import ReelError
from reel_mcp.providers import instagram_public
from reel_mcp.urls import parse_reel_url

REF = parse_reel_url("https://www.instagram.com/reel/CDUMkliABpa/")


class FakeYDL:
    instances = []
    fail_first = None

    def __init__(self, options):
        self.options = options
        self.__class__.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def extract_info(self, url, download):
        if self.__class__.fail_first and len(self.__class__.instances) == 1:
            raise RuntimeError(self.__class__.fail_first)
        return {"formats": [{}], "duration": 51, "display_id": REF.shortcode}

    def process_ie_result(self, info, download):
        out = self.options["outtmpl"].replace("%(ext)s", "mp4")
        Path(out).write_bytes(b"video")
        return info


def _install_fake_ytdlp(monkeypatch, fail_first=None):
    FakeYDL.instances = []
    FakeYDL.fail_first = fail_first
    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)


def test_first_verified_proxy_is_used_immediately_and_others_are_not_tested(tmp_path, monkeypatch):
    from reel_mcp import proxy_pool

    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    monkeypatch.setenv("REEL_PROXY_ROTATION", "1")
    _install_fake_ytdlp(monkeypatch)
    tested = []

    def fake_test(_data_dir, proxy, *, force=False):
        tested.append(proxy)
        return {"ok": True, "target": "one.example", "http_status": 200}

    monkeypatch.setattr(proxy_pool, "iter_candidates", lambda _d: iter(["1.1.1.1:1080", "8.8.8.8:1080"]))
    monkeypatch.setattr(proxy_pool, "test_candidate", fake_test)

    media = instagram_public.fetch_public_reel(REF, settings)

    assert media.video_path.is_file()
    assert tested == ["1.1.1.1:1080"]
    assert FakeYDL.instances[0].options["proxy"] == "socks5h://1.1.1.1:1080"


def test_rate_limit_stops_without_trying_next_proxy(tmp_path, monkeypatch):
    from reel_mcp import proxy_pool

    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    monkeypatch.setenv("REEL_PROXY_ROTATION", "1")
    _install_fake_ytdlp(monkeypatch, "HTTP Error 429: Too Many Requests")
    tested = []

    def fake_test(_data_dir, proxy, *, force=False):
        tested.append(proxy)
        return {"ok": True, "target": "one.example", "http_status": 200}

    monkeypatch.setattr(proxy_pool, "iter_candidates", lambda _d: iter(["1.1.1.1:1080", "8.8.8.8:1080"]))
    monkeypatch.setattr(proxy_pool, "test_candidate", fake_test)

    with pytest.raises(ReelError) as exc:
        instagram_public.fetch_public_reel(REF, settings)

    assert exc.value.code == "rate_limited"
    assert tested == ["1.1.1.1:1080"]


def test_transport_failure_advances_sequentially_to_next_proxy(tmp_path, monkeypatch):
    from reel_mcp import proxy_pool

    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    monkeypatch.setenv("REEL_PROXY_ROTATION", "1")
    _install_fake_ytdlp(monkeypatch, "SSL handshake operation timed out")
    tested = []

    def fake_test(_data_dir, proxy, *, force=False):
        tested.append(proxy)
        return {"ok": True, "target": f"target-{len(tested)}.example", "http_status": 200}

    monkeypatch.setattr(proxy_pool, "iter_candidates", lambda _d: iter(["1.1.1.1:1080", "8.8.8.8:1080"]))
    monkeypatch.setattr(proxy_pool, "test_candidate", fake_test)

    media = instagram_public.fetch_public_reel(REF, settings)

    assert media.video_path.is_file()
    assert tested == ["1.1.1.1:1080", "8.8.8.8:1080"]
    assert [x.options["proxy"] for x in FakeYDL.instances] == [
        "socks5h://1.1.1.1:1080", "socks5h://8.8.8.8:1080"
    ]
