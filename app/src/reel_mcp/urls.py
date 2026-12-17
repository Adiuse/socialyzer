"""Validate and normalise Instagram reel URLs.

Only instagram.com reel/post/tv links are accepted. Anything else is rejected before a network
request is made, which also means the server cannot be pointed at arbitrary hosts (SSRF).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from .errors import ReelError

_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
_PATH = re.compile(
    r"^/(?:(?P<user>[A-Za-z0-9._]{1,30})/)?(?P<kind>reels?|p|tv)/(?P<code>[A-Za-z0-9_-]{5,32})/?$"
)


@dataclass(frozen=True)
class ReelRef:
    shortcode: str
    url: str  # canonical https://www.instagram.com/reel/<code>/
    username: str | None = None


def parse_reel_url(raw: str) -> ReelRef:
    raw = (raw or "").strip()
    if "://" not in raw:
        raw = "https://" + raw  # tolerate "instagram.com/reel/..." pasted without a scheme
    parts = urlsplit(raw)
    bad = ReelError(
        "invalid_url",
        "Expected a link like https://www.instagram.com/reel/<shortcode>/ "
        "(profile, story and highlight links are not supported).",
    )
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in _HOSTS:
        raise bad
    if parts.username or parts.password or parts.port:
        raise bad
    m = _PATH.match(parts.path)
    if not m:
        raise bad
    code = m.group("code")
    return ReelRef(
        shortcode=code,
        url=f"https://www.instagram.com/reel/{code}/",
        username=m.group("user"),
    )


@dataclass(frozen=True)
class YouTubeRef:
    """A validated public YouTube video reference."""

    video_id: str
    url: str


def parse_youtube_url(raw: str) -> YouTubeRef:
    """Accept standard YouTube watch, Shorts, live, embed and youtu.be URLs."""
    raw = (raw or "").strip()
    if "://" not in raw:
        raw = "https://" + raw
    bad = ReelError(
        "invalid_url",
        "Expected a public YouTube link such as https://www.youtube.com/watch?v=<video_id>, "
        "https://www.youtube.com/shorts/<video_id>, or https://youtu.be/<video_id>.",
    )
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise bad
    hosts = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
    if parts.scheme not in ("http", "https") or host not in hosts:
        raise bad
    if parts.username or parts.password or port is not None:
        raise bad

    video_id = None
    if host == "youtu.be":
        segments = [part for part in parts.path.split("/") if part]
        if len(segments) == 1:
            video_id = segments[0]
    elif parts.path.rstrip("/") == "/watch":
        values = parse_qs(parts.query).get("v", [])
        if len(values) == 1:
            video_id = values[0]
    else:
        match = re.fullmatch(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})/?", parts.path)
        if match:
            video_id = match.group(1)

    if not video_id or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise bad
    return YouTubeRef(video_id=video_id, url=f"https://www.youtube.com/watch?v={video_id}")


@dataclass(frozen=True)
class BilibiliRef:
    video_id: str
    url: str


def parse_bilibili_url(raw: str) -> BilibiliRef:
    bad = ReelError("invalid_url", "Expected a public Bilibili video URL.")
    raw = (raw or "").strip()
    try:
        parts = urlsplit(raw if "://" in raw else "https://" + raw)
        if (parts.scheme not in ("http", "https") or
                parts.hostname not in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"} or
                parts.username or parts.password or parts.port is not None):
            raise bad
    except ValueError:
        raise bad
    match = re.fullmatch(r"/(?:en/)?video/(BV[A-Za-z0-9]{10})/?", parts.path)
    if not match:
        raise bad
    video_id = match.group(1)
    return BilibiliRef(video_id, f"https://www.bilibili.com/video/{video_id}/")


def parse_media_url(raw: str) -> ReelRef | YouTubeRef | BilibiliRef:
    """Route a supported Instagram or YouTube URL to its strict parser."""
    candidate = (raw or "").strip()
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        host = (urlsplit(candidate).hostname or "").lower()
    except ValueError:
        host = ""
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
        return parse_youtube_url(raw)
    if host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
        return parse_bilibili_url(raw)
    if host in _HOSTS:
        return parse_reel_url(raw)
    raise ReelError("invalid_url", "Expected a public Instagram, YouTube or Bilibili video URL.")

