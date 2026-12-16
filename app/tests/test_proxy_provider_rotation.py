import json
import sys
import types
from pathlib import Path

import pytest

from reel_mcp.config import Settings
from reel_mcp.errors import ReelError
from reel_mcp import instagram_proxy, proxy_pool
from reel_mcp.providers import instagram_public, youtube_public
from reel_mcp.urls import parse_reel_url, parse_youtube_url

REF = parse_reel_url("https://www.instagram.com/reel/CDUMkliABpa/")
YOUTUBE_REF = parse_youtube_url("https://www.youtube.com/watch?v=94oL8lXIYlw")
PROVIDERS = [
    (instagram_public.fetch_public_reel, REF),
    (youtube_public.fetch_public_video, YOUTUBE_REF),
]


class FakeYDL:
    instances = []
    failure = None
    def __init__(self, options):
        self.options = options
        self.__class__.instances.append(self)
    def __enter__(self): return self
    def __exit__(self, *args): return None
    def extract_info(self, url, download, process=True):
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


def _system_settings(tmp_path, monkeypatch, available=True, port=10808):
    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    (tmp_path / "instagram_proxy.json").write_text(json.dumps({
        "mode": "system", "system_port": port,
    }))
    checks = []
    monkeypatch.setattr(instagram_proxy, "system_v2ray_available",
                        lambda p: checks.append(p) or available)

    def forbidden(*args, **kwargs):
        pytest.fail("System V2Ray must not access the public proxy pool")

    for name in ("enabled", "selected_proxy", "select_next", "proxy_url",
                 "retryable", "failed", "succeeded"):
        monkeypatch.setattr(proxy_pool, name, forbidden)
    return settings, checks


@pytest.mark.parametrize("fetch,ref", PROVIDERS)
@pytest.mark.parametrize("rotation", ["0", "1"])
@pytest.mark.parametrize("port", [10808, 20808])
def test_system_route_pins_both_download_stages(tmp_path, monkeypatch, fetch, ref, rotation, port):
    settings, checks = _system_settings(tmp_path, monkeypatch, port=port)
    monkeypatch.setenv("REEL_PROXY_ROTATION", rotation)
    _install_fake_ytdlp(monkeypatch)
    stages = []

    class ObservedYDL(FakeYDL):
        def extract_info(self, *args, **kwargs):
            stages.append(("extract", self.options["proxy"]))
            # A settings change during extraction must not switch the download route.
            (tmp_path / "instagram_proxy.json").write_text('{"mode":"public"}')
            return super().extract_info(*args, **kwargs)

        def process_ie_result(self, *args, **kwargs):
            stages.append(("download", self.options["proxy"]))
            return super().process_ie_result(*args, **kwargs)

    monkeypatch.setattr(sys.modules["yt_dlp"], "YoutubeDL", ObservedYDL)
    media = fetch(ref, settings)
    assert media.video_path.is_file()
    assert checks == [port]
    assert len(FakeYDL.instances) == 1
    expected = f"socks5h://127.0.0.1:{port}"
    assert stages == [("extract", expected), ("download", expected)]
    options = FakeYDL.instances[0].options
    assert options["nocheckcertificate"] is False
    assert options["cookiefile"] is None
    assert options["cookiesfrombrowser"] is None


@pytest.mark.parametrize("fetch,ref", PROVIDERS)
def test_missing_system_route_fails_before_network_extraction(tmp_path, monkeypatch, fetch, ref):
    settings, checks = _system_settings(tmp_path, monkeypatch, available=False)
    _install_fake_ytdlp(monkeypatch)
    with pytest.raises(ReelError) as err:
        fetch(ref, settings)
    assert err.value.code == "system_proxy_unavailable"
    assert checks == [10808]
    assert FakeYDL.instances == []


@pytest.mark.parametrize("fetch,ref", PROVIDERS)
def test_system_transport_failure_never_falls_back(tmp_path, monkeypatch, fetch, ref):
    settings, checks = _system_settings(tmp_path, monkeypatch)
    _install_fake_ytdlp(monkeypatch, "SSL handshake operation timed out")
    with pytest.raises(ReelError) as err:
        fetch(ref, settings)
    assert err.value.code == "tls_handshake_timeout"
    assert checks == [10808]
    assert len(FakeYDL.instances) == 1
    assert FakeYDL.instances[0].options["proxy"] == "socks5h://127.0.0.1:10808"
    assert not list(settings.cache_dir.rglob("video.*"))


@pytest.mark.parametrize("fetch,ref", PROVIDERS)
def test_default_public_mode_with_rotation_disabled_preserves_environment_route(tmp_path, monkeypatch, fetch, ref):
    settings = Settings(data_dir=tmp_path)
    settings.ensure_dirs()
    monkeypatch.setenv("REEL_PROXY_ROTATION", "0")
    _install_fake_ytdlp(monkeypatch)
    media = fetch(ref, settings)
    assert media.video_path.is_file()
    assert "proxy" not in FakeYDL.instances[0].options
