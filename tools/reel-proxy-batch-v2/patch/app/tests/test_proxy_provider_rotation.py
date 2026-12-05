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
    failure = None
    def __init__(self, options):
        self.options = options
        self.__class__.instances.append(self)
    def __enter__(self): return self
    def __exit__(self, *args): return None
    def extract_info(self, url, download):
        if self.__class__.failure:
            raise RuntimeError(self.__class__.failure)
        return {"formats": [{}], "duration": 51, "display_id": REF.shortcode}
    def process_ie_result(self, info, download):
        out = self.options["outtmpl"].replace("%(ext)s", "mp4")
        Path(out).write_bytes(b"video")
        return info


def _install_fake_ytdlp(monkeypatch, failure=None):
    FakeYDL.instances = []
    FakeYDL.failure = failure
    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)


def test_selected_proxy_is_used_immediately_without_testing_other_proxies(tmp_path, monkeypatch):
    from reel_mcp import proxy_pool
    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    monkeypatch.setenv("REEL_PROXY_ROTATION", "1")
    _install_fake_ytdlp(monkeypatch)
    monkeypatch.setattr(proxy_pool, "selected_proxy", lambda _d: "1.1.1.1:1080")
    monkeypatch.setattr(proxy_pool, "select_next", lambda _d: (_ for _ in ()).throw(AssertionError("must not select again")))
    media = instagram_public.fetch_public_reel(REF, settings)
    assert media.video_path.is_file()
    assert len(FakeYDL.instances) == 1
    assert FakeYDL.instances[0].options["proxy"] == "socks5h://1.1.1.1:1080"


def test_when_no_proxy_is_selected_download_invokes_batch_selector_once(tmp_path, monkeypatch):
    from reel_mcp import proxy_pool
    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    monkeypatch.setenv("REEL_PROXY_ROTATION", "1")
    _install_fake_ytdlp(monkeypatch)
    calls = []
    monkeypatch.setattr(proxy_pool, "selected_proxy", lambda _d: None)
    monkeypatch.setattr(proxy_pool, "select_next", lambda _d: calls.append("batch") or {"ok": True, "proxy": "8.8.8.8:1080"})
    media = instagram_public.fetch_public_reel(REF, settings)
    assert media.video_path.is_file()
    assert calls == ["batch"]
    assert FakeYDL.instances[0].options["proxy"] == "socks5h://8.8.8.8:1080"


def test_rate_limit_stops_without_rotating_proxy(tmp_path, monkeypatch):
    from reel_mcp import proxy_pool
    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    monkeypatch.setenv("REEL_PROXY_ROTATION", "1")
    _install_fake_ytdlp(monkeypatch, "HTTP Error 429: Too Many Requests")
    monkeypatch.setattr(proxy_pool, "selected_proxy", lambda _d: "1.1.1.1:1080")
    calls = []
    monkeypatch.setattr(proxy_pool, "select_next", lambda _d: calls.append("next"))
    with pytest.raises(ReelError) as exc:
        instagram_public.fetch_public_reel(REF, settings)
    assert exc.value.code == "rate_limited"
    assert calls == []
    assert len(FakeYDL.instances) == 1


def test_transport_failure_does_not_silently_rotate_to_another_proxy(tmp_path, monkeypatch):
    from reel_mcp import proxy_pool
    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    monkeypatch.setenv("REEL_PROXY_ROTATION", "1")
    _install_fake_ytdlp(monkeypatch, "SSL handshake operation timed out")
    monkeypatch.setattr(proxy_pool, "selected_proxy", lambda _d: "1.1.1.1:1080")
    calls = []
    monkeypatch.setattr(proxy_pool, "select_next", lambda _d: calls.append("next"))
    with pytest.raises(ReelError):
        instagram_public.fetch_public_reel(REF, settings)
    assert calls == []
    assert len(FakeYDL.instances) == 1
