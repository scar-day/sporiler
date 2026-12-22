from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx
from ytmusicapi import YTMusic

from bot.models import TrackInfo
from bot.utils.formatting import clean_artist_title, normalize_text
from bot.utils.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

_LRCLIB_GET_URL = "https://lrclib.net/api/get"
_LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"


@dataclass(frozen=True, slots=True)
class LyricsResult:
    plain: str
    synced: str = ""
    source: str = "lrclib"

    @property
    def has_any(self) -> bool:
        return bool(self.plain.strip() or self.synced.strip())


class LyricsService:
    """Ultra-fast lyrics fetcher (LRCLIB primary + YT Music fallback) with in-memory TTL cache."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        ytmusic: YTMusic,
        executor: ThreadPoolExecutor,
    ) -> None:
        self._http = http
        self._ytmusic = ytmusic
        self._executor = executor
        self._cache: TTLCache[LyricsResult | None] = TTLCache(maxsize=1024, ttl_sec=3600.0)

    def _cache_key(self, track: TrackInfo) -> str:
        artist, title = clean_artist_title(track.artist, track.title)
        return f"{normalize_text(artist)}|{normalize_text(title)}|{track.duration_s}"

    async def fetch(self, track: TrackInfo, *, timeout_sec: float = 3.5) -> LyricsResult | None:
        key = self._cache_key(track)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        t0 = time.perf_counter()
        artist, title = clean_artist_title(track.artist, track.title)
        primary_artist = artist.split(",")[0].strip() if artist else ""

        result: LyricsResult | None = None
        try:
            result = await asyncio.wait_for(
                self._fetch_all(track, primary_artist, title),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError:
            logger.debug("Lyrics lookup timed out for %s", track.display_title)
        except Exception as exc:
            logger.debug("Lyrics lookup failed for %s: %s", track.display_title, exc)

        elapsed_ms = (time.perf_counter() - t0) * 1000
        if result is not None:
            self._cache.set(key, result)
            logger.info(
                "lyrics(%s) -> %s (plain=%d synced=%d) in %.0fms",
                track.display_title,
                result.source,
                len(result.plain),
                len(result.synced),
                elapsed_ms,
            )
        else:
            # Short negative cache so repeated retries don't spam the API
            self._cache.set(key, None, ttl_sec=300.0)
            logger.info("lyrics(%s) -> not found in %.0fms", track.display_title, elapsed_ms)

        return result

    async def _fetch_all(
        self, track: TrackInfo, artist: str, title: str
    ) -> LyricsResult | None:
        # 1. Exact LRCLIB match (fastest, ~150-300ms)
        if artist and title:
            res = await self._lrclib_get(artist, title, track.album, track.duration_s)
            if res and res.has_any:
                return res

        # 2. Fuzzy LRCLIB search
        query = f"{artist} {title}".strip()
        if query:
            res = await self._lrclib_search(query, track.duration_s)
            if res and res.has_any:
                return res

        # 3. Fallback: YouTube Music lyrics (when we have a YT video ID)
        if track.yt_video_id:
            res = await self._ytmusic_lyrics(track.yt_video_id)
            if res and res.has_any:
                return res

        return None

    async def _lrclib_get(
        self, artist: str, title: str, album: str, duration_s: int
    ) -> LyricsResult | None:
        params: dict[str, Any] = {"artist_name": artist, "track_name": title}
        if album:
            params["album_name"] = album
        if duration_s > 0:
            params["duration"] = duration_s
        try:
            resp = await self._http.get(_LRCLIB_GET_URL, params=params, timeout=2.5)
            if resp.status_code != 200:
                return None
            data = resp.json()
            plain = (data.get("plainLyrics") or "").strip()
            synced = (data.get("syncedLyrics") or "").strip()
            if not plain and not synced:
                return None
            return LyricsResult(plain=plain, synced=synced, source="lrclib")
        except Exception:
            return None

    async def _lrclib_search(self, query: str, duration_s: int) -> LyricsResult | None:
        try:
            resp = await self._http.get(_LRCLIB_SEARCH_URL, params={"q": query}, timeout=2.5)
            if resp.status_code != 200:
                return None
            items = resp.json()
            if not isinstance(items, list) or not items:
                return None

            def _rank(item: dict[str, Any]) -> tuple[int, float]:
                has_lyrics = 1 if (item.get("plainLyrics") or item.get("syncedLyrics")) else 0
                has_synced = 1 if item.get("syncedLyrics") else 0
                dur_diff = (
                    abs(float(item.get("duration") or 0) - duration_s)
                    if duration_s > 0 and item.get("duration")
                    else 10.0
                )
                return (has_lyrics * 10 + has_synced, -dur_diff)

            best = max(items, key=_rank)
            plain = (best.get("plainLyrics") or "").strip()
            synced = (best.get("syncedLyrics") or "").strip()
            if not plain and not synced:
                return None
            return LyricsResult(plain=plain, synced=synced, source="lrclib")
        except Exception:
            return None

    async def _ytmusic_lyrics(self, video_id: str) -> LyricsResult | None:
        loop = asyncio.get_running_loop()

        def _fetch_sync() -> str:
            watch = self._ytmusic.get_watch_playlist(videoId=video_id)
            browse_id = watch.get("lyrics") if isinstance(watch, dict) else None
            if not browse_id:
                return ""
            data = self._ytmusic.get_lyrics(browseId=browse_id)
            return (data.get("lyrics") or "").strip() if isinstance(data, dict) else ""

        try:
            text = await loop.run_in_executor(self._executor, _fetch_sync)
            if not text:
                return None
            return LyricsResult(plain=text, synced="", source="ytmusic")
        except Exception:
            return None
