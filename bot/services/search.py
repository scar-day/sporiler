from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

import httpx
import yt_dlp
from ytmusicapi import YTMusic

from bot.config import Settings
from bot.models import TrackInfo
from bot.services.matcher import CandidateTrack, pick_best_candidate
from bot.utils.formatting import (
    clean_artist_title,
    extract_spotify_url,
    extract_year,
    extract_youtube_id,
    format_views,
    parse_duration_str,
)
from bot.utils.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

_SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
_SPOTIFY_API_BASE = "https://api.spotify.com/v1"
_SPOTIFY_OEMBED_URL = "https://open.spotify.com/oembed"
_SPOTIFY_EMBED_URL = "https://open.spotify.com/embed/{kind}/{spotify_id}"
_ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
_YOUTUBE_OEMBED_URL = "https://www.youtube.com/oembed"

SearchMode = Literal["default", "youtube", "lyrics", "lrc"]

_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE
)


def _upgrade_itunes_artwork(url: str | None) -> str | None:
    if not url:
        return None
    return re.sub(r"\d+x\d+bb", "600x600bb", url)


def _pick_spotify_cover(images: list[dict[str, Any]] | None) -> str | None:
    if not images:
        return None
    # Prefer medium-large (~300-640px) for fast Telegram thumbnail upload
    for img in images:
        if 250 <= (img.get("width") or 0) <= 640:
            return img.get("url")
    return images[0].get("url")


def _pick_yt_cover(thumbnails: list[dict[str, Any]] | None) -> str | None:
    if not thumbnails:
        return None
    url = thumbnails[-1].get("url")
    if not url:
        return None
    # Upgrade tiny 120x120 Googleusercontent thumbnails to crisp 600x600 cover art
    return re.sub(r"=w\d+-h\d+", "=w600-h600", url)


