from __future__ import annotations

import asyncio
import logging
import shutil
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yt_dlp

from bot.config import Settings
from bot.models import DownloadedAudio, DownloadTiming, TrackInfo
from bot.services.lyrics import LyricsService
from bot.services.search import MusicSearchService
from bot.utils.formatting import safe_filename
from bot.utils.tagging import embed_audio_tags

logger = logging.getLogger(__name__)


class DownloadError(RuntimeError):
    """Raised when downloading or converting audio fails."""


class FastAudioDownloader:
    """In-process yt-dlp audio downloader tuned for sub-5s downloads (no transcode fast path)."""

    def __init__(
        self,
        settings: Settings,
        search: MusicSearchService,
        lyrics: LyricsService | None = None,
    ) -> None:
        self._settings = settings
        self._search = search
        self._lyrics = lyrics
        self._executor = ThreadPoolExecutor(
            max_workers=settings.download_workers, thread_name_prefix="ytdlp-dl"
        )
        self._has_ffmpeg = shutil.which("ffmpeg") is not None

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _build_ydl_opts(self, out_tmpl: str, cookiefile_path: Path | None = None) -> dict[str, Any]:
        if self._settings.audio_format == "mp3":
            fmt = "bestaudio/best"
            postprocessors: list[dict[str, Any]] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
        else:
            # Fast path: grab native AAC inside M4A so Telegram plays it with ZERO transcoding!
            fmt = "bestaudio[ext=m4a][acodec^=mp4a]/bestaudio[ext=m4a]/bestaudio"
            postprocessors = []

        opts: dict[str, Any] = {
            "format": fmt,
            "outtmpl": out_tmpl,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "nopart": True,
            "concurrent_fragment_downloads": 4,
            "http_chunk_size": 10 * 1024 * 1024,
            "socket_timeout": 8,
            "retries": 2,
            "fragment_retries": 2,
            "max_filesize": self._settings.max_file_size_bytes,
            "postprocessors": postprocessors,
            # Slightly faster extraction by skipping unused metadata/subtitles
            "writesubtitles": False,
            "writeautomaticsub": False,
            "writethumbnail": False,
            "geo_bypass": True,
        }
        if cookiefile_path and cookiefile_path.exists():
            opts["cookiefile"] = str(cookiefile_path)
        if self._settings.proxy_url:
            opts["proxy"] = self._settings.proxy_url
        return opts

    def _download_sync(
        self, yt_video_id: str, job_dir: Path, base_name: str
    ) -> tuple[Path, str, int, bool]:
        """Download audio synchronously inside a worker thread.

        Returns (file_path, ext, duration_s, transcoded).
        """
        url = f"https://www.youtube.com/watch?v={yt_video_id}"
        out_tmpl = str(job_dir / f"{base_name}.%(ext)s")
        # Pass a per-job copy so yt-dlp never overwrites or corrupts the user's original cookies.txt
        cookie_copy: Path | None = None
        if self._settings.ytdlp_cookies_file and self._settings.ytdlp_cookies_file.exists():
            cookie_copy = job_dir / "cookies.txt"
            shutil.copyfile(self._settings.ytdlp_cookies_file, cookie_copy)
        opts = self._build_ydl_opts(out_tmpl, cookiefile_path=cookie_copy)

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise DownloadError("yt-dlp returned empty info")
            duration_s = int(info.get("duration") or 0)

        # Find the downloaded audio file inside job_dir
        candidates = [
            p
            for p in job_dir.iterdir()
            if p.is_file() and p.name != "cookies.txt" and p.name.startswith(base_name)
        ]
        if not candidates:
            raise DownloadError("Downloaded file not found on disk")

        audio_path = max(candidates, key=lambda p: p.stat().st_size)
        ext = audio_path.suffix.lstrip(".").lower()
        transcoded = self._settings.audio_format == "mp3" and ext == "mp3"

        # If Telegram-unfriendly container (e.g. webm/opus), return a flag so async layer can transcode
        return audio_path, ext, duration_s, transcoded

    async def _ensure_telegram_compatible(self, audio_path: Path, ext: str) -> tuple[Path, str, bool]:
        """Convert webm/opus to M4A AAC asynchronously if needed (fast 192k AAC)."""
        if ext in ("m4a", "mp3"):
            return audio_path, ext, False
        if not self._has_ffmpeg:
            raise DownloadError(f"Unsupported container '.{ext}' and ffmpeg is not installed")

        target_path = audio_path.with_suffix(".m4a")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(audio_path),
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(target_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not target_path.exists():
            msg = stderr.decode(errors="ignore").strip()
            raise DownloadError(f"ffmpeg conversion failed: {msg or proc.returncode}")

        try:
            audio_path.unlink(missing_ok=True)
        except OSError:
            pass
        return target_path, "m4a", True

    async def download(
        self,
        track: TrackInfo,
        yt_video_id: str,
        *,
        resolve_ms: float = 0.0,
    ) -> DownloadedAudio:
        """Download audio and cover art in parallel."""
        job_id = uuid.uuid4().hex[:12]
        job_dir = self._settings.temp_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        base_name = safe_filename(f"{track.artist} - {track.title}")

        timing = DownloadTiming(resolve_ms=resolve_ms)
        loop = asyncio.get_running_loop()

        async def _fetch_cover() -> Path | None:
            if not track.cover_url:
                return None
            t_c = time.perf_counter()
            data = await self._search.download_bytes(track.cover_url, timeout_sec=4.0)
            timing.cover_ms = (time.perf_counter() - t_c) * 1000
            if not data:
                return None
            cover_path = job_dir / "cover.jpg"
            cover_path.write_bytes(data)
            return cover_path

        async def _fetch_audio() -> tuple[Path, str, int, bool]:
            t_d = time.perf_counter()
            try:
                audio_path, ext, dur, transcoded = await asyncio.wait_for(
                    loop.run_in_executor(
                        self._executor, self._download_sync, yt_video_id, job_dir, base_name
                    ),
                    timeout=float(self._settings.download_timeout_sec),
                )
            except asyncio.TimeoutError as exc:
                raise DownloadError(
                    f"Download timed out after {self._settings.download_timeout_sec}s"
                ) from exc
            except Exception as exc:
                msg = str(exc)
                if "Sign in to confirm" in msg or "not a bot" in msg:
                    raise DownloadError(
                        "YouTube требует подтверждения. Укажи YTDLP_COOKIES_FILE "
                        "(или PROXY_URL) в .env и перезапусти бота."
                    ) from exc
                raise DownloadError(f"Audio download failed: {msg}") from exc

            if ext not in ("m4a", "mp3"):
                audio_path, ext, was_transcoded = await self._ensure_telegram_compatible(
                    audio_path, ext
                )
                transcoded = transcoded or was_transcoded

            timing.download_ms = (time.perf_counter() - t_d) * 1000
            return audio_path, ext, dur, transcoded

        async def _fetch_lyrics() -> str | None:
            if self._lyrics is None:
                return None
            res = await self._lyrics.fetch(track, timeout_sec=3.0)
            if not res:
                return None
            # Prefer synced LRC timeline when available, fallback to plain lyrics
            return res.synced or res.plain or None

        try:
            (audio_path, ext, dl_duration_s, transcoded), cover_path, lyrics_text = (
                await asyncio.gather(_fetch_audio(), _fetch_cover(), _fetch_lyrics())
            )
            file_size = audio_path.stat().st_size
            if file_size > self._settings.max_file_size_bytes:
                raise DownloadError(
                    f"File too large for Telegram ({file_size / 1024 / 1024:.1f} MB)"
                )
            # Bake rich metadata (title, artist, album, year, genre, explicit rtng=1, cover, lyrics)
            await loop.run_in_executor(
                self._executor,
                embed_audio_tags,
                audio_path,
                ext,
                track,
                cover_path,
                lyrics_text,
            )
            timing.transcoded = transcoded
            timing.file_size_bytes = file_size
            return DownloadedAudio(
                path=audio_path,
                cover_path=cover_path,
                ext=ext,
                duration_s=track.duration_s or dl_duration_s,
                yt_video_id=yt_video_id,
                timing=timing,
            )
        except Exception:
            self.cleanup_job_dir(job_dir)
            raise

    @staticmethod
    def cleanup_job_dir(path: Path) -> None:
        target = path if path.is_dir() else path.parent
        shutil.rmtree(target, ignore_errors=True)
