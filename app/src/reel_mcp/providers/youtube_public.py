"""Anonymous retrieval of public YouTube videos and Shorts via yt-dlp.

No cookies, browser profiles, credentials, or login sessions are used. When
SOCKS5 rotation is enabled, this provider uses the exact proxy selected in the
Instalyzer UI and does not rotate during an individual download.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from ..config import Settings
from ..errors import UPLOAD_HINT, ReelError, classify_fetch_failure
from ..urls import YouTubeRef
from .base import ReelMedia, purge_older_than

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class _SilentLogger:
    def debug(self, msg: str) -> None: ...
    def info(self, msg: str) -> None: ...
    def warning(self, msg: str) -> None: ...
    def error(self, msg: str) -> None: ...


def _clean(message: str) -> str:
    message = re.sub(r"\x1b\[[0-9;]*m", "", (message or "").strip())
    message = re.sub(r"^ERROR:\s*", "", message)
    return message[:1200]


def _ydl_options(settings: Settings, out_dir: Path) -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _SilentLogger(),
        "noplaylist": True,
        # Prefer a single file containing audio and video; cap preferred quality at 1080p.
        "format": "best[height<=1080]/best",
        "outtmpl": str(out_dir / "video.%(ext)s"),
        "max_filesize": settings.max_video_mb * 1024 * 1024,
        "socket_timeout": 20,
        "retries": 2,
        "extractor_retries": 1,
        "fragment_retries": 2,
        "cookiefile": None,
        "cookiesfrombrowser": None,
        "usenetrc": False,
        "username": None,
        "password": None,
    }


def _normalise(info: dict, ref: YouTubeRef) -> dict:
    values = {
        "platform": "YouTube",
        "video_id": info.get("id") or ref.video_id,
        # Keep the familiar fields used by the existing analysis/report pipeline.
        "shortcode": info.get("id") or ref.video_id,
        "url": info.get("webpage_url") or ref.url,
        "username": info.get("channel_id") or info.get("uploader_id"),
        "display_name": info.get("channel") or info.get("uploader"),
        "caption": info.get("description"),
        "title": info.get("title"),
        "duration_s": info.get("duration"),
        "upload_timestamp": info.get("timestamp"),
        "upload_date": info.get("upload_date"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "view_count": info.get("view_count"),
        "thumbnail_url": info.get("thumbnail"),
        "width": info.get("width"),
        "height": info.get("height"),
        "fps": info.get("fps"),
        "filesize": info.get("filesize") or info.get("filesize_approx"),
        "format": info.get("format"),
    }
    return {key: value for key, value in values.items() if value not in (None, "")}


def _lock_for(video_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(video_id, threading.Lock())


def _discard(out_dir: Path) -> None:
    if not out_dir.exists():
        return
    for path in out_dir.iterdir():
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        out_dir.rmdir()
    except OSError:
        pass


def fetch_public_video(ref: YouTubeRef, settings: Settings) -> ReelMedia:
    """Download a public YouTube video/Short; preserve Instalyzer proxy policy."""
    import yt_dlp  # lazy import; already a project dependency

    purge_older_than(settings.cache_dir, settings.cache_ttl_s)
    out_dir = settings.cache_dir / f"youtube_{ref.video_id}"
    meta_file = out_dir / "meta.json"

    with _lock_for(ref.video_id):
        cached = sorted(path for path in out_dir.glob("video.*") if not path.name.endswith(".part")) if out_dir.is_dir() else []
        if cached and meta_file.is_file():
            try:
                metadata = json.loads(meta_file.read_text(encoding="utf-8"))
                os.utime(out_dir, None)
                return ReelMedia(cached[0], "youtube_public", metadata, ["Served from cache."])
            except (OSError, ValueError):
                _discard(out_dir)

        from .. import proxy_pool

        selected_proxy: str | None = None
        options = _ydl_options(settings, out_dir)
        if proxy_pool.enabled():
            selected_proxy = proxy_pool.selected_proxy(settings.data_dir)
            if not selected_proxy:
                selection = proxy_pool.select_next(settings.data_dir)
                selected_proxy = selection.get("proxy")
                if not selected_proxy:
                    raise ReelError(
                        "network_error",
                        selection.get("message", "No SOCKS5 proxy completed a verified HTTPS probe."),
                        UPLOAD_HINT,
                    )
            options["proxy"] = proxy_pool.proxy_url(selected_proxy)
            options.update(socket_timeout=12, retries=0, extractor_retries=0, fragment_retries=0)

        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(ref.url, download=False)
                if not info or info.get("_type") == "playlist":
                    raise ReelError("no_video", "The supplied YouTube URL did not resolve to a single video.", UPLOAD_HINT)
                if not info.get("formats") and not info.get("url"):
                    raise ReelError("no_video", "This YouTube page has no downloadable video.", UPLOAD_HINT)
                duration = info.get("duration") or 0
                if duration > settings.max_duration_s:
                    raise ReelError(
                        "too_long",
                        f"Video is {duration:.0f}s; the limit is {settings.max_duration_s}s (REEL_MAX_DURATION_S).",
                        UPLOAD_HINT,
                    )
                info = ydl.process_ie_result(info, download=True)
        except ReelError:
            _discard(out_dir)
            raise
        except Exception as exc:
            _discard(out_dir)
            raw = _clean(str(exc))
            mapped = classify_fetch_failure(raw)
            if selected_proxy and proxy_pool.retryable(raw, mapped.code):
                proxy_pool.failed(settings.data_dir, selected_proxy, "download_transport_failure")
            raise ReelError(mapped.code, f"YouTube retrieval failed: {raw or type(exc).__name__}", UPLOAD_HINT) from None

        files = sorted(path for path in out_dir.glob("video.*") if not path.name.endswith(".part"))
        if not files:
            _discard(out_dir)
            raise ReelError("too_large", f"Video exceeds {settings.max_video_mb} MB or no media file was produced.", UPLOAD_HINT)

        if selected_proxy:
            proxy_pool.succeeded(settings.data_dir, selected_proxy)
        metadata = _normalise(info, ref)
        metadata["fetched_at"] = int(time.time())
        meta_file.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        return ReelMedia(files[0], "youtube_public", metadata)