class MusicSearchService:
    """Fast multi-provider music search & Spotify URL resolver with keep-alive HTTP & TTL cache."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http: httpx.AsyncClient | None = None
        self._ytmusic = YTMusic()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ytm-search")

        self._spotify_token: str | None = None
        self._spotify_token_expires_at: float = 0.0
        self._spotify_auth_lock = asyncio.Lock()

        self._search_cache: TTLCache[list[TrackInfo]] = TTLCache(
            maxsize=1024, ttl_sec=float(settings.search_cache_ttl_sec)
        )
        self._track_cache: TTLCache[TrackInfo] = TTLCache(maxsize=4096, ttl_sec=3600.0)
        self._yt_id_cache: TTLCache[str] = TTLCache(maxsize=4096, ttl_sec=86400.0)

    async def start(self) -> None:
        if self._http is None:
            limits = httpx.Limits(max_connections=32, max_keepalive_connections=16)
            timeout = httpx.Timeout(connect=3.0, read=6.0, write=5.0, pool=3.0)
            kwargs: dict[str, Any] = {
                "http2": True,
                "limits": limits,
                "timeout": timeout,
                "follow_redirects": True,
                "headers": {
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    )
                },
            }
            if self._settings.proxy_url:
                kwargs["proxy"] = self._settings.proxy_url
            self._http = httpx.AsyncClient(**kwargs)

        # Pre-warm Spotify token in background if credentials are configured
        if self._settings.has_spotify_credentials:
            try:
                await self._get_spotify_token()
                logger.info("Spotify API authenticated (fast client_credentials mode)")
            except Exception as exc:
                logger.warning("Spotify API pre-auth failed (will retry / fallback): %s", exc)
        else:
            logger.info(
                "Spotify API keys not configured - using fast YouTube Music + iTunes fallback "
                "(Spotify links still work via public embed/oEmbed)"
            )

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self._executor.shutdown(wait=False, cancel_futures=True)

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            raise RuntimeError("MusicSearchService not started")
        return self._http

    @property
    def ytmusic(self) -> YTMusic:
        return self._ytmusic

    @property
    def executor(self) -> ThreadPoolExecutor:
        return self._executor

    def get_cached_track_info(self, track_key: str) -> TrackInfo | None:
        return self._track_cache.get(track_key)

    def remember_tracks(self, tracks: list[TrackInfo]) -> None:
        for t in tracks:
            self._track_cache.set(t.key, t)
            if t.yt_video_id:
                self._yt_id_cache.set(t.key, t.yt_video_id)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def search(
        self, query: str, limit: int | None = None, *, mode: SearchMode = "default"
    ) -> list[TrackInfo]:
        clean = query.strip()
        if not clean:
            return []
        max_items = limit or self._settings.inline_results_limit

        # 1. Direct Spotify URL handling
        sp_match = extract_spotify_url(clean)
        if sp_match:
            kind, spotify_id = sp_match
            if kind == "track":
                track = await self.get_spotify_track(spotify_id)
                return [track] if track else []
            if kind == "album":
                return await self.get_spotify_collection("album", spotify_id, limit=max_items)
            if kind == "playlist":
                return await self.get_spotify_collection("playlist", spotify_id, limit=max_items)

        # 2. Direct YouTube URL handling (works with or without --youtube)
        yt_id = extract_youtube_id(clean)
        if yt_id:
            track = await self.get_youtube_track(yt_id)
            return [track] if track else []

        # 3. In-memory TTL cache (namespaced by search mode!)
        effective_mode = "youtube" if mode == "youtube" else "default"
        cache_key = f"{effective_mode}:{max_items}:{clean.lower()}"
        cached = self._search_cache.get(cache_key)
        if cached is not None:
            return cached

        t0 = time.perf_counter()
        results: list[TrackInfo] = []

        if mode == "youtube":
            try:
                results = await self._search_youtube(clean, limit=max_items)
            except Exception as exc:
                logger.warning("YouTube flat search failed for %r: %s", clean, exc)
            if not results:
                try:
                    results = await self._search_ytmusic_videos(clean, limit=max_items)
                except Exception as exc:
                    logger.warning("YT Music videos fallback failed for %r: %s", clean, exc)
        else:
            # 4. Primary: Spotify Web API (when credentials exist)
            if self._settings.has_spotify_credentials:
                try:
                    results = await self._search_spotify(clean, limit=max_items)
                except Exception as exc:
                    logger.warning("Spotify search failed for %r: %s", clean, exc)

            # 5. Zero-auth fast primary/fallback: YouTube Music (includes yt_video_id!)
            if not results:
                try:
                    results = await self._search_ytmusic(clean, limit=max_items)
                except Exception as exc:
                    logger.warning("YouTube Music search failed for %r: %s", clean, exc)

            # 6. Secondary fallback: iTunes Search API (~200ms, studio metadata + art)
            if not results:
                try:
                    results = await self._search_itunes(clean, limit=max_items)
                except Exception as exc:
                    logger.warning("iTunes search failed for %r: %s", clean, exc)

        elapsed_ms = (time.perf_counter() - t0) * 1000
        if results:
            self.remember_tracks(results)
            self._search_cache.set(cache_key, results)
            logger.info(
                "search(%r, mode=%s) -> %d results via %s in %.0fms",
                clean,
                mode,
                len(results),
                results[0].source,
                elapsed_ms,
            )
        else:
            logger.info("search(%r, mode=%s) -> 0 results in %.0fms", clean, mode, elapsed_ms)

        return results

    async def get_youtube_track(self, video_id: str) -> TrackInfo | None:
        key = f"yt:{video_id}"
        cached = self._track_cache.get(key)
        if cached is not None:
            return cached

        url = f"https://www.youtube.com/watch?v={video_id}"
        # Fast path: YouTube oEmbed (~150ms, no auth required)
        try:
            resp = await self.http.get(_YOUTUBE_OEMBED_URL, params={"url": url, "format": "json"})
            resp.raise_for_status()
            data = resp.json()
            title = data.get("title")
            if title:
                clean_artist, clean_title = clean_artist_title(
                    data.get("author_name") or "YouTube", title
                )
                track = TrackInfo(
                    key=key,
                    title=clean_title,
                    artist=clean_artist,
                    duration_s=0,
                    cover_url=data.get("thumbnail_url")
                    or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                    yt_video_id=video_id,
                    source="youtube",
                )
                self.remember_tracks([track])
                return track
        except Exception as exc:
            logger.debug("YouTube oEmbed failed for %s: %s", video_id, exc)

        return TrackInfo(
            key=key,
            title=f"YouTube {video_id}",
            artist="YouTube",
            duration_s=0,
            cover_url=f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            yt_video_id=video_id,
            source="youtube",
        )

    async def get_spotify_track(self, spotify_id: str) -> TrackInfo | None:
        key = f"sp:{spotify_id}"
        cached = self._track_cache.get(key)
        if cached is not None:
            return cached

        track: TrackInfo | None = None
        if self._settings.has_spotify_credentials:
            try:
                token = await self._get_spotify_token()
                resp = await self.http.get(
                    f"{_SPOTIFY_API_BASE}/tracks/{spotify_id}",
                    params={"market": self._settings.spotify_market},
                    headers={"Authorization": f"Bearer {token}"},
                )
                resp.raise_for_status()
                track = self._parse_spotify_track(resp.json())
            except Exception as exc:
                logger.warning("Spotify API track lookup failed for %s: %s", spotify_id, exc)

        if track is None:
            track = await self._fetch_spotify_track_noauth(spotify_id)

        if track is not None:
            self.remember_tracks([track])
        return track

    async def get_spotify_collection(
        self, kind: str, spotify_id: str, limit: int = 20
    ) -> list[TrackInfo]:
        """Fetch tracks from a Spotify album or playlist (supports both API and embed fallback)."""
        tracks: list[TrackInfo] = []
        if self._settings.has_spotify_credentials:
            try:
                token = await self._get_spotify_token()
                endpoint = (
                    f"{_SPOTIFY_API_BASE}/albums/{spotify_id}"
                    if kind == "album"
                    else f"{_SPOTIFY_API_BASE}/playlists/{spotify_id}"
                )
                resp = await self.http.get(
                    endpoint,
                    params={"market": self._settings.spotify_market},
                    headers={"Authorization": f"Bearer {token}"},
                )
                resp.raise_for_status()
                data = resp.json()
                if kind == "album":
                    album_name = data.get("name", "")
                    cover = _pick_spotify_cover(data.get("images"))
                    for item in (data.get("tracks", {}).get("items") or [])[:limit]:
                        parsed = self._parse_spotify_track(
                            item, default_album=album_name, default_cover=cover
                        )
                        if parsed:
                            tracks.append(parsed)
                else:
                    for item in (data.get("tracks", {}).get("items") or [])[:limit]:
                        raw_track = item.get("track") if isinstance(item, dict) else None
                        if raw_track and raw_track.get("id"):
                            parsed = self._parse_spotify_track(raw_track)
                            if parsed:
                                tracks.append(parsed)
            except Exception as exc:
                logger.warning("Spotify API %s lookup failed for %s: %s", kind, spotify_id, exc)

        if not tracks:
            tracks = await self._fetch_spotify_collection_noauth(kind, spotify_id, limit=limit)

        if tracks:
            self.remember_tracks(tracks)
        return tracks

    async def resolve_yt_video_id(self, track: TrackInfo) -> str | None:
        """Resolve the best matching YouTube video ID for a TrackInfo via fast YT Music search."""
        if track.yt_video_id:
            return track.yt_video_id

        cached_id = self._yt_id_cache.get(track.key)
        if cached_id:
            return cached_id

        loop = asyncio.get_running_loop()
        query = f"{track.artist} {track.title}".strip()

        def _search_sync(q: str, search_filter: str | None, limit: int) -> list[CandidateTrack]:
            raw = self._ytmusic.search(q, filter=search_filter, limit=limit) or []
            candidates: list[CandidateTrack] = []
            for item in raw:
                vid = item.get("videoId")
                if not vid:
                    continue
                artists = ", ".join(
                    a.get("name", "") for a in (item.get("artists") or []) if a.get("name")
                )
                dur = item.get("duration_seconds")
                if not isinstance(dur, int):
                    dur = parse_duration_str(item.get("duration"))
                candidates.append(
                    CandidateTrack(
                        video_id=vid,
                        title=item.get("title") or "",
                        artist=artists,
                        duration_s=dur or 0,
                        result_type="song" if search_filter == "songs" else "video",
                        is_explicit=bool(item.get("isExplicit")),
                        channel=artists,
                    )
                )
            return candidates

        # Run ISRC search (if available) and text search concurrently for speed & accuracy!
        tasks = [loop.run_in_executor(self._executor, _search_sync, query, "songs", 6)]
        if track.isrc:
            tasks.append(loop.run_in_executor(self._executor, _search_sync, track.isrc, "songs", 3))

        results = await asyncio.gather(*tasks, return_exceptions=True)
        candidates: list[CandidateTrack] = []
        seen_ids: set[str] = set()
        for res in results:
            if isinstance(res, Exception) or not res:
                continue
            for c in res:
                if c.video_id not in seen_ids:
                    seen_ids.add(c.video_id)
                    candidates.append(c)

        best = pick_best_candidate(track, candidates, min_score=25.0)
        if best is None:
            # Broader fallback including videos (for tracks not indexed as YT Music "songs")
            try:
                vid_candidates = await loop.run_in_executor(
                    self._executor, _search_sync, query, "videos", 6
                )
                best = pick_best_candidate(track, vid_candidates, min_score=15.0)
            except Exception as exc:
                logger.warning("Fallback YT Music video search failed for %r: %s", query, exc)

        if best is not None:
            self._yt_id_cache.set(track.key, best.video_id)
            return best.video_id
        return None

    async def download_bytes(self, url: str, timeout_sec: float = 4.0) -> bytes | None:
        try:
            resp = await self.http.get(url, timeout=timeout_sec)
            resp.raise_for_status()
            return resp.content
        except Exception as exc:
            logger.debug("Failed to fetch cover/asset %s: %s", url, exc)
            return None

    # ------------------------------------------------------------------
    # Spotify API
    # ------------------------------------------------------------------

    async def _get_spotify_token(self) -> str:
        now = time.monotonic()
        if self._spotify_token and now < self._spotify_token_expires_at:
            return self._spotify_token

        async with self._spotify_auth_lock:
            now = time.monotonic()
            if self._spotify_token and now < self._spotify_token_expires_at:
                return self._spotify_token

            creds = f"{self._settings.spotify_client_id}:{self._settings.spotify_client_secret}"
            encoded = base64.b64encode(creds.encode()).decode()
            resp = await self.http.post(
                _SPOTIFY_TOKEN_URL,
                data={"grant_type": "client_credentials"},
                headers={"Authorization": f"Basic {encoded}"},
            )
            resp.raise_for_status()
            payload = resp.json()
            self._spotify_token = payload["access_token"]
            expires_in = float(payload.get("expires_in", 3600))
            self._spotify_token_expires_at = time.monotonic() + max(60.0, expires_in - 120.0)
            return self._spotify_token

    async def _search_spotify(self, query: str, limit: int) -> list[TrackInfo]:
        token = await self._get_spotify_token()
        resp = await self.http.get(
            f"{_SPOTIFY_API_BASE}/search",
            params={
                "q": query,
                "type": "track",
                "limit": min(limit, 20),
                "market": self._settings.spotify_market,
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code == 401:
            # Force token refresh once
            self._spotify_token = None
            token = await self._get_spotify_token()
            resp = await self.http.get(
                f"{_SPOTIFY_API_BASE}/search",
                params={
                    "q": query,
                    "type": "track",
                    "limit": min(limit, 20),
                    "market": self._settings.spotify_market,
                },
                headers={"Authorization": f"Bearer {token}"},
            )
        resp.raise_for_status()
        items = resp.json().get("tracks", {}).get("items") or []
        tracks: list[TrackInfo] = []
        for item in items:
            parsed = self._parse_spotify_track(item)
            if parsed:
                tracks.append(parsed)
        return tracks

    @staticmethod
    def _parse_spotify_track(
        item: dict[str, Any],
        *,
        default_album: str = "",
        default_cover: str | None = None,
    ) -> TrackInfo | None:
        track_id = item.get("id")
        title = item.get("name")
        if not track_id or not title:
            return None
        artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if a.get("name"))
        album_obj = item.get("album") or {}
        album = album_obj.get("name") or default_album
        cover = _pick_spotify_cover(album_obj.get("images")) or default_cover
        duration_s = round((item.get("duration_ms") or 0) / 1000)
        isrc = (item.get("external_ids") or {}).get("isrc")
        spotify_url = (item.get("external_urls") or {}).get(
            "spotify"
        ) or f"https://open.spotify.com/track/{track_id}"
        return TrackInfo(
            key=f"sp:{track_id}",
            title=title,
            artist=artists,
            duration_s=duration_s,
            album=album,
            cover_url=cover,
            isrc=isrc,
            spotify_url=spotify_url,
            source="spotify",
            is_explicit=bool(item.get("explicit")),
            year=extract_year(album_obj.get("release_date")),
        )

    # ------------------------------------------------------------------
    # Zero-auth Spotify embed / oEmbed parser
    # ------------------------------------------------------------------

    async def _fetch_spotify_track_noauth(self, spotify_id: str) -> TrackInfo | None:
        spotify_url = f"https://open.spotify.com/track/{spotify_id}"
        # 1. Try Spotify embed page (__NEXT_DATA__) - contains exact artist, duration, cover
        try:
            resp = await self.http.get(
                _SPOTIFY_EMBED_URL.format(kind="track", spotify_id=spotify_id)
            )
            resp.raise_for_status()
            match = _NEXT_DATA_RE.search(resp.text)
            if match:
                data = json.loads(match.group(1))
                entity = (
                    data.get("props", {})
                    .get("pageProps", {})
                    .get("state", {})
                    .get("data", {})
                    .get("entity", {})
                )
                title = entity.get("name") or entity.get("title")
                if title:
                    artists = ", ".join(
                        a.get("name", "") for a in (entity.get("artists") or []) if a.get("name")
                    )
                    duration_s = round((entity.get("duration") or 0) / 1000)
                    visuals = entity.get("visualIdentity", {}).get("image") or []
                    cover = visuals[0].get("url") if visuals else None
                    return TrackInfo(
                        key=f"sp:{spotify_id}",
                        title=title,
                        artist=artists,
                        duration_s=duration_s,
                        cover_url=cover,
                        spotify_url=spotify_url,
                        source="spotify",
                        is_explicit=bool(entity.get("isExplicit")),
                        year=extract_year(
                            (entity.get("releaseDate") or {}).get("isoString")
                            if isinstance(entity.get("releaseDate"), dict)
                            else entity.get("releaseDate")
                        ),
                    )
        except Exception as exc:
            logger.debug("Spotify embed parse failed for %s: %s", spotify_id, exc)

        # 2. Fallback: Spotify oEmbed (title + thumbnail only)
        try:
            resp = await self.http.get(_SPOTIFY_OEMBED_URL, params={"url": spotify_url})
            resp.raise_for_status()
            data = resp.json()
            title = data.get("title")
            if title:
                return TrackInfo(
                    key=f"sp:{spotify_id}",
                    title=title,
                    artist=data.get("author_name") or "",
                    duration_s=0,
                    cover_url=data.get("thumbnail_url"),
                    spotify_url=spotify_url,
                    source="spotify",
                )
        except Exception as exc:
            logger.warning("Spotify oEmbed fallback failed for %s: %s", spotify_id, exc)
        return None

    async def _fetch_spotify_collection_noauth(
        self, kind: str, spotify_id: str, limit: int = 20
    ) -> list[TrackInfo]:
        try:
            resp = await self.http.get(_SPOTIFY_EMBED_URL.format(kind=kind, spotify_id=spotify_id))
            resp.raise_for_status()
            match = _NEXT_DATA_RE.search(resp.text)
            if not match:
                return []
            data = json.loads(match.group(1))
            entity = (
                data.get("props", {})
                .get("pageProps", {})
                .get("state", {})
                .get("data", {})
                .get("entity", {})
            )
            album_name = entity.get("name", "") if kind == "album" else ""
            visuals = entity.get("visualIdentity", {}).get("image") or []
            cover = visuals[0].get("url") if visuals else None
            tracks: list[TrackInfo] = []
            for item in (entity.get("trackList") or [])[:limit]:
                uri = item.get("uri") or ""
                tid = uri.split(":")[-1] if uri.startswith("spotify:track:") else ""
                title = item.get("title")
                if not tid or not title:
                    continue
                artist = item.get("subtitle") or ""
                duration_s = round((item.get("duration") or 0) / 1000)
                tracks.append(
                    TrackInfo(
                        key=f"sp:{tid}",
                        title=title,
                        artist=artist,
                        duration_s=duration_s,
                        album=album_name,
                        cover_url=cover,
                        spotify_url=f"https://open.spotify.com/track/{tid}",
                        source="spotify",
                    )
                )
            return tracks
        except Exception as exc:
            logger.warning("Spotify embed %s parse failed for %s: %s", kind, spotify_id, exc)
            return []

    # ------------------------------------------------------------------
    # YouTube Music (zero-auth, returns yt_video_id directly!)
    # ------------------------------------------------------------------

    async def _search_ytmusic(self, query: str, limit: int) -> list[TrackInfo]:
        loop = asyncio.get_running_loop()
        raw = await loop.run_in_executor(
            self._executor,
            lambda: self._ytmusic.search(query, filter="songs", limit=limit) or [],
        )
        tracks: list[TrackInfo] = []
        for item in raw:
            vid = item.get("videoId")
            title = item.get("title")
            if not vid or not title:
                continue
            artists = ", ".join(
                a.get("name", "") for a in (item.get("artists") or []) if a.get("name")
            )
            clean_artist, clean_title = clean_artist_title(artists, title)
            album_obj = item.get("album") or {}
            album = album_obj.get("name", "") if isinstance(album_obj, dict) else ""
            dur = item.get("duration_seconds")
            if not isinstance(dur, int):
                dur = parse_duration_str(item.get("duration"))
            tracks.append(
                TrackInfo(
                    key=f"yt:{vid}",
                    title=clean_title,
                    artist=clean_artist,
                    duration_s=dur or 0,
                    album=album,
                    cover_url=_pick_yt_cover(item.get("thumbnails")),
                    yt_video_id=vid,
                    source="ytmusic",
                    is_explicit=bool(item.get("isExplicit")),
                    year=extract_year(item.get("year")),
                    views=format_views(item.get("views")),
                )
            )
        return tracks[:limit]

    # ------------------------------------------------------------------
    # YouTube raw video search (--youtube / --yt)
    # ------------------------------------------------------------------

    async def _search_youtube(self, query: str, limit: int) -> list[TrackInfo]:
        loop = asyncio.get_running_loop()
        # Fetch slightly more to skip active 24/7 livestreams
        fetch_count = min(max(limit + 4, 8), 20)

        def _flat_search() -> list[dict[str, Any]]:
            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "skip_download": True,
                "socket_timeout": 6,
            }
            if self._settings.proxy_url:
                opts["proxy"] = self._settings.proxy_url
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch{fetch_count}:{query}", download=False)
                return list((info or {}).get("entries") or [])

        entries = await loop.run_in_executor(self._executor, _flat_search)
        tracks: list[TrackInfo] = []
        for item in entries:
            if not item:
                continue
            vid = item.get("id")
            title = item.get("title")
            if not vid or not title:
                continue
            # Skip ongoing livestreams (cannot be downloaded as a short audio track)
            if item.get("live_status") == "is_live":
                continue
            dur = int(item.get("duration") or 0)
            if dur <= 0:
                continue
            channel = item.get("channel") or item.get("uploader") or "YouTube"
            clean_artist, clean_title = clean_artist_title(channel, title)
            thumbs = item.get("thumbnails") or []
            cover = thumbs[-1].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            tracks.append(
                TrackInfo(
                    key=f"yt:{vid}",
                    title=clean_title,
                    artist=clean_artist,
                    duration_s=dur,
                    cover_url=cover,
                    yt_video_id=vid,
                    source="youtube",
                    year=extract_year(item.get("upload_date")),
                    views=format_views(item.get("view_count")),
                )
            )
            if len(tracks) >= limit:
                break
        return tracks

    async def _search_ytmusic_videos(self, query: str, limit: int) -> list[TrackInfo]:
        loop = asyncio.get_running_loop()
        raw = await loop.run_in_executor(
            self._executor,
            lambda: self._ytmusic.search(query, filter="videos", limit=limit) or [],
        )
        tracks: list[TrackInfo] = []
        for item in raw:
            vid = item.get("videoId")
            title = item.get("title")
            if not vid or not title:
                continue
            dur = item.get("duration_seconds")
            if not isinstance(dur, int):
                dur = parse_duration_str(item.get("duration"))
            if dur <= 0:
                continue
            artists = ", ".join(
                a.get("name", "") for a in (item.get("artists") or []) if a.get("name")
            )
            clean_artist, clean_title = clean_artist_title(artists or "YouTube", title)
            tracks.append(
                TrackInfo(
                    key=f"yt:{vid}",
                    title=clean_title,
                    artist=clean_artist,
                    duration_s=dur,
                    cover_url=_pick_yt_cover(item.get("thumbnails")),
                    yt_video_id=vid,
                    source="youtube",
                    is_explicit=bool(item.get("isExplicit")),
                    year=extract_year(item.get("year")),
                    views=format_views(item.get("views")),
                )
            )
            if len(tracks) >= limit:
                break
        return tracks

    # ------------------------------------------------------------------
    # iTunes Search API (zero-auth ultra-fast metadata fallback)
    # ------------------------------------------------------------------

    async def _search_itunes(self, query: str, limit: int) -> list[TrackInfo]:
        resp = await self.http.get(
            _ITUNES_SEARCH_URL,
            params={"term": query, "media": "music", "entity": "song", "limit": min(limit, 20)},
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
        tracks: list[TrackInfo] = []
        for item in results:
            tid = item.get("trackId")
            title = item.get("trackName")
            if not tid or not title:
                continue
            explicitness = str(item.get("trackExplicitness") or "").lower()
            tracks.append(
                TrackInfo(
                    key=f"it:{tid}",
                    title=title,
                    artist=item.get("artistName") or "",
                    duration_s=round((item.get("trackTimeMillis") or 0) / 1000),
                    album=item.get("collectionName") or "",
                    cover_url=_upgrade_itunes_artwork(item.get("artworkUrl100")),
                    source="itunes",
                    is_explicit=explicitness == "explicit",
                    is_clean=explicitness == "cleaned",
                    year=extract_year(item.get("releaseDate")),
                    genre=item.get("primaryGenreName") or "",
                )
            )
        return tracks
