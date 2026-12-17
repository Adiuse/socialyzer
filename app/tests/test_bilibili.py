from pathlib import Path
from unittest.mock import patch
import pytest
from reel_mcp.urls import parse_media_url, BilibiliRef
from reel_mcp.config import Settings
from reel_mcp.errors import ReelError
from reel_mcp.providers.base import ReelMedia
from reel_mcp.sources import resolve_media
from reel_mcp.analysis import _access

@pytest.mark.parametrize("prefix", ["", "en/"])
def test_bilibili_url(prefix):
    ref = parse_media_url(f"https://www.bilibili.com/{prefix}video/BV13MCTzAEMN/?spm_id_from=123")
    assert isinstance(ref, BilibiliRef)
    assert ref.url == "https://www.bilibili.com/video/BV13MCTzAEMN/"

@pytest.mark.parametrize("url", ["https://bilibili.com.evil.example/video/BV13MCTzAEMN/", "https://www.bilibili.com/video/invalid", "https://www.bilibili.com:123/video/BV13MCTzAEMN/"])
def test_invalid_bilibili(url):
    with pytest.raises(ReelError):
        parse_media_url(url)

def test_bilibili_source(tmp_path):
    settings = Settings(data_dir=tmp_path)
    media = ReelMedia(Path("video.mp4"), "bilibili_public", {"platform": "Bilibili"})
    with patch("reel_mcp.sources.fetch_bilibili_video", return_value=media) as fetch:
        assert resolve_media("https://www.bilibili.com/en/video/BV13MCTzAEMN/", None, settings) is media
        fetch.assert_called_once()
    assert "Bilibili" in _access(media)
