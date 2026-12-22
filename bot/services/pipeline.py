from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
import time

from aiogram import Bot
from aiogram.types import FSInputFile

from bot.cache.db import TrackCacheDB
from bot.config import Settings
from bot.models import DownloadedAudio, DownloadTiming, ResolvedAudio, TrackInfo
from bot.services.downloader import DownloadError, FastAudioDownloader
from bot.services.search import MusicSearchService
from bot.utils.cooldown import CooldownLimiter
from bot.utils.formatting import clean_artist_title, safe_filename

logger = logging.getLogger(__name__)


class CooldownError(DownloadError):
    """Raised when a user hits the per-user download cooldown."""

    def __init__(self, retry_after_s: int) -> None:
        self.retry_after_s = retry_after_s
        super().__init__(f"Подожди {retry_after_s} сек. перед следующей скачкой.")


class AudioPipeline:
    """Coordinates cache lookup, single-flight deduplication, downloading, and Telegram upload."""

    def __init__(
        self,
        settings: Settings,
        db: TrackCacheDB,
        search: MusicSearchService,
        downloader: FastAudioDownloader,
    ) -> None:
        self._settings = settings
        self._db = db
        self._search = search
        self._downloader = downloader
        self._inflight: dict[str, asyncio.Task[ResolvedAudio]] = {}
        self._cooldown = CooldownLimiter(settings.download_cooldown_sec)

    async def get_track_info(self, track_key: str) -> TrackInfo | None:
        """Resolve TrackInfo from fast in-memory cache, then persistent SQLite metadata."""
        info = self._search.get_cached_track_info(track_key)
        if info is None:
            info = await self._db.get_track_meta(track_key)
            if info is not None:
                self._search.remember_tracks([info])
        # If it's a Spotify key that wasn't cached yet, fetch it on the fly
        if info is None and track_key.startswith("sp:"):
            info = await self._search.get_spotify_track(track_key[3:])
            if info is not None:
                await self._db.save_track_meta_batch([info])
        if info is None:
            return None
        clean_artist, clean_title = clean_artist_title(info.artist, info.title)
        if clean_artist != info.artist or clean_title != info.title:
            return replace(info, artist=clean_artist, title=clean_title)
        return info

    async def resolve_for_inline(
        self, bot: Bot, track: TrackInfo, *, user_id: int | None = None
    ) -> ResolvedAudio:
        """Ensure track exists in Telegram cache (via STORAGE_CHANNEL_ID) and return file_id."""
        t_start = time.perf_counter()

        # 1. Fast SQLite cache lookup (exact key / ISRC / known yt_video_id)
        cached = await self._db.get_cached(
            track.key, isrc=track.isrc, yt_video_id=track.yt_video_id, increment_hit=True
        )
        if cached is not None:
            if user_id is not None:
                await self._db.record_history(user_id, cached.track_key)
            timing = DownloadTiming(
                total_ms=(time.perf_counter() - t_start) * 1000, from_cache=True
            )
            logger.info("[%s] %s | %s", track.key, track.display_title, timing.summary())
            return ResolvedAudio(track=track, cached=cached, timing=timing)

        if not self._settings.has_storage_channel:
            raise DownloadError(
                "STORAGE_CHANNEL_ID не задан в .env - он нужен для отправки аудио в inline-режиме."
            )

        # 2. Single-flight deduplication: share an in-progress download for the same track
        existing = self._inflight.get(track.key)
        if existing is not None:
            logger.debug("[%s] joining in-flight download", track.key)
            resolved = await asyncio.shield(existing)
            if user_id is not None:
                await self._db.record_history(user_id, resolved.cached.track_key)
            return resolved

        # 3. Per-user cooldown applies only to new uncached downloads (cache hits stay instant)
        wait_s = self._cooldown.try_acquire(user_id)
        if wait_s > 0:
            raise CooldownError(wait_s)

        task = asyncio.create_task(self._download_and_cache(bot, track, t_start))
        self._inflight[track.key] = task
        try:
            resolved = await task
            if user_id is not None:
                await self._db.record_history(user_id, resolved.cached.track_key)
            return resolved
        except Exception:
            self._cooldown.release(user_id)
            raise
        finally:
            self._inflight.pop(track.key, None)

    async def _download_and_cache(
        self, bot: Bot, track: TrackInfo, t_start: float
    ) -> ResolvedAudio:
        downloaded: DownloadedAudio | None = None
        try:
            # 1. Resolve YT video ID (0ms if track already came from YT Music!)
            t_r = time.perf_counter()
            yt_video_id = await self._search.resolve_yt_video_id(track)
            resolve_ms = (time.perf_counter() - t_r) * 1000
            if not yt_video_id:
                raise DownloadError(f"Не удалось найти аудио для «{track.display_title}»")

            # 2. Second cache check by resolved yt_video_id (cross-provider dedup!)
            cached = await self._db.get_cached(
                track.key, isrc=track.isrc, yt_video_id=yt_video_id, increment_hit=True
            )
            if cached is not None:
                timing = DownloadTiming(
                    resolve_ms=resolve_ms,
                    total_ms=(time.perf_counter() - t_start) * 1000,
                    from_cache=True,
                )
                logger.info(
                    "[%s] cross-cache hit via yt:%s | %s",
                    track.key,
                    yt_video_id,
                    timing.summary(),
                )
                return ResolvedAudio(track=track, cached=cached, timing=timing)

            # 3. Download audio + cover art in parallel
            downloaded = await self._downloader.download(
                track, yt_video_id, resolve_ms=resolve_ms
            )

            # 4. Upload once to STORAGE_CHANNEL_ID to get a permanent Telegram file_id
            t_u = time.perf_counter()
            filename = f"{safe_filename(track.display_title)}.{downloaded.ext}"
            audio_input = FSInputFile(downloaded.path, filename=filename)
            thumb_input = FSInputFile(downloaded.cover_path) if downloaded.cover_path else None

            assert self._settings.storage_channel_id is not None
            msg = await bot.send_audio(
                chat_id=self._settings.storage_channel_id,
                audio=audio_input,
                thumbnail=thumb_input,
                title=track.title_with_badge,
                performer=track.artist or None,
                duration=downloaded.duration_s or None,
                disable_notification=True,
            )
            if not msg.audio:
                raise DownloadError("Telegram не вернул объект audio после загрузки")
            upload_ms = (time.perf_counter() - t_u) * 1000

            downloaded.timing.upload_ms = upload_ms
            downloaded.timing.total_ms = (time.perf_counter() - t_start) * 1000

            # 5. Persist file_id in SQLite cache
            cached = await self._db.save_cached(
                track,
                file_id=msg.audio.file_id,
                file_unique_id=msg.audio.file_unique_id,
                yt_video_id=yt_video_id,
            )
            logger.info(
                "[%s] %s | %s", track.key, track.display_title, downloaded.timing.summary()
            )
            return ResolvedAudio(
                track=track,
                cached=cached,
                timing=downloaded.timing,
                storage_message_id=msg.message_id,
            )
        finally:
            if downloaded is not None:
                self._downloader.cleanup_job_dir(downloaded.path)

    async def cleanup_storage_message(self, bot: Bot, message_id: int | None) -> None:
        """Delete the temporary message from STORAGE_CHANNEL_ID after delivery if enabled."""
        if (
            not message_id
            or not self._settings.delete_storage_message
            or not self._settings.storage_channel_id
        ):
            return
        try:
            await bot.delete_message(
                chat_id=self._settings.storage_channel_id,
                message_id=message_id,
            )
            logger.debug(
                "Deleted storage message %s from %s",
                message_id,
                self._settings.storage_channel_id,
            )
        except Exception as exc:
            if "message to delete not found" in str(exc).lower():
                return
            logger.warning(
                "Failed to delete storage message %s from %s: %s",
                message_id,
                self._settings.storage_channel_id,
                exc,
            )

    async def download_direct(
        self, track: TrackInfo, *, user_id: int | None = None
    ) -> DownloadedAudio:
        """Download audio without requiring STORAGE_CHANNEL_ID (used for DM fallback)."""
        wait_s = self._cooldown.try_acquire(user_id)
        if wait_s > 0:
            raise CooldownError(wait_s)
        try:
            t_r = time.perf_counter()
            yt_video_id = await self._search.resolve_yt_video_id(track)
            resolve_ms = (time.perf_counter() - t_r) * 1000
            if not yt_video_id:
                raise DownloadError(f"Не удалось найти аудио для «{track.display_title}»")
            return await self._downloader.download(track, yt_video_id, resolve_ms=resolve_ms)
        except Exception:
            self._cooldown.release(user_id)
            raise
