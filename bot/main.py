from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from bot.cache.db import TrackCacheDB
from bot.config import Settings
from bot.handlers import chat, inline
from bot.services.downloader import FastAudioDownloader
from bot.services.http_server import AudioHTTPServer
from bot.services.lyrics import LyricsService
from bot.services.pipeline import AudioPipeline
from bot.services.search import MusicSearchService


def _setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # Keep noisy HTTP libraries calm
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run() -> None:
    settings = Settings()  # type: ignore[call-arg]
    settings.ensure_dirs()
    _setup_logging(settings.log_level)
    logger = logging.getLogger("sporiler")

    db = TrackCacheDB(settings.db_path)
    search = MusicSearchService(settings)

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(inline.router)
    dp.include_router(chat.router)

    await db.connect()
    await search.start()

    lyrics = LyricsService(search.http, search.ytmusic, search.executor)
    downloader = FastAudioDownloader(settings, search, lyrics=lyrics)
    pipeline = AudioPipeline(settings, db, search, downloader)
    http_server: AudioHTTPServer | None = None

    try:
        me = await bot.get_me()
        logger.info("==================================================")
        logger.info("Sporiler bot started: @%s (id=%s)", me.username, me.id)
        logger.info(
            "Bot mode: %s | Audio mode: %s | Workers: %d | Cooldown: %ds",
            settings.bot_mode,
            settings.audio_format,
            settings.download_workers,
            settings.download_cooldown_sec,
        )
        logger.info(
            "Spotify API: %s",
            "enabled" if settings.has_spotify_credentials else "fallback (YTMusic + iTunes)",
        )
        if settings.has_storage_channel:
            logger.info(
                "Storage channel: %s (auto-delete=%s)",
                settings.storage_channel_id,
                settings.delete_storage_message,
            )
        else:
            logger.warning(
                "STORAGE_CHANNEL_ID is NOT set! Private DM downloads work, "
                "but inline downloads of uncached tracks require a private storage channel or PUBLIC_BASE_URL."
            )
        if settings.has_public_url:
            http_server = AudioHTTPServer(settings, bot, db, pipeline, downloader)
            await http_server.start()
        logger.info("==================================================")

        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(
            bot,
            settings=settings,
            db=db,
            search=search,
            lyrics=lyrics,
            downloader=downloader,
            pipeline=pipeline,
            http_server=http_server,
            allowed_updates=dp.resolve_used_update_types(),
        )
    finally:
        logger.info("Shutting down Sporiler...")
        if http_server is not None:
            await http_server.close()
        await search.close()
        downloader.close()
        await db.close()
        await bot.session.close()


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
