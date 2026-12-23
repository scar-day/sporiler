from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultAudio,
    InlineQueryResultCachedAudio,
    InputMediaAudio,
    InputTextMessageContent,
    Message,
)

from bot.cache.db import TrackCacheDB
from bot.config import Settings
from bot.models import TrackInfo
from bot.services.downloader import DownloadError
from bot.services.http_server import AUDIO_URL_MAX_DURATION_SEC, AudioHTTPServer, build_audio_url
from bot.services.lyrics import LyricsService
from bot.services.pipeline import AudioPipeline, CooldownError
from bot.services.search import MusicSearchService
from bot.utils.formatting import (
    escape_html,
    format_duration,
    format_lyrics_html,
    parse_search_flags,
)

logger = logging.getLogger(__name__)
router = Router(name="inline")


def _loading_markup(result_id: str) -> InlineKeyboardMarkup:
    # Required by Telegram so chosen_inline_result includes inline_message_id.
    # Also acts as a 1-tap fallback trigger in channels where Telegram suppresses chosen_inline_result!
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏳ Загрузка...", callback_data=f"in:{result_id}"[:64])]
        ]
    )


def _retry_markup(track_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Повторить", callback_data=f"retry:{track_key}")]
        ]
    )


def _build_inline_description(
    track: TrackInfo, is_cached: bool, *, lyrics_mode: bool = False
) -> str:
    prefix = ""
    if lyrics_mode:
        prefix += "📝 "
    elif is_cached:
        prefix += "⚡️ "
    if track.source == "youtube":
        prefix += "📺 "
    parts: list[str] = []
    if track.artist:
        parts.append(track.artist)
    if track.duration_s > 0:
        parts.append(format_duration(track.duration_s))
    if track.year:
        parts.append(track.year)
    if track.album:
        parts.append(track.album)
    if track.genre:
        parts.append(track.genre)
    if track.views:
        parts.append(f"👁 {track.views}")
    return f"{prefix}{' · '.join(parts)}"[:200]


