from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
from dataclasses import dataclass
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web
from aiogram import Bot
from aiogram.types import FSInputFile

from bot.cache.db import TrackCacheDB
from bot.config import Settings
from bot.models import DownloadedAudio, TrackInfo
from bot.services.downloader import DownloadError, FastAudioDownloader
from bot.services.pipeline import AudioPipeline
from bot.utils.formatting import safe_filename
from bot.utils.tagging import embed_audio_tags

logger = logging.getLogger(__name__)

# Keep finished temp files briefly so Telegram HEAD/range/retry requests hit local disk
_TEMP_RETENTION_SEC = 45.0
# Avoid audio_url for tracks likely exceeding Telegram's 20 MB URL fetch limit / ~15s timeout
AUDIO_URL_MAX_DURATION_SEC = 600


def encode_track_token(track_key: str) -> str:
    return base64.urlsafe_b64encode(track_key.encode("utf-8")).decode("ascii").rstrip("=")


def decode_track_token(token: str) -> str | None:
    try:
        padded = token + "=" * (-len(token) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception:
        return None


def sign_track_key(track_key: str, secret: bytes) -> str:
    digest = hmac.new(secret, track_key.encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:16]


def verify_track_key(track_key: str, sig: str, secret: bytes) -> bool:
    if not sig:
        return False
    expected = sign_track_key(track_key, secret)
    return hmac.compare_digest(expected, sig)


def build_audio_url(base_url: str, track_key: str, secret: bytes, *, ext: str = "m4a") -> str:
    token = encode_track_token(track_key)
    sig = sign_track_key(track_key, secret)
    return f"{base_url.rstrip('/')}/audio/{token}.{ext}?sig={sig}"


@dataclass(slots=True)
class _PreparedFile:
    path: Path
    ext: str
    content_type: str
    cleanup_dir: Path
    size: int


class AudioHTTPServer:
    """Lightweight aiohttp server serving signed audio_url streams for InlineQueryResultAudio."""

    def __init__(
        self,
        settings: Settings,
        bot: Bot,
        db: TrackCacheDB,
        pipeline: AudioPipeline,
        downloader: FastAudioDownloader,
    ) -> None:
        self._settings = settings
        self._bot = bot
        self._db = db
        self._pipeline = pipeline
        self._downloader = downloader
        self._runner: web.AppRunner | None = None
        self._inflight: dict[str, asyncio.Task[_PreparedFile]] = {}
        self._warm_files: dict[str, _PreparedFile] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._public_base_url: str | None = settings.public_base_url
        self._tunnel_poll_task: asyncio.Task[None] | None = None

    @property
    def public_base_url(self) -> str | None:
        return self._public_base_url

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/audio/{filename}", self._handle_audio)
        return app

    async def start(self) -> None:
        app = self.build_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, host=self._settings.http_host, port=self._settings.http_port)
        await site.start()
        self._runner = runner
        if self._settings.public_base_url:
            logger.info(
                "Audio HTTP server listening on http://%s:%d (public=%s)",
                self._settings.http_host,
                self._settings.http_port,
                self._settings.public_base_url,
            )
        elif self._settings.cloudflared_metrics_url:
            logger.info(
                "Audio HTTP server listening on http://%s:%d (auto-discovering Quick Tunnel from %s/quicktunnel)",
                self._settings.http_host,
                self._settings.http_port,
                self._settings.cloudflared_metrics_url,
            )
            await self.refresh_quick_tunnel_url()
            self._tunnel_poll_task = asyncio.create_task(self._poll_quick_tunnel())

    async def close(self) -> None:
        if self._tunnel_poll_task is not None:
            self._tunnel_poll_task.cancel()
            self._tunnel_poll_task = None
        for task in list(self._bg_tasks):
            task.cancel()
        self._bg_tasks.clear()
        for prepared in list(self._warm_files.values()):
            self._downloader.cleanup_job_dir(prepared.cleanup_dir)
        self._warm_files.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def refresh_quick_tunnel_url(self) -> str | None:
        """Query cloudflared's /quicktunnel metrics endpoint and update public_base_url."""
        base = self._settings.cloudflared_metrics_url
        if not base:
            return self._public_base_url
        url = f"{base}/quicktunnel"
        try:
            async with ClientSession(timeout=ClientTimeout(total=3.0)) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return self._public_base_url
                    data = await resp.json()
            hostname = str(data.get("hostname") or "").strip().rstrip("/")
            if hostname:
                new_url = hostname if hostname.startswith("http") else f"https://{hostname}"
                if new_url != self._public_base_url:
                    self._public_base_url = new_url
                    logger.info("Cloudflare Quick Tunnel active: %s", new_url)
                return self._public_base_url
        except Exception as exc:
            logger.debug("Quick Tunnel poll failed (%s): %s", url, exc)
        return self._public_base_url

    async def _poll_quick_tunnel(self) -> None:
        while True:
            # Poll fast until first URL arrives, then every 15s to catch cloudflared restarts
            interval = 2.0 if not self._public_base_url else 15.0
            await asyncio.sleep(interval)
            await self.refresh_quick_tunnel_url()

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def _handle_audio(self, request: web.Request) -> web.StreamResponse:
        filename = request.match_info.get("filename", "")
        token = filename.rsplit(".", 1)[0] if "." in filename else filename
        track_key = decode_track_token(token)
        sig = request.query.get("sig", "")
        if not track_key or not verify_track_key(track_key, sig, self._settings.signing_secret):
            raise web.HTTPForbidden(text="Invalid signature")

        track = await self._pipeline.get_track_info(track_key)
        if track is None:
            raise web.HTTPNotFound(text="Track not found")

        try:
            prepared = await self._get_or_prepare(track)
        except DownloadError as exc:
            logger.warning("audio_url download failed for %s: %s", track_key, exc)
            raise web.HTTPBadGateway(text=str(exc)) from exc
        except Exception as exc:
            logger.exception("Unexpected error in audio_url for %s: %s", track_key, exc)
            raise web.HTTPInternalServerError(text="Internal error") from exc

        # Omit filename in Content-Disposition: Telegram prefers filename over ID3/inline
        # title/performer for non-standard audio_url responses (showing "Artist - Title.m4a").
        headers = {
            "Content-Type": prepared.content_type,
            "Content-Length": str(prepared.size),
            "Content-Disposition": "inline",
            "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=300",
        }
        if request.method == "HEAD":
            return web.Response(status=200, headers=headers)

        return web.FileResponse(path=prepared.path, headers=headers)

    async def _get_or_prepare(self, track: TrackInfo) -> _PreparedFile:
        warm = self._warm_files.get(track.key)
        if warm is not None and warm.path.exists():
            return warm

        existing = self._inflight.get(track.key)
        if existing is not None:
            return await asyncio.shield(existing)

        task = asyncio.create_task(self._prepare_file(track))
        self._inflight[track.key] = task
        try:
            return await task
        finally:
            self._inflight.pop(track.key, None)

    async def _prepare_file(self, track: TrackInfo) -> _PreparedFile:
        # 1. If already cached in Telegram, fetch directly via Bot API (fast, no re-download)
        cached = await self._db.get_cached(
            track.key, isrc=track.isrc, yt_video_id=track.yt_video_id, increment_hit=True
        )
        if cached is not None:
            try:
                tg_file = await self._bot.get_file(cached.file_id)
                if tg_file.file_path:
                    ext = Path(tg_file.file_path).suffix.lstrip(".").lower() or "m4a"
                    job_dir = self._settings.temp_dir / f"http_{encode_track_token(track.key)[:12]}"
                    job_dir.mkdir(parents=True, exist_ok=True)
                    dest = job_dir / f"audio.{ext}"
                    await self._bot.download_file(tg_file.file_path, destination=dest)
                    return self._register_warm(track.key, dest, ext, job_dir)
            except Exception as exc:
                logger.warning("Failed fetching cached file_id for %s: %s", track.key, exc)

        # 2. Download fresh audio (no cooldown check here: Telegram fetches anonymously!)
        downloaded = await self._pipeline.download_direct(track, user_id=None)
        # Telegram's InlineQueryResultAudio spec expects MP3 so it reliably renders
        # ID3 title, performer, duration, and embedded cover art.
        if downloaded.ext != "mp3":
            mp3_path = await self._transcode_to_mp3(downloaded, track)
            if mp3_path is not None:
                downloaded.path = mp3_path
                downloaded.ext = "mp3"

        prepared = self._register_warm(
            track.key, downloaded.path, downloaded.ext, downloaded.path.parent
        )

        # 3. Upload to STORAGE_CHANNEL_ID in background so future searches use CachedAudio (< 0.2s)
        if self._settings.has_storage_channel:
            bg = asyncio.create_task(self._cache_to_storage(track, downloaded))
            self._bg_tasks.add(bg)
            bg.add_done_callback(self._bg_tasks.discard)

        return prepared

    async def _transcode_to_mp3(self, downloaded: DownloadedAudio, track: TrackInfo) -> Path | None:
        mp3_path = downloaded.path.with_suffix(".mp3")
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(downloaded.path),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "192k",
                "-id3v2_version",
                "3",
                str(mp3_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0 or not mp3_path.exists():
                logger.warning(
                    "MP3 transcode for audio_url failed (%s): %s",
                    track.key,
                    stderr.decode(errors="ignore").strip(),
                )
                return None
            # Re-embed rich ID3v2.3 tags (with explicit badge in TIT2 + cover art)
            # Copy existing lyrics from the downloaded m4a if present
            lyrics_text: str | None = None
            try:
                from mutagen.mp4 import MP4

                src_mp4 = MP4(str(downloaded.path))
                lyr = src_mp4.get("\xa9lyr")
                if lyr:
                    lyrics_text = str(lyr[0])
            except Exception:
                pass
            embed_audio_tags(
                mp3_path,
                "mp3",
                track,
                downloaded.cover_path,
                lyrics_text,
                title_override=track.title_with_badge,
            )
            downloaded.path.unlink(missing_ok=True)
            return mp3_path
        except Exception as exc:
            logger.warning("MP3 transcode error for %s: %s", track.key, exc)
            return None

    def _register_warm(
        self, track_key: str, path: Path, ext: str, cleanup_dir: Path
    ) -> _PreparedFile:
        content_type = "audio/mpeg" if ext == "mp3" else "audio/mp4"
        prepared = _PreparedFile(
            path=path,
            ext=ext,
            content_type=content_type,
            cleanup_dir=cleanup_dir,
            size=path.stat().st_size,
        )
        self._warm_files[track_key] = prepared

        async def _expire() -> None:
            await asyncio.sleep(_TEMP_RETENTION_SEC)
            current = self._warm_files.get(track_key)
            if current is prepared:
                self._warm_files.pop(track_key, None)
                self._downloader.cleanup_job_dir(prepared.cleanup_dir)

        task = asyncio.create_task(_expire())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return prepared

    async def _cache_to_storage(self, track: TrackInfo, downloaded: DownloadedAudio) -> None:
        try:
            assert self._settings.storage_channel_id is not None
            if not downloaded.path.exists():
                return
            filename = f"{safe_filename(track.display_title)}.{downloaded.ext}"
            thumb = (
                FSInputFile(downloaded.cover_path)
                if downloaded.cover_path and downloaded.cover_path.exists()
                else None
            )
            msg = await self._bot.send_audio(
                chat_id=self._settings.storage_channel_id,
                audio=FSInputFile(downloaded.path, filename=filename),
                thumbnail=thumb,
                title=track.title_with_badge,
                performer=track.artist or None,
                duration=downloaded.duration_s or None,
                disable_notification=True,
            )
            if msg.audio:
                await self._db.save_cached(
                    track,
                    file_id=msg.audio.file_id,
                    file_unique_id=msg.audio.file_unique_id,
                    yt_video_id=downloaded.yt_video_id,
                )
                logger.info("[http-cache] %s cached to Telegram file_id", track.key)
                await self._pipeline.cleanup_storage_message(bot=self._bot, message_id=msg.message_id)
        except Exception as exc:
            logger.debug("Background storage caching failed for %s: %s", track.key, exc)
