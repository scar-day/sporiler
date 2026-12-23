from __future__ import annotations

import logging
from pathlib import Path

from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TCON, TDRC, TIT2, TPE1, TXXX, USLT
from mutagen.mp4 import MP4, MP4Cover

from bot.models import TrackInfo

logger = logging.getLogger(__name__)


def embed_audio_tags(
    audio_path: Path,
    ext: str,
    track: TrackInfo,
    cover_path: Path | None = None,
    lyrics_text: str | None = None,
    *,
    title_override: str | None = None,
) -> None:
    """Embed rich metadata (title, artist, album, year, genre, explicit flag, cover, lyrics).

    Fast in-process operation (~3-10ms). Failures are logged and never abort delivery.
    """
    try:
        ext_lower = ext.lower()
        cover_bytes = cover_path.read_bytes() if cover_path and cover_path.exists() else None
        if ext_lower == "m4a":
            _tag_mp4(audio_path, track, cover_bytes, lyrics_text, title_override=title_override)
        elif ext_lower == "mp3":
            _tag_mp3(audio_path, track, cover_bytes, lyrics_text, title_override=title_override)
    except Exception as exc:
        logger.debug("Failed to embed tags into %s: %s", audio_path.name, exc)


def _tag_mp4(
    audio_path: Path,
    track: TrackInfo,
    cover_bytes: bytes | None,
    lyrics_text: str | None,
    *,
    title_override: str | None = None,
) -> None:
    mp4 = MP4(str(audio_path))
    mp4["\xa9nam"] = [title_override or track.title]
    if track.artist:
        mp4["\xa9ART"] = [track.artist]
    if track.album:
        mp4["\xa9alb"] = [track.album]
    if track.year:
        mp4["\xa9day"] = [track.year]
    if track.genre:
        mp4["\xa9gen"] = [track.genre]
    if lyrics_text:
        mp4["\xa9lyr"] = [lyrics_text]
    # Apple/iTunes content advisory atom: 1 = Explicit, 2 = Clean
    if track.is_explicit:
        mp4["rtng"] = [1]
    elif track.is_clean:
        mp4["rtng"] = [2]
    if cover_bytes:
        img_fmt = (
            MP4Cover.FORMAT_PNG
            if cover_bytes[:8] == b"\x89PNG\r\n\x1a\n"
            else MP4Cover.FORMAT_JPEG
        )
        mp4["covr"] = [MP4Cover(cover_bytes, imageformat=img_fmt)]
    mp4.save()


def _tag_mp3(
    audio_path: Path,
    track: TrackInfo,
    cover_bytes: bytes | None,
    lyrics_text: str | None,
    *,
    title_override: str | None = None,
) -> None:
    try:
        tags = ID3(str(audio_path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.add(TIT2(encoding=3, text=title_override or track.title))
    if track.artist:
        tags.add(TPE1(encoding=3, text=track.artist))
    if track.album:
        tags.add(TALB(encoding=3, text=track.album))
    if track.year:
        tags.add(TDRC(encoding=3, text=track.year))
    if track.genre:
        tags.add(TCON(encoding=3, text=track.genre))
    if lyrics_text:
        tags.add(USLT(encoding=3, lang="eng", desc="", text=lyrics_text))
    if track.is_explicit:
        tags.add(TXXX(encoding=3, desc="ITUNESADVISORY", text="1"))
        tags.add(TXXX(encoding=3, desc="EXPLICIT", text="1"))
    elif track.is_clean:
        tags.add(TXXX(encoding=3, desc="ITUNESADVISORY", text="2"))
    if cover_bytes:
        mime = "image/png" if cover_bytes[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover_bytes))
    tags.save(str(audio_path))
