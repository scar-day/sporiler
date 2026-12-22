from __future__ import annotations

import logging

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from bot.cache.db import TrackCacheDB
from bot.config import Settings
from bot.models import TrackInfo
from bot.services.downloader import DownloadError, FastAudioDownloader
from bot.services.lyrics import LyricsService
from bot.services.pipeline import AudioPipeline
from bot.services.search import MusicSearchService
from bot.utils.formatting import (
    escape_html,
    extract_spotify_url,
    extract_youtube_id,
    format_duration,
    format_lyrics_html,
    format_ms,
    parse_search_flags,
    safe_filename,
)

logger = logging.getLogger(__name__)
router = Router(name="chat")


def _only_inline_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Попробовать Inline",
                    switch_inline_query_current_chat="",
                )
            ]
        ]
    )


class OnlyInlineMiddleware(BaseMiddleware):
    """When BOT_MODE=ONLY_INLINE, answer every DM message/button with a template reply."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        settings: Settings | None = data.get("settings")
        if settings and settings.bot_mode == "ONLY_INLINE":
            if isinstance(event, Message) and event.chat.type == "private":
                await event.answer(
                    "включен INLINE режим",
                    reply_markup=_only_inline_markup(),
                )
                return None
            if isinstance(event, CallbackQuery) and event.data and event.data.startswith(("dl:", "lyrics:", "lrc:")):
                await event.answer("включен INLINE режим", show_alert=True)
                if event.message:
                    await event.message.answer(
                        "включен INLINE режим",
                        reply_markup=_only_inline_markup(),
                    )
                return None
        return await handler(event, data)


router.message.middleware(OnlyInlineMiddleware())
router.callback_query.middleware(OnlyInlineMiddleware())


def _build_tracks_keyboard(
    tracks: list[TrackInfo], cached_keys: set[str], *, prefix: str = "dl"
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for t in tracks[:10]:
        badge = "📝 " if prefix in ("lyrics", "lrc") else ("⚡️ " if t.key in cached_keys else "")
        src = "📺 " if t.source == "youtube" else ""
        dur = f" ({format_duration(t.duration_s)})" if t.duration_s > 0 else ""
        label = f"{badge}{src}{t.display_title}{dur}"
        rows.append([InlineKeyboardButton(text=label[:60], callback_data=f"{prefix}:{t.key}"[:64])])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_track_in_chat(
    bot: Bot,
    chat_id: int,
    user_id: int,
    track: TrackInfo,
    pipeline: AudioPipeline,
    downloader: FastAudioDownloader,
    db: TrackCacheDB,
    settings: Settings,
    status_msg: Message | None = None,
) -> None:
    try:
        # 1. Instant cache hit (works even without STORAGE_CHANNEL_ID)
        cached = await db.get_cached(
            track.key, isrc=track.isrc, yt_video_id=track.yt_video_id, increment_hit=True
        )
        if cached is not None:
            await db.record_history(user_id, cached.track_key)
            await bot.send_audio(
                chat_id=chat_id,
                audio=cached.file_id,
                title=track.title_with_badge,
                performer=track.artist or None,
                duration=cached.duration_s or track.duration_s or None,
            )
        # 2. Shared cache & STORAGE_CHANNEL_ID path
        elif settings.has_storage_channel:
            resolved = await pipeline.resolve_for_inline(bot, track, user_id=user_id)
            await bot.send_audio(
                chat_id=chat_id,
                audio=resolved.cached.file_id,
                title=track.title_with_badge,
                performer=track.artist or None,
                duration=resolved.cached.duration_s or track.duration_s or None,
            )
            await pipeline.cleanup_storage_message(bot, resolved.storage_message_id)
        else:
            # 3. Direct DM fallback (works even without STORAGE_CHANNEL_ID!)
            downloaded = await pipeline.download_direct(track, user_id=user_id)
            try:
                filename = f"{safe_filename(track.display_title)}.{downloaded.ext}"
                thumb = FSInputFile(downloaded.cover_path) if downloaded.cover_path else None
                msg = await bot.send_audio(
                    chat_id=chat_id,
                    audio=FSInputFile(downloaded.path, filename=filename),
                    thumbnail=thumb,
                    title=track.title_with_badge,
                    performer=track.artist or None,
                    duration=downloaded.duration_s or None,
                )
                if msg.audio:
                    await db.save_cached(
                        track,
                        file_id=msg.audio.file_id,
                        file_unique_id=msg.audio.file_unique_id,
                        yt_video_id=downloaded.yt_video_id,
                    )
                    await db.record_history(user_id, track.key)
            finally:
                downloader.cleanup_job_dir(downloaded.path)

        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass
    except DownloadError as exc:
        err_text = f"❌ Не удалось загрузить <b>{escape_html(track.display_title)}</b>\n<i>{escape_html(str(exc))}</i>"
        if status_msg:
            await status_msg.edit_text(err_text, parse_mode="HTML")
        else:
            await bot.send_message(chat_id, err_text, parse_mode="HTML")
    except Exception as exc:
        logger.exception("Failed sending track %s to chat %s: %s", track.key, chat_id, exc)
        err_text = f"❌ Ошибка при отправке <b>{escape_html(track.display_title)}</b>"
        if status_msg:
            await status_msg.edit_text(err_text, parse_mode="HTML")
        else:
            await bot.send_message(chat_id, err_text, parse_mode="HTML")


@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, settings: Settings) -> None:
    me = await bot.me()
    username = me.username or "bot"
    mode_note = (
        "✅ Spotify API подключён"
        if settings.has_spotify_credentials
        else "ℹ️ Режим без ключей Spotify (YouTube Music + iTunes + ссылки Spotify)"
    )
    storage_note = (
        ""
        if settings.has_storage_channel
        else "\n⚠️ <code>STORAGE_CHANNEL_ID</code> не задан - inline-загрузка новых треков требует канал-хранилище."
    )
    text = (
        f"🎧 <b>Sporiler</b> - быстрый поиск и скачивание музыки из Spotify прямо в Telegram.\n\n"
        f"<b>Inline-режим (в любом чате):</b>\n"
        f"Напиши <code>@{username} название трека</code> или вставь ссылку Spotify.\n"
        f"Пустой запрос <code>@{username}</code> мгновенно покажет недавние треки.\n\n"
        f"<b>В личке:</b>\n"
        f"Просто отправь название песни или ссылку на трек/альбом/плейлист Spotify.\n\n"
        f"{mode_note}{storage_note}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔎 Попробовать inline", switch_inline_query_current_chat=""
                )
            ]
        ]
    )
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.message(Command("help"))
async def cmd_help(message: Message, bot: Bot) -> None:
    me = await bot.me()
    username = me.username or "bot"
    await message.answer(
        f"<b>Команды:</b>\n"
        f"/start - приветствие и статус\n"
        f"/history - твои последние скачанные треки\n"
        f"/stats - статистика кэша\n\n"
        f"<b>Inline:</b> <code>@{username} исполнитель - трек</code>\n"
        f"<b>Поиск по YouTube:</b> <code>@{username} --youtube запрос</code> (или <code>--yt</code>)\n"
        f"<b>Текст песни:</b> <code>@{username} --lyrics трек</code> (отдаёт с таймлайном LRC, если есть)\n"
        f"<b>Ссылки:</b> Spotify (<code>track</code>, <code>album</code>, <code>playlist</code>) и YouTube.",
        parse_mode="HTML",
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message, db: TrackCacheDB) -> None:
    stats = await db.get_stats()
    await message.answer(
        f"📊 <b>Статистика кэша</b>\n"
        f"Треков в кэше: <b>{stats['total_tracks']}</b>\n"
        f"Всего отправок: <b>{stats['total_plays']}</b>\n"
        f"Пользователей: <b>{stats['total_users']}</b>",
        parse_mode="HTML",
    )


@router.message(Command("history"))
async def cmd_history(message: Message, db: TrackCacheDB) -> None:
    if not message.from_user:
        return
    recent = await db.get_user_recent(message.from_user.id, limit=10)
    if not recent:
        await message.answer("История пока пустая - найди первый трек!")
        return
    rows = [
        [
            InlineKeyboardButton(
                text=f"⚡️ {r.artist} - {r.title}"[:60],
                callback_data=f"dl:{r.track_key}"[:64],
            )
        ]
        for r in recent
    ]
    await message.answer(
        "🕒 <b>Твои недавние треки</b> (отправляются мгновенно):",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.message(F.chat.type == "private", F.text & ~F.text.startswith("/"))
async def handle_text_search(
    message: Message,
    bot: Bot,
    search: MusicSearchService,
    pipeline: AudioPipeline,
    downloader: FastAudioDownloader,
    db: TrackCacheDB,
    settings: Settings,
) -> None:
    if not message.text or not message.from_user:
        return
    query, mode = parse_search_flags(message.text)
    if mode in ("youtube", "lyrics", "lrc") and not query:
        await message.answer(
            f"Допиши запрос после <code>--{mode}</code>",
            parse_mode="HTML",
        )
        return

    sp = extract_spotify_url(query)

    # Single Spotify track link -> download immediately!
    if sp and sp[0] == "track":
        status = await message.answer("⏳ Загружаю трек из Spotify...")
        track = await search.get_spotify_track(sp[1])
        if not track:
            await status.edit_text("❌ Не удалось получить информацию о треке по этой ссылке.")
            return
        await db.save_track_meta_batch([track])
        await _send_track_in_chat(
            bot,
            message.chat.id,
            message.from_user.id,
            track,
            pipeline,
            downloader,
            db,
            settings,
            status_msg=status,
        )
        return

    # Single YouTube URL -> download immediately!
    yt_id = extract_youtube_id(query)
    if yt_id:
        status = await message.answer("⏳ Загружаю аудио с YouTube...")
        track = await search.get_youtube_track(yt_id)
        if not track:
            await status.edit_text("❌ Не удалось получить данные видео.")
            return
        await db.save_track_meta_batch([track])
        await _send_track_in_chat(
            bot,
            message.chat.id,
            message.from_user.id,
            track,
            pipeline,
            downloader,
            db,
            settings,
            status_msg=status,
        )
        return

    tracks = await search.search(query, limit=settings.inline_results_limit, mode=mode)
    if not tracks:
        await message.answer("Ничего не нашёл 😔 Попробуй уточнить исполнителя или название.")
        return

    await db.save_track_meta_batch(tracks)
    cached_keys = await db.get_cached_keys([t.key for t in tracks])

    if sp and sp[0] in ("album", "playlist"):
        header = f"🎵 Треки из Spotify ({len(tracks)}):"
    elif mode == "youtube":
        header = f"📺 Результаты с YouTube ({len(tracks)}):"
    elif mode in ("lyrics", "lrc"):
        header = f"📝 Выбери трек для текста ({len(tracks)}):"
    else:
        header = f"🔎 Нашёл {len(tracks)} треков (⚡️ - уже в кэше):"
    cb_prefix = mode if mode in ("lyrics", "lrc") else "dl"
    await message.answer(
        header,
        reply_markup=_build_tracks_keyboard(tracks, cached_keys, prefix=cb_prefix),
    )


@router.callback_query(F.data.startswith(("lyrics:", "lrc:")))
async def handle_dm_lyrics_callback(
    callback: CallbackQuery,
    pipeline: AudioPipeline,
    lyrics: LyricsService,
) -> None:
    if not callback.data or not callback.message:
        await callback.answer()
        return
    prefix, track_key = callback.data.split(":", 1)
    track = await pipeline.get_track_info(track_key)
    if not track:
        await callback.answer("Трек устарел, повтори поиск", show_alert=True)
        return
    await callback.answer("📝 Ищу текст...")
    res = await lyrics.fetch(track)
    if not res or not res.has_any:
        await callback.message.answer(f"😔 Текст для <b>{escape_html(track.display_title)}</b> не найден.", parse_mode="HTML")
        return
    has_synced = bool(res.synced)
    body = res.synced if has_synced else res.plain
    if (prefix == "lrc" and has_synced) or len(body) > 3800:
        ext = "lrc" if has_synced else "txt"
        fname = f"{safe_filename(track.display_title)}.{ext}"
        await callback.message.answer_document(
            document=BufferedInputFile(body.encode("utf-8"), filename=fname),
            caption=f"📝 {track.display_title}",
        )
        return
    await callback.message.answer(
        format_lyrics_html(track.display_title, body, synced=has_synced),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("dl:"))
async def handle_dm_download_callback(
    callback: CallbackQuery,
    bot: Bot,
    pipeline: AudioPipeline,
    downloader: FastAudioDownloader,
    db: TrackCacheDB,
    settings: Settings,
) -> None:
    if not callback.data or not callback.message:
        await callback.answer()
        return
    track_key = callback.data.split(":", 1)[1]
    track = await pipeline.get_track_info(track_key)
    if not track:
        await callback.answer("Трек устарел, повтори поиск", show_alert=True)
        return

    cached = await db.get_cached(track.key)
    await callback.answer("⚡️ Отправляю из кэша" if cached else "⏳ Загружаю трек...")

    status = (
        None
        if cached
        else await callback.message.answer(
            f"⏳ Загружаю <b>{escape_html(track.display_title)}</b>...",
            parse_mode="HTML",
        )
    )
    await _send_track_in_chat(
        bot,
        callback.message.chat.id,
        callback.from_user.id,
        track,
        pipeline,
        downloader,
        db,
        settings,
        status_msg=status,
    )