@router.inline_query()
async def handle_inline_query(
    query: InlineQuery,
    bot: Bot,
    db: TrackCacheDB,
    search: MusicSearchService,
    settings: Settings,
    http_server: AudioHTTPServer | None = None,
) -> None:
    if settings.bot_mode == "ONLY_MESSAGE":
        msg = "Включен режим INLINE, я работаю только в ЛС."
        await query.answer(
            results=[
                InlineQueryResultArticle(
                    id="only_message",
                    title=msg,
                    description="Нажми, чтобы написать боту в личные сообщения",
                    input_message_content=InputTextMessageContent(message_text=msg),
                )
            ],
            cache_time=5,
            is_personal=False,
        )
        return

    raw_text = query.query.strip()

    # 1. Empty query -> instant recent & popular cached tracks (pure CachedAudio!)
    if not raw_text:
        recent = await db.get_user_recent(query.from_user.id, limit=settings.inline_results_limit)
        seen = {t.track_key for t in recent}
        if len(recent) < settings.inline_results_limit:
            popular = await db.get_popular(limit=settings.inline_results_limit)
            for item in popular:
                if item.track_key not in seen:
                    recent.append(item)
                    seen.add(item.track_key)
                if len(recent) >= settings.inline_results_limit:
                    break

        results = [
            InlineQueryResultCachedAudio(
                id=f"c:{item.track_key}"[:64],
                audio_file_id=item.file_id,
            )
            for item in recent
        ]
        await query.answer(
            results=results,
            cache_time=5,
            is_personal=True,
            button=None,
        )
        return

    # 2. Parse optional mode flags (--youtube/--yt, --lyrics/--txt, --lrc)
    search_query, mode = parse_search_flags(raw_text)
    if mode in ("youtube", "lyrics", "lrc") and not search_query:
        me = await bot.me()
        username = me.username or "your_bot"
        flag_name = f"--{mode}"
        await query.answer(
            results=[
                InlineQueryResultArticle(
                    id="yt_hint",
                    title="Поиск по YouTube" if mode == "youtube" else "Поиск текста песни",
                    description=f"Допиши запрос после {flag_name}",
                    input_message_content=InputTextMessageContent(
                        message_text=f"Используй: <code>@{username} {flag_name} запрос</code>",
                        parse_mode="HTML",
                    ),
                )
            ],
            cache_time=10,
            is_personal=False,
        )
        return

    # 3. Search query (or Spotify / YouTube URL)
    is_lyrics_mode = mode in ("lyrics", "lrc")
    tracks = await search.search(search_query, limit=settings.inline_results_limit, mode=mode)
    if not tracks:
        src_label = "YouTube" if mode == "youtube" else "каталогу"
        await query.answer(
            results=[
                InlineQueryResultArticle(
                    id="empty",
                    title="Ничего не найдено",
                    description=f"По {src_label} «{search_query[:40]}» ничего не нашлось",
                    input_message_content=InputTextMessageContent(
                        message_text=f"Ничего не найдено по запросу «{escape_html(search_query)}»."
                    ),
                )
            ],
            cache_time=10,
            is_personal=False,
        )
        return

    # Persist metadata so chosen_inline_result survives cache eviction / restarts
    await db.save_track_meta_batch(tracks)

    # Check which tracks are already cached in Telegram
    cached_keys = set() if is_lyrics_mode else await db.get_cached_keys([t.key for t in tracks])

    # Return native CachedAudio directly for cached tracks (zero placeholder, instant send).
    # For uncached tracks when PUBLIC_BASE_URL is configured (and track <= 10 min so it fits
    # Telegram's 20 MB / ~15s audio_url fetch limits), return InlineQueryResultAudio so it works
    # automatically in ANY channel, group, or DM with zero buttons and zero admin rights.
    # Otherwise fall back to InlineQueryResultArticle (chosen_inline_result / channel_post / button).
    audio_ext = "mp3" if settings.audio_format == "mp3" else "m4a"
    public_url = (
        http_server.public_base_url if http_server is not None else settings.public_base_url
    )
    results: list[
        InlineQueryResultArticle | InlineQueryResultAudio | InlineQueryResultCachedAudio
    ] = []
    for t in tracks:
        is_cached = t.key in cached_keys
        if not is_lyrics_mode and is_cached:
            cached = await db.get_cached(t.key)
            if cached:
                results.append(
                    InlineQueryResultCachedAudio(
                        id=f"c:{t.key}"[:64],
                        audio_file_id=cached.file_id,
                    )
                )
                continue

        if (
            not is_lyrics_mode
            and public_url
            and (t.duration_s == 0 or t.duration_s <= AUDIO_URL_MAX_DURATION_SEC)
        ):
            results.append(
                InlineQueryResultAudio(
                    id=f"u:{t.key}"[:64],
                    audio_url=build_audio_url(
                        public_url,
                        t.key,
                        settings.signing_secret,
                        ext=audio_ext,
                    ),
                    title=t.title_with_badge[:128],
                    performer=(t.artist[:128] or None),
                    audio_duration=t.duration_s or None,
                )
            )
            continue

        description = _build_inline_description(t, is_cached=False, lyrics_mode=is_lyrics_mode)
        if is_lyrics_mode:
            result_id = f"{mode}:{t.key}"[:64]
            loading_text = f"📝 Ищу текст <b>{escape_html(t.display_title)}</b>..."
        else:
            result_id = t.key[:64]
            loading_text = f"⏳ Загружаю <b>{escape_html(t.display_title)}</b>..."
        results.append(
            InlineQueryResultArticle(
                id=result_id,
                title=t.title_with_badge[:128],
                description=description,
                thumbnail_url=t.cover_url,
                input_message_content=InputTextMessageContent(
                    message_text=loading_text,
                    parse_mode="HTML",
                ),
                reply_markup=_loading_markup(result_id),
            )
        )

    await query.answer(results=results, cache_time=5, is_personal=True)


