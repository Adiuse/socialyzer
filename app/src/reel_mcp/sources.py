"""Resolve a supported social-video URL or an uploaded local video."""
from __future__ import annotations

from .config import Settings
from .errors import UPLOAD_HINT, ReelError
from .providers.base import ReelMedia
from .providers.instagram_public import fetch_public_reel
from .providers.meta_oembed import fetch_oembed
from .providers.user_file import resolve_user_file
from .providers.youtube_public import fetch_public_video
from .urls import ReelRef, YouTubeRef, BilibiliRef, parse_media_url
from .providers.bilibili_public import fetch_public_video as fetch_bilibili_video


def resolve_media(url: str | None, video_file: str | None, settings: Settings) -> ReelMedia:
    """Blocking. Retrieve a supported public video or resolve a user upload."""
    if video_file:
        media = resolve_user_file(video_file, settings)
        if url:
            try:
                ref = parse_media_url(url)
            except ReelError:
                media.notes.append("`url` ignored: not a supported Instagram, YouTube or Bilibili video link.")
            else:
                if isinstance(ref, ReelRef):
                    media.metadata.update(platform="Instagram", shortcode=ref.shortcode, url=ref.url)
                    official, note = fetch_oembed(ref, settings)
                    if official:
                        media.metadata["official_oembed"] = official
                    if settings.meta_access_token:
                        media.notes.append(note)
                else:
                    media.metadata.update(platform="Bilibili" if isinstance(ref, BilibiliRef) else "YouTube", video_id=ref.video_id, url=ref.url)
        return media

    if not url:
        raise ReelError(
            "missing_input",
            "Pass `url` (a public Instagram, YouTube or Bilibili video link) or `video_file` (the name of an uploaded video).",
            UPLOAD_HINT,
        )

    ref = parse_media_url(url)
    if isinstance(ref, (YouTubeRef, BilibiliRef)):
        if not settings.public_fetch:
            raise ReelError(
                "public_fetch_disabled",
                "Public video retrieval is disabled on this server (REEL_PUBLIC_FETCH=0). "
                "Upload the video file using `video_file` instead.",
                UPLOAD_HINT,
            )
        return fetch_bilibili_video(ref, settings) if isinstance(ref, BilibiliRef) else fetch_public_video(ref, settings)

    # Preserve the existing Instagram oEmbed and disabled-fetch behavior exactly.
    official, note = fetch_oembed(ref, settings)
    notes = [note] if settings.meta_access_token else []
    if not settings.public_fetch:
        err = ReelError(
            "public_fetch_disabled",
            "Downloading reels from Instagram is disabled on this server (REEL_PUBLIC_FETCH=0). "
            "Meta's official APIs do not hand out video files for other accounts' reels.",
            UPLOAD_HINT,
        )
        err.details = {k: v for k, v in (("official_oembed", official), ("notes", notes)) if v}
        raise err
    try:
        media = fetch_public_reel(ref, settings)
    except ReelError as err:
        err.details = {k: v for k, v in (("official_oembed", official), ("notes", notes)) if v}
        raise
    if official:
        media.metadata["official_oembed"] = official
    media.notes.extend(notes)
    return media
