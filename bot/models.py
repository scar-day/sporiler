from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from bot.utils.formatting import clean_artist_title

TrackSource = Literal["spotify", "itunes", "ytmusic", "youtube"]


@dataclass(frozen=True, slots=True)
class TrackInfo:
    """Normalized metadata for a single track from any search provider."""

    key: str  # Compact <=64 byte ID for Telegram inline result_id (e.g. sp:..., it:..., yt:...)
    title: str
    artist: str
    duration_s: int
    album: str = ""
    cover_url: str | None = None
    isrc: str | None = None
    spotify_url: str | None = None
    yt_video_id: str | None = None
    source: TrackSource = "spotify"
    is_explicit: bool = False
    is_clean: bool = False
    year: str = ""
    genre: str = ""
    views: str = ""

    @property
    def title_with_badge(self) -> str:
        _, title = clean_artist_title(self.artist, self.title)
        if self.is_explicit:
            return f"🅴 {title}"
        return title

    @property
    def display_title(self) -> str:
        artist, title = clean_artist_title(self.artist, self.title)
        base = f"{artist} - {title}" if artist else title
        return f"🅴 {base}" if self.is_explicit else base

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrackInfo:
        return cls(
            key=data["key"],
            title=data["title"],
            artist=data["artist"],
            duration_s=int(data.get("duration_s", 0)),
            album=data.get("album") or "",
            cover_url=data.get("cover_url"),
            isrc=data.get("isrc"),
            spotify_url=data.get("spotify_url"),
            yt_video_id=data.get("yt_video_id"),
            source=data.get("source", "spotify"),
            is_explicit=bool(data.get("is_explicit", False)),
            is_clean=bool(data.get("is_clean", False)),
            year=str(data.get("year") or ""),
            genre=str(data.get("genre") or ""),
            views=str(data.get("views") or ""),
        )


@dataclass(frozen=True, slots=True)
class CachedTrack:
    track_key: str
    file_id: str
    file_unique_id: str
    title: str
    artist: str
    album: str
    duration_s: int
    cover_url: str | None
    spotify_url: str | None
    yt_video_id: str | None
    isrc: str | None
    hit_count: int = 0
    is_explicit: bool = False
    is_clean: bool = False
    year: str = ""
    genre: str = ""
    views: str = ""


@dataclass(slots=True)
class DownloadTiming:
    resolve_ms: float = 0.0
    download_ms: float = 0.0
    cover_ms: float = 0.0
    upload_ms: float = 0.0
    total_ms: float = 0.0
    from_cache: bool = False
    transcoded: bool = False
    file_size_bytes: int = 0

    def summary(self) -> str:
        if self.from_cache:
            return f"cache_hit total={self.total_ms:.0f}ms"
        mb = self.file_size_bytes / (1024 * 1024)
        mode = "transcoded" if self.transcoded else "direct"
        return (
            f"resolve={self.resolve_ms:.0f}ms "
            f"dl={self.download_ms:.0f}ms({mode},{mb:.2f}MB) "
            f"cover={self.cover_ms:.0f}ms "
            f"upload={self.upload_ms:.0f}ms "
            f"total={self.total_ms:.0f}ms"
        )


@dataclass(slots=True)
class DownloadedAudio:
    path: Path
    cover_path: Path | None
    ext: str
    duration_s: int
    yt_video_id: str
    timing: DownloadTiming


@dataclass(slots=True)
class ResolvedAudio:
    track: TrackInfo
    cached: CachedTrack
    timing: DownloadTiming
    storage_message_id: int | None = None