async def _fulfill_inline_message(
    bot: Bot,
    inline_message_id: str | None,
    track_key: str,
    user_id: int | None,
    pipeline: AudioPipeline,
    settings: Settings,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
) -> None:
    target_kwargs: dict[str, object] = (
        {"inline_message_id": inline_message_id}
        if inline_message_id
        else {"chat_id": chat_id, "message_id": message_id}
    )
    track = await pipeline.get_track_info(track_key)
    if track is None:
        await _safe_edit_text(
            bot,
            inline_message_id,
            "⚠️ Не удалось найти данные трека. Попробуй выполнить поиск ещё раз.",
            chat_id=chat_id,
            message_id=message_id,
        )
        return

    try:
        resolved = await pipeline.resolve_for_inline(bot, track, user_id=user_id)
        media = InputMediaAudio(
            media=resolved.cached.file_id,
            title=track.title_with_badge,
            performer=track.artist or None,
            duration=resolved.cached.duration_s or track.duration_s or None,
        )
        await bot.edit_message_media(media=media, **target_kwargs)  # type: ignore[arg-type]
        await pipeline.cleanup_storage_message(bot, resolved.storage_message_id)
    except CooldownError as exc:
        await _safe_edit_text(
            bot,
            inline_message_id,
            f"⏳ <b>{escape_html(track.display_title)}</b>\n<i>{escape_html(str(exc))}</i>",
            reply_markup=_retry_markup(track_key),
            chat_id=chat_id,
            message_id=message_id,
        )
    except DownloadError as exc:
        logger.warning("Inline download failed for %s: %s", track_key, exc)
        await _safe_edit_text(
            bot,
            inline_message_id,
            f"❌ Не удалось загрузить <b>{escape_html(track.display_title)}</b>\n<i>{escape_html(str(exc))}</i>",
            reply_markup=_retry_markup(track_key),
            chat_id=chat_id,
            message_id=message_id,
        )
    except TelegramBadRequest as exc:
        logger.warning("Telegram edit_message_media failed for %s: %s", track_key, exc)
        if "message is not modified" not in str(exc).lower():
            await _safe_edit_text(
                bot,
                inline_message_id,
                f"❌ Ошибка отправки <b>{escape_html(track.display_title)}</b>",
                reply_markup=_retry_markup(track_key),
                chat_id=chat_id,
                message_id=message_id,
            )
    except Exception as exc:
        logger.exception("Unexpected error fulfilling inline track %s: %s", track_key, exc)
        await _safe_edit_text(
            bot,
            inline_message_id,
            f"❌ Внутренняя ошибка при загрузке <b>{escape_html(track.display_title)}</b>",
            reply_markup=_retry_markup(track_key),
            chat_id=chat_id,
            message_id=message_id,
        )


async def _safe_edit_text(
    bot: Bot,
    inline_message_id: str | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
) -> None:
    target_kwargs: dict[str, object] = (
        {"inline_message_id": inline_message_id}
        if inline_message_id
        else {"chat_id": chat_id, "message_id": message_id}
    )
    try:
        await bot.edit_message_text(
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            **target_kwargs,  # type: ignore[arg-type]
        )
    except Exception as exc:
        logger.debug("Failed to edit inline status message: %s", exc)


async def _fulfill_inline_lyrics(
    bot: Bot,
    inline_message_id: str | None,
    track_key: str,
    *,
    pipeline: AudioPipeline,
    lyrics: LyricsService,
    chat_id: int | None = None,
    message_id: int | None = None,
) -> None:
    track = await pipeline.get_track_info(track_key)
    if track is None:
        await _safe_edit_text(
            bot,
            inline_message_id,
            "⚠️ Не удалось найти данные трека. Попробуй выполнить поиск ещё раз.",
            chat_id=chat_id,
            message_id=message_id,
        )
        return

    res = await lyrics.fetch(track)
    if res is None or not res.has_any:
        await _safe_edit_text(
            bot,
            inline_message_id,
            f"😔 Текст для <b>{escape_html(track.display_title)}</b> не найден.",
            chat_id=chat_id,
            message_id=message_id,
        )
        return

    has_synced = bool(res.synced)
    body = res.synced if has_synced else res.plain
    html_text = format_lyrics_html(track.display_title, body, synced=has_synced)
    await _safe_edit_text(
        bot, inline_message_id, html_text, chat_id=chat_id, message_id=message_id
    )


@router.chosen_inline_result()
async def handle_chosen_inline_result(
    chosen: ChosenInlineResult,
    bot: Bot,
    db: TrackCacheDB,
    pipeline: AudioPipeline,
    lyrics: LyricsService,
    settings: Settings,
) -> None:
    result_id = chosen.result_id
    if result_id in ("empty", "yt_hint", "only_message"):
        return

    # If Telegram already sent a CachedAudio or audio_url result directly, just record history
    if result_id.startswith(("c:", "u:")):
        track_key = result_id[2:]
        cached = await db.get_cached(track_key, increment_hit=result_id.startswith("c:"))
        if cached:
            await db.record_history(chosen.from_user.id, cached.track_key)
        return

    if not chosen.inline_message_id:
        logger.warning(
            "chosen_inline_result without inline_message_id for %s (user=%s)",
            result_id,
            chosen.from_user.id,
        )
        return

    logger.info(
        "chosen_inline_result id=%s user=%s has_inline_msg=True",
        result_id,
        chosen.from_user.id,
    )

    # Lyrics mode (prefers synced LRC timeline, falls back to plain lyrics)
    if result_id.startswith(("lyrics:", "lrc:")):
        _, track_key = result_id.split(":", 1)
        await _fulfill_inline_lyrics(
            bot=bot,
            inline_message_id=chosen.inline_message_id,
            track_key=track_key,
            pipeline=pipeline,
            lyrics=lyrics,
        )
        return

    await _fulfill_inline_message(
        bot=bot,
        inline_message_id=chosen.inline_message_id,
        track_key=result_id,
        user_id=chosen.from_user.id,
        pipeline=pipeline,
        settings=settings,
    )


@router.channel_post()
async def handle_inline_channel_post(
    post: Message,
    bot: Bot,
    pipeline: AudioPipeline,
    lyrics: LyricsService,
    settings: Settings,
) -> None:
    """Auto-fulfill inline posts in channels where the bot is admin.

    Telegram suppresses chosen_inline_result for anonymous/channel sends, so catching
    channel_post lets us download and edit the message automatically without a button click.
    """
    if settings.bot_mode == "ONLY_MESSAGE":
        return
    me = await bot.me()
    if not post.via_bot or post.via_bot.id != me.id:
        return
    if not post.reply_markup or not post.reply_markup.inline_keyboard:
        return
    first_btn = post.reply_markup.inline_keyboard[0][0]
    if not first_btn.callback_data or not first_btn.callback_data.startswith("in:"):
        return

    result_id = first_btn.callback_data[3:]
    logger.info(
        "channel_post auto-trigger id=%s chat=%s msg=%s",
        result_id,
        post.chat.id,
        post.message_id,
    )
    if result_id.startswith(("lyrics:", "lrc:")):
        _, track_key = result_id.split(":", 1)
        await _fulfill_inline_lyrics(
            bot=bot,
            inline_message_id=None,
            track_key=track_key,
            pipeline=pipeline,
            lyrics=lyrics,
            chat_id=post.chat.id,
            message_id=post.message_id,
        )
        return
    await _fulfill_inline_message(
        bot=bot,
        inline_message_id=None,
        track_key=result_id,
        user_id=post.from_user.id if post.from_user else None,
        pipeline=pipeline,
        settings=settings,
        chat_id=post.chat.id,
        message_id=post.message_id,
    )


@router.callback_query(F.data.startswith("in:"))
async def handle_inline_trigger_callback(
    callback: CallbackQuery,
    bot: Bot,
    pipeline: AudioPipeline,
    lyrics: LyricsService,
    settings: Settings,
) -> None:
    if settings.bot_mode == "ONLY_MESSAGE":
        await callback.answer("Включен режим INLINE, я работаю только в ЛС.", show_alert=True)
        return
    if not callback.inline_message_id or not callback.data:
        await callback.answer("Недоступно", show_alert=True)
        return
    result_id = callback.data[3:]
    await callback.answer("Загружаю...")
    if result_id.startswith(("lyrics:", "lrc:")):
        _, track_key = result_id.split(":", 1)
        await _fulfill_inline_lyrics(
            bot=bot,
            inline_message_id=callback.inline_message_id,
            track_key=track_key,
            pipeline=pipeline,
            lyrics=lyrics,
        )
        return
    await _fulfill_inline_message(
        bot=bot,
        inline_message_id=callback.inline_message_id,
        track_key=result_id,
        user_id=callback.from_user.id,
        pipeline=pipeline,
        settings=settings,
    )


@router.callback_query(F.data == "noop")
async def handle_noop_callback(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("retry:"))
async def handle_retry_callback(
    callback: CallbackQuery,
    bot: Bot,
    pipeline: AudioPipeline,
    settings: Settings,
) -> None:
    if settings.bot_mode == "ONLY_MESSAGE":
        await callback.answer("Включен режим INLINE, я работаю только в ЛС.", show_alert=True)
        return
    if not callback.inline_message_id or not callback.data:
        await callback.answer("Недоступно", show_alert=True)
        return
    track_key = callback.data.split(":", 1)[1]
    await callback.answer("Повторяю загрузку...")
    await _safe_edit_text(
        bot,
        callback.inline_message_id,
        "⏳ Повторяю загрузку трека...",
        reply_markup=_loading_markup(track_key),
    )
    await _fulfill_inline_message(
        bot=bot,
        inline_message_id=callback.inline_message_id,
        track_key=track_key,
        user_id=callback.from_user.id,
        pipeline=pipeline,
        settings=settings,
    )
