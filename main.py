from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import re
import secrets
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

from config import (
    BASE_DIR,
    BOT_TOKEN,
    CACHE_TTL_SECONDS,
    DOWNLOAD_DIR,
    FFMPEG_BIN,
    HAS_MTPROTO_2GB,
    IS_LOCAL_API,
    LOCAL_API_URL,
    MAX_CONCURRENT_DOWNLOADS,
    SESSION_TIMEOUT,
    STANDARD_API_LIMIT_BYTES,
    TELEGRAM_API_HASH,
    TELEGRAM_API_ID,
    get_cookies_path,
)
from downloader import (
    ARIA2C_BIN,
    AudioResult,
    CollectionItem,
    DownloadError,
    PreviewResult,
    ProbeResult,
    ProgressState,
    VideoPart,
    _download_thumbnail_jpg,
    cleanup_dir,
    download_media_collection,
    download_video_preview,
    extract_audio_mp3,
    format_duration,
    probe_media,
    process_video_request,
)
from audio_studio import (
    ALLOWED_AUDIO_DOC_EXTS,
    StudioAudioItem,
    StudioSession,
    TagEditorSession,
    apply_mp3_tag_edits,
    build_audio_playlist_bundle,
    build_merged_mp3,
    read_audio_tags,
)
from keyboards import (
    ALL_MAIN_MENU_BUTTONS,
    BTN_MENU_MERGE,
    BTN_MENU_MUSIC,
    BTN_MENU_PLAYLIST,
    BTN_MENU_TAG_EDITOR,
    BTN_MENU_VIDEO,
    MediaCallback,
    MusicCallback,
    StudioCallback,
    TagEditorCallback,
    build_collection_shazam_keyboard,
    build_main_menu_keyboard,
    build_music_search_keyboard,
    build_shazam_not_found_keyboard,
    build_shazam_result_keyboard,
    build_spotify_track_actions_keyboard,
    build_studio_controls_keyboard,
    build_tag_editor_step_keyboard,
    build_video_keyboard,
    format_bytes,
)
from music_service import (
    MusicTrack,
    ShazamMatch,
    close_shazam_client,
    download_music_track_mp3,
    extract_background_instrumental_mp3,
    fetch_spotify_entity,
    is_spotify_url,
    recognize_music_from_source,
    recognize_music_from_url,
    resolve_spotify_track_for_download,
    search_music_tracks,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("universal_bot")

router = Router()

# Bir vaqtning o'zida maksimal 2 ta parallel yuklash uchun asinxron navbat
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)

URL_REGEX = re.compile(r"(https?://[^\s<>\"']+)", re.IGNORECASE)

# Docker'siz 2 GB gacha 10-kanalli tezkor MTProto klient va yuklagich
MTPROTO_CLIENT: Any = None
FAST_UPLOADER: Any = None

# Qayta yuklashlarni 0.3 soniyada yuborish uchun doimiy file_id kesh fayli
MEDIA_CACHE_FILE = BASE_DIR / "media_cache.json"
MEDIA_ID_CACHE: dict[str, dict[str, Any]] = {}

# Bir xil tugmani ketma-ket ikki marta bosib yuborishdan himoya
ACTIVE_JOBS: set[tuple[int, str, str]] = set()

TRACKS_PER_PAGE = 10


@dataclass
class CachedProbe:
    user_id: int
    probe: ProbeResult
    created_at: float


@dataclass
class CachedMusicSession:
    user_id: int
    query: str
    tracks: list[MusicTrack]
    created_at: float
    artist: str = ""
    song_title: str = ""
    cover_url: str | None = None
    header_title: str = ""
    is_spotify_collection: bool = False


REQUEST_CACHE: dict[str, CachedProbe] = {}
MUSIC_CACHE: dict[str, CachedMusicSession] = {}
STUDIO_SESSIONS: dict[int, StudioSession] = {}
STUDIO_LOCKS: dict[int, asyncio.Lock] = {}
TAG_EDITOR_SESSIONS: dict[int, TagEditorSession] = {}


def _get_studio_lock(user_id: int) -> asyncio.Lock:
    lock = STUDIO_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        STUDIO_LOCKS[user_id] = lock
    return lock


def _close_studio_session(user_id: int) -> None:
    session = STUDIO_SESSIONS.pop(user_id, None)
    if session is not None:
        cleanup_dir(session.work_dir)


def _close_tag_editor_session(user_id: int) -> None:
    session = TAG_EDITOR_SESSIONS.pop(user_id, None)
    if session is not None:
        cleanup_dir(session.work_dir)


def _close_all_user_sessions(user_id: int) -> None:
    _close_studio_session(user_id)
    _close_tag_editor_session(user_id)


def _render_studio_card(session: StudioSession) -> str:
    is_pl = session.mode == "make_playlist"
    header = (
        "🎞 <b>Audio Playlist yasash rejimi (1 Video + 1 MP3)</b>"
        if is_pl
        else "🔀 <b>Audiolarni birlashtirish rejimi (Bitta MP3)</b>"
    )
    lines = [header, ""]

    if session.custom_title:
        lines.append(f"🏷 <b>Nom:</b> {html.escape(session.custom_title[:65])}")
    if is_pl:
        cov_txt = "✅ Yuklangan" if (session.cover_path and session.cover_path.is_file()) else "🎨 Avtomatik HD muqova"
        lines.append(f"🖼 <b>Video fon rasmi:</b> {cov_txt}")
    elif session.cover_path and session.cover_path.is_file():
        lines.append("🖼 <b>MP3 muqovasi:</b> ✅ Yuklangan")

    lines.append("🎚 <b>Silliq o'tish:</b> Avtomatik (2s)")

    if not session.items:
        lines.append("\n📥 <b>Hozircha audio fayllar qo'shilmagan.</b>")
        lines.append(
            "• Menga birlashtirmoqchi bo'lgan <b>MP3 / audio / ovozli xabar</b>laringizni ketma-ket tashlang (yoki birdaniga forward qiling)."
        )
        if is_pl:
            lines.append("• Ixtiyoriy: video foni uchun <b>1 ta rasm</b> ham yuborishingiz mumkin.")
        lines.append("• Ixtiyoriy: playlist nomini yozib yuboring.")
    else:
        lines.append(
            f"\n🎵 <b>Qo'shilgan treklar ({len(session.items)} ta | jami {format_duration(session.total_duration)}):</b>"
        )
        for idx, it in enumerate(session.items[-15:], start=max(1, len(session.items) - 14)):
            dur_s = f" <code>[{format_duration(it.duration)}]</code>" if it.duration > 0 else ""
            lines.append(f"<b>{idx}.</b> {html.escape(it.label[:60])}{dur_s}")
        if len(session.items) > 15:
            lines.append(f"<i>... va yana avvalgi {len(session.items) - 15} ta trek</i>")

        if len(session.items) < 2:
            lines.append("\n➕ <i>Birlashtirish uchun yana kamida 1 ta audio tashlang.</i>")
        else:
            lines.append(
                "\n👇 <b>Yana audio qo'shishingiz yoki pastdagi «✅» tugmasini bosib tayyorlashingiz mumkin!</b>"
            )

    return "\n".join(lines)


async def _refresh_studio_card(bot: Bot, chat_id: int, session: StudioSession) -> None:
    text = _render_studio_card(session)
    kb = build_studio_controls_keyboard(
        mode=session.mode,
        item_count=len(session.items),
    )
    if session.status_msg_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=session.status_msg_id,
                text=text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
        except Exception:
            pass

    sent = await bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=kb,
        disable_web_page_preview=True,
    )
    session.status_msg_id = sent.message_id


def _load_persistent_cache() -> None:
    global MEDIA_ID_CACHE
    try:
        if MEDIA_CACHE_FILE.is_file():
            data = json.loads(MEDIA_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                MEDIA_ID_CACHE = data
    except Exception as exc:
        logger.debug("Media keshni o'qishda ogohlantirish: %s", exc)
        MEDIA_ID_CACHE = {}


def _save_persistent_cache() -> None:
    try:
        if len(MEDIA_ID_CACHE) > 2500:
            keys = list(MEDIA_ID_CACHE.keys())[-1800:]
            trimmed = {k: MEDIA_ID_CACHE[k] for k in keys}
            MEDIA_ID_CACHE.clear()
            MEDIA_ID_CACHE.update(trimmed)
        MEDIA_CACHE_FILE.write_text(
            json.dumps(MEDIA_ID_CACHE, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.debug("Media keshni saqlashda ogohlantirish: %s", exc)


def _cache_key(url: str, action: str) -> str:
    return f"{url.strip()}::{action}"


def _prune_cache() -> None:
    now = time.monotonic()
    for store in (REQUEST_CACHE, MUSIC_CACHE):
        expired = [k for k, v in store.items() if now - v.created_at > CACHE_TTL_SECONDS]
        for k in expired:
            store.pop(k, None)


def _extract_url_from_message(message: Message) -> str | None:
    text = message.text or message.caption or ""
    match = URL_REGEX.search(text)
    if match:
        return match.group(1).rstrip(").,;!?'\"")

    entities = (message.entities or []) + (message.caption_entities or [])
    for ent in entities:
        if ent.type == "text_link" and ent.url:
            return ent.url
    return None


def make_media_input(
    file_path: Path,
    force_fs: bool = False,
    display_name: str | None = None,
) -> str | FSInputFile:
    if IS_LOCAL_API and not force_fs:
        return file_path.resolve().as_uri()
    return FSInputFile(path=file_path, filename=display_name or file_path.name)


async def _safe_edit_text(
    message: Message,
    text: str,
    reply_markup: Any = None,
) -> None:
    try:
        await message.edit_text(
            text,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except TelegramRetryAfter as exc:
        await asyncio.sleep(min(exc.retry_after, 10))
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.debug("Xabarni yangilab bo'lmadi: %s", exc)
    except Exception as exc:
        logger.debug("Xabar tahrirlashda ogohlantirish: %s", exc)


async def _progress_watcher(
    status_msg: Message,
    progress: ProgressState,
    title: str,
    stop_event: asyncio.Event,
) -> None:
    last_rendered = ""
    while not stop_event.is_set():
        rendered = progress.render(title=title)
        if rendered != last_rendered:
            last_rendered = rendered
            await _safe_edit_text(status_msg, rendered)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2.5)
        except asyncio.TimeoutError:
            continue


async def _call_with_retry(coro_factory):
    for attempt in range(3):
        try:
            return await coro_factory()
        except TelegramRetryAfter as exc:
            wait_s = float(exc.retry_after) + 1.0
            logger.warning("Flood limit: %.1f soniya kutilmoqda...", wait_s)
            await asyncio.sleep(wait_s)
            if attempt == 2:
                raise


def _bind_upload_progress_to_state(progress: ProgressState, label: str):
    def _hook(sent: int, total: int, speed_bps: float, eta_sec: int | None) -> None:
        progress.phase = label
        progress.downloaded_bytes = sent
        progress.total_bytes = total
        progress.percent = (sent / total * 100.0) if total > 0 else 0.0
        progress.speed_bps = speed_bps
        progress.eta_seconds = eta_sec

    return _hook


async def _try_send_from_file_id_cache(
    chat_msg: Message,
    url: str,
    action: str,
    title: str,
    reply_markup: Any = None,
) -> bool:
    entry = MEDIA_ID_CACHE.get(_cache_key(url, action))
    if not entry:
        return False

    kind = entry.get("kind")
    file_ids: list[str] = entry.get("file_ids") or []
    if not file_ids:
        return False

    safe_title = html.escape(title[:200])
    try:
        if kind == "preview":
            w = entry.get("width")
            h = entry.get("height")
            dim_txt = f"\n📐 O'lchami: <code>{w}×{h}</code>" if (w and h) else ""
            await chat_msg.answer_photo(
                photo=file_ids[0],
                caption=f"🖼 <b>{safe_title}</b>{dim_txt}",
                reply_markup=reply_markup,
            )
            return True
        if kind == "audio":
            perf = entry.get("performer") or ""
            rec_title = html.escape(str(entry.get("title") or title)[:180])
            cap = f"🎵 <b>{rec_title}</b>" + (f"\n👤 {html.escape(perf[:100])}" if perf else "")
            await chat_msg.answer_audio(
                audio=file_ids[0],
                caption=cap,
                reply_markup=reply_markup,
            )
            return True
        if kind == "video":
            total_p = len(file_ids)
            for idx, fid in enumerate(file_ids, start=1):
                cap = (
                    f"🎬 <b>{safe_title}</b>\n📦 <b>Part {idx}/{total_p}</b>"
                    if total_p > 1
                    else f"🎬 <b>{safe_title}</b>"
                )
                await chat_msg.answer_video(
                    video=fid,
                    caption=cap,
                    supports_streaming=True,
                )
            return True
    except Exception as exc:
        logger.info("Keshdagi file_id eskirgan, yangidan yuklanadi: %s", exc)
        MEDIA_ID_CACHE.pop(_cache_key(url, action), None)
        _save_persistent_cache()
    return False


async def send_video_part(
    chat_msg: Message,
    part: VideoPart,
    base_title: str,
    progress: ProgressState,
) -> str | None:
    file_size = part.path.stat().st_size
    safe_title = html.escape(base_title[:200])
    part_label = f" (Part {part.part_index}/{part.total_parts})" if part.total_parts > 1 else ""

    if part.total_parts > 1:
        caption = (
            f"🎬 <b>{safe_title}</b>\n"
            f"📦 <b>Part {part.part_index}/{part.total_parts}</b> "
            f"({format_bytes(file_size)})"
        )
    else:
        caption = f"🎬 <b>{safe_title}</b>"

    if not IS_LOCAL_API and MTPROTO_CLIENT is not None and file_size > STANDARD_API_LIMIT_BYTES:
        from telethon.tl.types import DocumentAttributeVideo
        from telethon.utils import pack_bot_file_id

        upload_label = f"📤 Telegram'ga tezkor yuborilmoqda{part_label}..."
        if FAST_UPLOADER is not None:
            uploaded_file = await FAST_UPLOADER.upload_file(
                part.path,
                progress_hook=_bind_upload_progress_to_state(progress, upload_label),
            )
        else:
            uploaded_file = str(part.path)

        thumb_str = (
            str(part.thumbnail_path)
            if (part.thumbnail_path and part.thumbnail_path.is_file())
            else None
        )
        sent_msg = await MTPROTO_CLIENT.send_file(
            entity=chat_msg.chat.id,
            file=uploaded_file,
            caption=caption,
            parse_mode="html",
            thumb=thumb_str,
            supports_streaming=True,
            attributes=[
                DocumentAttributeVideo(
                    duration=int(part.duration or 0),
                    w=int(part.width or 1280),
                    h=int(part.height or 720),
                    supports_streaming=True,
                )
            ],
            reply_to=chat_msg.message_id,
        )
        try:
            return pack_bot_file_id(sent_msg.media)
        except Exception:
            return None

    progress.phase = f"📤 Telegram'ga yuborilmoqda{part_label}..."
    progress.percent = 99.0

    async def _send(force_fs: bool) -> Message:
        video_input = make_media_input(part.path, force_fs=force_fs)
        thumb_input = (
            FSInputFile(part.thumbnail_path)
            if (part.thumbnail_path and part.thumbnail_path.is_file())
            else None
        )
        return await chat_msg.answer_video(
            video=video_input,
            caption=caption,
            width=part.width,
            height=part.height,
            duration=part.duration,
            thumbnail=thumb_input,
            supports_streaming=True,
            request_timeout=SESSION_TIMEOUT,
        )

    try:
        sent = await _call_with_retry(lambda: _send(force_fs=False))
    except TelegramBadRequest as exc:
        if IS_LOCAL_API:
            logger.info("file:// URI fallback -> FSInputFile: %s", exc)
            sent = await _call_with_retry(lambda: _send(force_fs=True))
        else:
            raise

    return sent.video.file_id if sent and sent.video else None


async def send_audio_file(
    chat_msg: Message,
    audio: AudioResult,
    progress: ProgressState,
    reply_markup: Any = None,
) -> str | None:
    file_size = audio.path.stat().st_size
    safe_title = html.escape(audio.title[:180])
    safe_perf = html.escape(audio.performer[:100]) if audio.performer else ""
    caption = f"🎵 <b>{safe_title}</b>" + (f"\n👤 {safe_perf}" if safe_perf else "")

    if not IS_LOCAL_API and MTPROTO_CLIENT is not None and file_size > STANDARD_API_LIMIT_BYTES:
        from telethon.tl.types import DocumentAttributeAudio
        from telethon.utils import pack_bot_file_id

        if FAST_UPLOADER is not None:
            uploaded_file = await FAST_UPLOADER.upload_file(
                audio.path,
                progress_hook=_bind_upload_progress_to_state(
                    progress, "📤 MP3 Telegram'ga tezkor yuborilmoqda..."
                ),
            )
        else:
            uploaded_file = str(audio.path)

        thumb_str = (
            str(audio.thumbnail_path)
            if (audio.thumbnail_path and audio.thumbnail_path.is_file())
            else None
        )
        sent_msg = await MTPROTO_CLIENT.send_file(
            entity=chat_msg.chat.id,
            file=uploaded_file,
            caption=caption,
            parse_mode="html",
            thumb=thumb_str,
            attributes=[
                DocumentAttributeAudio(
                    duration=int(audio.duration or 0),
                    title=audio.title[:120],
                    performer=audio.performer[:120] if audio.performer else None,
                )
            ],
            reply_to=chat_msg.message_id,
        )
        try:
            return pack_bot_file_id(sent_msg.media)
        except Exception:
            return None

    progress.phase = "📤 MP3 Telegram'ga yuborilmoqda..."
    progress.percent = 99.0

    async def _send(force_fs: bool) -> Message:
        audio_input = make_media_input(
            audio.path,
            force_fs=force_fs,
            display_name=audio.display_filename,
        )
        thumb_input = (
            FSInputFile(audio.thumbnail_path)
            if (audio.thumbnail_path and audio.thumbnail_path.is_file())
            else None
        )
        return await chat_msg.answer_audio(
            audio=audio_input,
            caption=caption,
            title=audio.title[:120],
            performer=audio.performer[:120] if audio.performer else None,
            duration=audio.duration,
            thumbnail=thumb_input,
            reply_markup=reply_markup,
            request_timeout=SESSION_TIMEOUT,
        )

    try:
        sent = await _call_with_retry(lambda: _send(force_fs=False))
    except TelegramBadRequest as exc:
        if IS_LOCAL_API:
            logger.info("Audio file:// URI fallback -> FSInputFile: %s", exc)
            sent = await _call_with_retry(lambda: _send(force_fs=True))
        else:
            raise

    return sent.audio.file_id if sent and sent.audio else None


async def send_preview_photo(
    chat_msg: Message,
    preview: PreviewResult,
    title: str,
) -> str | None:
    safe_title = html.escape(title[:180])
    caption = (
        f"🖼 <b>{safe_title}</b>\n"
        f"📐 O'lchami: <code>{preview.width}×{preview.height}</code>"
    )

    async def _send(force_fs: bool) -> Message:
        photo_in = make_media_input(preview.path, force_fs=force_fs)
        return await chat_msg.answer_photo(
            photo=photo_in,
            caption=caption,
            request_timeout=SESSION_TIMEOUT,
        )

    try:
        sent = await _call_with_retry(lambda: _send(force_fs=False))
    except TelegramBadRequest:
        if IS_LOCAL_API:
            sent = await _call_with_retry(lambda: _send(force_fs=True))
        else:
            raise

    return sent.photo[-1].file_id if (sent and sent.photo) else None


async def send_collection_items(
    chat_msg: Message,
    items: list[CollectionItem],
    title: str,
    progress: ProgressState,
    shazam_req_id: str | None = None,
) -> None:
    if not items:
        raise DownloadError("Yuborish uchun media fayllar topilmadi.")

    safe_title = html.escape(title[:200]) if title and title != "Media" else ""
    shazam_kb = build_collection_shazam_keyboard(shazam_req_id) if shazam_req_id else None

    if len(items) == 1:
        item = items[0]
        if (
            item.media_type == "video"
            and not IS_LOCAL_API
            and MTPROTO_CLIENT is not None
            and item.path.stat().st_size > STANDARD_API_LIMIT_BYTES
        ):
            vp = VideoPart(
                path=item.path,
                part_index=1,
                total_parts=1,
                width=item.width,
                height=item.height,
                duration=item.duration,
            )
            await send_video_part(chat_msg, vp, title or "Video", progress)
            if shazam_kb:
                await chat_msg.answer(
                    "🎵 Videodagi fon musiqasini topib, to'liq MP3 yuklab olishni xohlaysizmi?",
                    reply_markup=shazam_kb,
                )
            return

        async def _send_single(force_fs: bool) -> None:
            media_in = make_media_input(item.path, force_fs=force_fs)
            if item.media_type == "photo":
                await chat_msg.answer_photo(
                    photo=media_in,
                    caption=f"🖼 <b>{safe_title}</b>" if safe_title else None,
                    reply_markup=shazam_kb,
                    request_timeout=SESSION_TIMEOUT,
                )
            elif item.media_type == "animation":
                await chat_msg.answer_animation(
                    animation=media_in,
                    caption=f"🎞 <b>{safe_title}</b>" if safe_title else None,
                    request_timeout=SESSION_TIMEOUT,
                )
            else:
                await chat_msg.answer_video(
                    video=media_in,
                    caption=f"🎬 <b>{safe_title}</b>" if safe_title else None,
                    width=item.width,
                    height=item.height,
                    duration=item.duration,
                    supports_streaming=True,
                    reply_markup=shazam_kb,
                    request_timeout=SESSION_TIMEOUT,
                )

        try:
            await _call_with_retry(lambda: _send_single(force_fs=False))
        except TelegramBadRequest:
            if IS_LOCAL_API:
                await _call_with_retry(lambda: _send_single(force_fs=True))
            else:
                raise
        return

    for batch_start in range(0, len(items), 10):
        chunk = items[batch_start : batch_start + 10]

        def _build_group(force_fs: bool) -> list[InputMediaPhoto | InputMediaVideo]:
            group: list[InputMediaPhoto | InputMediaVideo] = []
            for idx, c in enumerate(chunk):
                cap = (
                    f"🗂 <b>{safe_title}</b>"
                    if (batch_start == 0 and idx == 0 and safe_title)
                    else None
                )
                media_in = make_media_input(c.path, force_fs=force_fs)
                if c.media_type == "photo":
                    group.append(InputMediaPhoto(media=media_in, caption=cap))
                else:
                    group.append(
                        InputMediaVideo(
                            media=media_in,
                            caption=cap,
                            width=c.width,
                            height=c.height,
                            duration=c.duration,
                            supports_streaming=True,
                        )
                    )
            return group

        try:
            await _call_with_retry(
                lambda: chat_msg.answer_media_group(
                    media=_build_group(force_fs=False),
                    request_timeout=SESSION_TIMEOUT,
                )
            )
        except TelegramBadRequest:
            if IS_LOCAL_API:
                await _call_with_retry(
                    lambda: chat_msg.answer_media_group(
                        media=_build_group(force_fs=True),
                        request_timeout=SESSION_TIMEOUT,
                    )
                )
            else:
                raise

        if batch_start + 10 < len(items):
            await asyncio.sleep(1.0)

    if shazam_kb:
        await chat_msg.answer(
            "🎵 Ushbu postdagi fon musiqasini topib, to'liq MP3 yuklab olish:",
            reply_markup=shazam_kb,
        )


def _render_music_search_page(
    query: str,
    tracks: list[MusicTrack],
    page: int = 0,
    per_page: int = TRACKS_PER_PAGE,
    header_title: str = "",
) -> str:
    total = len(tracks)
    total_pages = max(1, math.ceil(total / per_page))
    page = max(0, min(page, total_pages - 1))
    start_idx = page * per_page
    end_idx = min(total, start_idx + per_page)

    if header_title:
        lines = [header_title]
    else:
        lines = [
            f"🎧 <b>Musiqa qidiruvi:</b> <i>«{html.escape(query[:70])}»</i>",
        ]
    if total_pages > 1:
        lines.append(f"📄 Sahifa: <b>{page + 1}/{total_pages}</b> (jami {total} ta)\n")
    else:
        lines.append("")

    for idx in range(start_idx, end_idx):
        t = tracks[idx]
        dur_str = f" <code>[{format_duration(t.duration)}]</code>" if t.duration else ""
        label = html.escape(t.full_label[:78])
        lines.append(f"<b>{idx + 1}.</b> {label}{dur_str}")

    lines.append("\n👇 <b>To'liq MP3 yuklab olish uchun kerakli raqamni bosing:</b>")
    return "\n".join(lines)


async def _run_music_text_search(
    source_msg: Message,
    query: str,
    user_id: int,
) -> None:
    q = query.strip()
    if len(q) < 2:
        await source_msg.reply(
            "🎧 Qo'shiq yoki ijrochi nomini yozing.\n"
            "<i>Masalan:</i> <code>Konsta</code>, <code>Miyagi</code> yoki <code>Billie Eilish</code>"
        )
        return

    _prune_cache()
    wait_msg = await source_msg.reply(
        f"🔎 <b>«{html.escape(q[:60])}» musiqalari qidirilmoqda...</b>"
    )
    tracks = await search_music_tracks(q, max_results=20)
    if not tracks:
        await _safe_edit_text(
            wait_msg,
            f"😕 <b>«{html.escape(q[:60])}»</b> bo'yicha musiqa topilmadi.\n"
            "<i>Qo'shiq yoki ijrochi nomini boshqacharoq yozib ko'ring.</i>",
        )
        return

    sid = secrets.token_hex(4)
    MUSIC_CACHE[sid] = CachedMusicSession(
        user_id=user_id,
        query=q,
        tracks=tracks,
        created_at=time.monotonic(),
    )

    text = _render_music_search_page(q, tracks, page=0)
    kb = build_music_search_keyboard(sid=sid, total_tracks=len(tracks), page=0, per_page=TRACKS_PER_PAGE)
    await _safe_edit_text(wait_msg, text, reply_markup=kb)


async def _present_shazam_match(
    target_chat_msg: Message,
    status_msg: Message,
    match: ShazamMatch | None,
    user_id: int,
    work_dir: Path,
    source_req_id: str | None = None,
) -> None:
    if match is None:
        fallback_kb = build_shazam_not_found_keyboard(source_req_id)
        await _safe_edit_text(
            status_msg,
            "😔 <b>Ushbu video ichidagi fon Shazam bazasida topilmadi</b> "
            "<i>(mualliflik mashup yoki chiqarilmagan eksklyuziv fonk bo'lishi mumkin)</i>.\n\n"
            "💡 <b>Lekin xavotir olmang!</b> Pastdagi tugma orqali videoning o'zidan nutqni pasaytirib, "
            "<b>orqa fondagi bit/fonkni alohida MP3</b> qilib ajratib olishingiz yoki chatga <code>fonk</code> deb yozib qidirishingiz mumkin!",
            reply_markup=fallback_kb,
        )
        return

    sid = secrets.token_hex(4)
    full_query = f"{match.artist} - {match.title}" if match.artist else match.title
    MUSIC_CACHE[sid] = CachedMusicSession(
        user_id=user_id,
        query=full_query,
        tracks=match.tracks,
        created_at=time.monotonic(),
        artist=match.artist,
        song_title=match.title,
        cover_url=match.cover_url,
    )

    lines = [
        "🎵 <b>Fon musiqasi topildi! (Shazam)</b>\n",
        f"🎼 <b>Nomi:</b> {html.escape(match.title[:120])}",
        f"🎤 <b>Ijrochi:</b> {html.escape(match.artist[:100])}",
    ]
    if match.album:
        lines.append(f"💿 <b>Albom:</b> {html.escape(match.album[:90])}")
    if match.genre:
        lines.append(f"🏷 <b>Janr:</b> {html.escape(match.genre[:50])}")
    if match.release_year:
        lines.append(f"📅 <b>Chiqqan yili:</b> {html.escape(match.release_year[:20])}")
    if match.detected_mode:
        lines.append(f"🎛 <b>Tahlil:</b> <i>{html.escape(match.detected_mode)}</i>")

    if match.tracks:
        lines.append("\n👇 <b>To'liq MP3 variantini yuklab oling yoki ijrochining boshqa qo'shiqlarini ko'ring:</b>")
    else:
        lines.append("\n👇 <b>Ijrochining musiqalarini qidirib ko'ring:</b>")

    track_buttons: list[tuple[int, str]] = []
    for idx, tr in enumerate(match.tracks[:3]):
        dur_part = f" ({format_duration(tr.duration)})" if tr.duration else ""
        if idx == 0:
            track_buttons.append((0, f"📥 To'liq MP3 yuklab olish{dur_part}"))
        else:
            short_lbl = tr.title[:24] + ("..." if len(tr.title) > 24 else "")
            track_buttons.append((idx, f"🎵 {idx + 1}. {short_lbl}{dur_part}"))

    kb = build_shazam_result_keyboard(
        sid=sid,
        artist=match.artist,
        track_buttons=track_buttons,
    )
    card_text = "\n".join(lines)

    # Agar Shazam HD muqova rasmi mavjud bo'lsa, chiroyli rasm + tugmalar ko'rinishida yuboramiz
    cover_res = await asyncio.to_thread(
        _download_thumbnail_jpg,
        match.cover_url,
        work_dir,
        800,
        "shazam_card.jpg",
    )
    if cover_res is not None:
        try:
            photo_in = make_media_input(cover_res[0])
            await target_chat_msg.reply_photo(
                photo=photo_in,
                caption=card_text,
                reply_markup=kb,
            )
            try:
                await status_msg.delete()
            except Exception:
                pass
            return
        except Exception as exc:
            logger.debug("Shazam rasm kartasini yuborishda zaxira matnga o'tildi: %s", exc)

    await _safe_edit_text(status_msg, card_text, reply_markup=kb)


@router.message(CommandStart())
@router.message(Command("help", "menu"))
async def cmd_start(message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    _close_all_user_sessions(uid)
    user_name = html.escape(message.from_user.first_name if message.from_user else "foydalanuvchi")
    welcome_text = (
        f"👋 <b>Assalomu alaykum, {user_name}!</b>\n\n"
        "Men universal <b>Media, Spotify, Phonk/Shazam va Audio Studio</b> botman!\n"
        "Pastdagi <b>Bosh menyu</b>dan kerakli bo'limni tanlang:\n\n"
        f"• <b>{BTN_MENU_MUSIC}</b> — qo'shiq / ijrochi / fonk qidirish, Spotify (trek, pleylist, albom) va Shazam\n"
        f"• <b>{BTN_MENU_VIDEO}</b> — YouTube (4K), Instagram, TikTok, Pinterest, Story va HD Prevyu\n"
        f"• <b>{BTN_MENU_PLAYLIST}</b> — bir nechta MP3'dan <b>1 ta HD Playlist Video + 1 ta umumiy MP3</b> yasash\n"
        f"• <b>{BTN_MENU_MERGE}</b> — bir nechta MP3 / audio fayllarni <b>bitta MP3</b> qilib birlashtirish\n"
        f"• <b>{BTN_MENU_TAG_EDITOR}</b> — qo'shiqning <b>nomi, muallifi va rasmini</b> o'zgartirish, bezatish yoki olib tashlash\n\n"
        "👇 <b>Kerakli bo'limni tanlang yoki to'g'ridan-to'g'ri havola / qo'shiq nomi yuboring:</b>"
    )
    await message.answer(
        welcome_text,
        reply_markup=build_main_menu_keyboard(),
        disable_web_page_preview=True,
    )


@router.message(F.text.in_(ALL_MAIN_MENU_BUTTONS))
async def handle_main_menu_choice(message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    choice = (message.text or "").strip()

    if choice == BTN_MENU_MUSIC:
        _close_all_user_sessions(uid)
        await message.answer(
            "🎵 <b>Musiqa & Phonk yuklash bo'limi</b>\n\n"
            "Quyidagilardan istalgan birini yuboring:\n"
            "• <b>Qo'shiq, ijrochi yoki <code>fonk</code> nomi</b> (masalan: <code>Konsta</code>, <code>Kordhell</code>, <code>fonk</code>)\n"
            "• <b>Spotify havolasi</b> (qo'shiq, Phonk, pleylist yoki albom)\n"
            "• <b>Instagram Reels / TikTok havolasi</b> yoki <b>ovozli xabar / video</b> (5-qavatli Shazam DSP fonkni topib beradi!)",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    if choice == BTN_MENU_VIDEO:
        _close_all_user_sessions(uid)
        await message.answer(
            "🎬 <b>Video, Rasm, Karusel va Story yuklash bo'limi</b>\n\n"
            "Istalgan havolani yuboring:\n"
            "• <b>YouTube</b> (Shorts, 360p–4K va 1 soat+ videolar)\n"
            "• <b>Instagram</b> (Reels, Post, Karusel, Story)\n"
            "• <b>TikTok</b> (suvsiz video, foto-karusel, Story)\n"
            "• <b>Pinterest, Likee, Snapchat, Facebook, X/Twitter, Reddit</b> va 1000+ saytlar!\n\n"
            "💡 Har bir video uchun sifat tanlash, <b>HD Prevyu</b>, <b>Shazam</b> va <b>Orqa fonni nutqsiz MP3</b> qilib olish tugmalari chiqadi.",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    if choice in (BTN_MENU_PLAYLIST, BTN_MENU_MERGE):
        _close_all_user_sessions(uid)
        mode = "make_playlist" if choice == BTN_MENU_PLAYLIST else "merge_audio"
        work_dir = DOWNLOAD_DIR / f"studio_{uid}_{uuid.uuid4().hex[:8]}"
        work_dir.mkdir(parents=True, exist_ok=True)
        session = StudioSession(user_id=uid, mode=mode, work_dir=work_dir)
        STUDIO_SESSIONS[uid] = session
        assert message.bot is not None
        await _refresh_studio_card(message.bot, message.chat.id, session)
        return

    if choice == BTN_MENU_TAG_EDITOR:
        _close_all_user_sessions(uid)
        work_dir = DOWNLOAD_DIR / f"tagedit_{uid}_{uuid.uuid4().hex[:8]}"
        work_dir.mkdir(parents=True, exist_ok=True)
        TAG_EDITOR_SESSIONS[uid] = TagEditorSession(
            user_id=uid,
            work_dir=work_dir,
            step="wait_audio",
        )
        await message.answer(
            "✏️ <b>Qo'shiqni tahrirlash (Nomi, Muallifi va Rasmi)</b>\n\n"
            "🎵 Tahrirlamoqchi bo'lgan <b>MP3 / audio</b> faylingizni menga yuboring (yoki forward qiling).\n"
            "<i>Men sizdan ketma-ket nomi, muallifi va rasmini so'rayman — xohlasangiz yangisini qo'yasiz, "
            "xohlasangiz butunlay olib tashlaysiz yoki chiroyli muqova yasatasiz!</i>",
            reply_markup=build_main_menu_keyboard(),
        )
        return


@router.message(Command("music", "song", "mp3"))
async def cmd_music_search(message: Message, command: CommandObject) -> None:
    query = (command.args or "").strip()
    if not query:
        await message.reply(
            "🎧 <b>Qo'shiq yoki ijrochi nomini kiriting!</b>\n"
            "<i>Masalan:</i> <code>/music Konsta</code> yoki shunchaki chatga <code>Miyagi</code> deb yozing."
        )
        return
    uid = message.from_user.id if message.from_user else 0
    await _run_music_text_search(message, query, uid)


@router.message(Command("shazam"))
async def cmd_shazam(message: Message) -> None:
    reply = message.reply_to_message
    if reply:
        url = _extract_url_from_message(reply)
        if url:
            uid = message.from_user.id if message.from_user else 0
            status_msg = await message.reply("🎧 <b>Havoladagi musiqa aniqlanmoqda (Shazam)...</b>")
            task_dir = DOWNLOAD_DIR / f"shz_{uuid.uuid4().hex[:12]}"
            task_dir.mkdir(parents=True, exist_ok=True)
            try:
                match = await recognize_music_from_url(url, task_dir)
                await _present_shazam_match(message, status_msg, match, uid, task_dir)
            except Exception as exc:
                await _safe_edit_text(status_msg, f"❌ <b>Xatolik:</b> {html.escape(str(exc)[:220])}")
            finally:
                cleanup_dir(task_dir)
            return

        if reply.voice or reply.audio or reply.video or reply.video_note:
            await _recognize_telegram_media_message(
                reply,
                requester_id=message.from_user.id if message.from_user else 0,
            )
            return

    await message.reply(
        "🎧 <b>Shazam orqali musiqa topish uchun:</b>\n"
        "1) Istalgan Instagram Reels / TikTok / YouTube video havolasini yuborib, <b>«🔍 Musiqani topish (Shazam)»</b> tugmasini bosing;\n"
        "2) Yoki menga to'g'ridan-to'g'ri <b>ovozli xabar (voice), video yoki audio</b> yuboring!"
    )


async def _recognize_telegram_media_message(
    message: Message,
    requester_id: int,
) -> None:
    media_obj = message.voice or message.video_note or message.audio or message.video
    if media_obj is None:
        return

    status_msg = await message.reply("🎧 <b>Musiqa aniqlanmoqda (Shazam)...</b>")
    task_dir = DOWNLOAD_DIR / f"shz_tg_{uuid.uuid4().hex[:12]}"
    task_dir.mkdir(parents=True, exist_ok=True)
    local_file = task_dir / "tg_input_media"

    try:
        file_sz = int(getattr(media_obj, "file_size", 0) or 0)
        if file_sz > 19 * 1024 * 1024:
            if MTPROTO_CLIENT is not None:
                tg_msg = await MTPROTO_CLIENT.get_messages(message.chat.id, ids=message.message_id)
                if not tg_msg or not tg_msg.media:
                    raise DownloadError("Telegram media faylini o'qib bo'lmadi.")
                # Shazam uchun faqat dastlabki ~8 MB yetarli bo'lishi mumkin; to'liq konteyner uchun yuklaymiz
                if file_sz > 120 * 1024 * 1024:
                    raise DownloadError("Shazam uchun 120 MB dan kichikroq video yoki qisqa ovozli xabar yuboring.")
                await MTPROTO_CLIENT.download_media(tg_msg, file=str(local_file))
            else:
                raise DownloadError("Fayl hajmi 20 MB dan katta — qisqaroq ovozli xabar yoki lavha yuboring.")
        else:
            assert message.bot is not None
            await message.bot.download(media_obj, destination=local_file)

        dur_hint = float(getattr(media_obj, "duration", 0) or 0) or None
        match = await recognize_music_from_source(local_file, work_dir=task_dir, duration_hint=dur_hint)
        await _present_shazam_match(message, status_msg, match, requester_id, task_dir)
    except DownloadError as exc:
        await _safe_edit_text(status_msg, f"❌ <b>Xatolik:</b> {html.escape(str(exc))}")
    except Exception as exc:
        logger.exception("Telegram faylini Shazam qilishda xato")
        await _safe_edit_text(
            status_msg,
            f"❌ <b>Musiqani aniqlashda xatolik:</b>\n<code>{html.escape(str(exc)[:220])}</code>",
        )
    finally:
        cleanup_dir(task_dir)


async def _download_incoming_tg_file(message: Message, media_obj: Any, dest: Path) -> None:
    file_sz = int(getattr(media_obj, "file_size", 0) or 0)
    if file_sz > 19 * 1024 * 1024:
        if MTPROTO_CLIENT is not None:
            tg_msg = await MTPROTO_CLIENT.get_messages(message.chat.id, ids=message.message_id)
            if not tg_msg or not tg_msg.media:
                raise DownloadError("Telegram media faylini o'qib bo'lmadi.")
            if file_sz > 250 * 1024 * 1024:
                raise DownloadError("Fayl hajmi 250 MB dan katta.")
            await MTPROTO_CLIENT.download_media(tg_msg, file=str(dest))
        else:
            raise DownloadError("Fayl hajmi 20 MB dan katta.")
    else:
        assert message.bot is not None
        await message.bot.download(media_obj, destination=dest)


async def _handle_studio_audio_upload(message: Message, session: StudioSession) -> None:
    media_obj = message.audio or message.voice or message.document
    if media_obj is None:
        return

    uid = session.user_id
    lock = _get_studio_lock(uid)
    async with lock:
        # Foydalanuvchi rejimdan chiqib ketmaganini tekshiramiz
        if STUDIO_SESSIONS.get(uid) is not session:
            return
        if len(session.items) >= 35:
            await message.reply("⚠️ Bitta to'plamda maksimal 35 ta audio birlashtirish mumkin.")
            return

        orig_name = str(getattr(media_obj, "file_name", None) or "").strip()
        ext = Path(orig_name).suffix.lower() if orig_name else (".ogg" if message.voice else ".mp3")
        if ext not in ALLOWED_AUDIO_DOC_EXTS:
            ext = ".mp3"

        idx = len(session.items) + 1
        local_path = session.work_dir / f"track_{idx:02d}{ext}"
        try:
            await _download_incoming_tg_file(message, media_obj, local_path)
        except Exception as exc:
            await message.reply(f"❌ Audio faylni yuklab olishda xatolik: <code>{html.escape(str(exc)[:180])}</code>")
            return

        if not local_path.is_file() or local_path.stat().st_size == 0:
            await message.reply("❌ Audio fayl bo'sh yoki o'qib bo'lmadi.")
            return

        from downloader import probe_video_metadata

        _, _, probed_dur = await asyncio.to_thread(probe_video_metadata, local_path)
        dur = probed_dur or float(getattr(media_obj, "duration", 0) or 0)

        raw_title = str(getattr(media_obj, "title", None) or "").strip()
        raw_perf = str(getattr(media_obj, "performer", None) or "").strip()
        if not raw_title:
            if orig_name:
                raw_title = Path(orig_name).stem
            elif message.voice:
                raw_title = f"Ovozli xabar #{idx}"
            else:
                raw_title = f"Trek #{idx}"

        session.items.append(
            StudioAudioItem(
                path=local_path,
                title=raw_title,
                artist=raw_perf,
                duration=dur,
                file_size=local_path.stat().st_size,
            )
        )
        assert message.bot is not None
        await _refresh_studio_card(message.bot, message.chat.id, session)


async def _ask_tag_editor_artist(chat_msg: Message, session: TagEditorSession) -> None:
    session.step = "wait_artist"
    orig_a = html.escape(session.orig_artist) if session.orig_artist else "<i>(ko'rsatilmagan)</i>"
    sent = await chat_msg.answer(
        f"🎤 <b>2/3-qadam: Qo'shiq muallifiga (ijrochi) nima qo'yay?</b>\n"
        f"• Hozirgi muallif: {orig_a}\n\n"
        "✍️ Yangi muallif nomini yozib yuboring yoki pastdagi tugmalardan tanlang:",
        reply_markup=build_tag_editor_step_keyboard("artist"),
    )
    session.prompt_msg_id = sent.message_id


async def _ask_tag_editor_cover(chat_msg: Message, session: TagEditorSession) -> None:
    session.step = "wait_cover"
    has_cov = bool(session.orig_cover_path and session.orig_cover_path.is_file())
    cov_status = "✅ Bor" if has_cov else "❌ Yo'q"
    sent = await chat_msg.answer(
        f"🖼 <b>3/3-qadam: Qo'shiq rasmiga (muqova) nima qo'yay?</b>\n"
        f"• Hozirgi muqova: {cov_status}\n\n"
        "📸 Yangi rasm yuboring <i>(avtomatik kvadrat qilib chiroyli bezatiladi)</i> "
        "yoki pastdagi tugmalardan tanlang:",
        reply_markup=build_tag_editor_step_keyboard("cover", has_orig_cover=has_cov),
    )
    session.prompt_msg_id = sent.message_id


async def _finalize_tag_editor(chat_msg: Message, session: TagEditorSession) -> None:
    uid = session.user_id
    TAG_EDITOR_SESSIONS.pop(uid, None)
    prog = await chat_msg.answer("⚙️ <b>Qo'shiq teglari va muqovasi saqlanmoqda...</b>")

    try:
        out_mp3, final_title, final_artist, thumb_320, disp_name = await apply_mp3_tag_edits(session)
        audio_input = make_media_input(out_mp3, display_name=disp_name)
        thumb_input = FSInputFile(thumb_320) if (thumb_320 and thumb_320.is_file()) else None

        cap_lines = ["✅ <b>Qo'shiq muvaffaqiyatli tahrirlandi!</b>"]
        cap_lines.append(f"🎼 <b>Nomi:</b> {html.escape(final_title) if final_title else '<i>(olib tashlandi)</i>'}")
        cap_lines.append(f"🎤 <b>Muallif:</b> {html.escape(final_artist) if final_artist else '<i>(olib tashlandi)</i>'}")
        cov_lbl = "✅ O'rnatildi" if thumb_input else "🗑 Olib tashlandi"
        cap_lines.append(f"🖼 <b>Muqova:</b> {cov_lbl}")

        await chat_msg.answer_audio(
            audio=audio_input,
            caption="\n".join(cap_lines),
            title=final_title[:120] if final_title else None,
            performer=final_artist[:120] if final_artist else None,
            duration=session.duration,
            thumbnail=thumb_input,
            reply_markup=build_main_menu_keyboard(),
            request_timeout=SESSION_TIMEOUT,
        )
        try:
            await prog.delete()
        except Exception:
            pass
    except DownloadError as exc:
        await _safe_edit_text(prog, f"❌ <b>Xatolik:</b> {html.escape(str(exc))}")
    except Exception as exc:
        logger.exception("Tag editor yakunlashda xato")
        await _safe_edit_text(
            prog,
            f"❌ <b>Qo'shiqni saqlashda xatolik:</b>\n<code>{html.escape(str(exc)[:220])}</code>",
        )
    finally:
        cleanup_dir(session.work_dir)


async def _handle_tag_editor_audio_upload(message: Message, session: TagEditorSession) -> None:
    media_obj = message.audio or message.voice or message.document
    if media_obj is None:
        return

    wait_m = await message.reply("📥 <b>Qo'shiq yuklab olinmoqda va teglari o'qilmoqda...</b>")
    orig_name = str(getattr(media_obj, "file_name", None) or "").strip()
    ext = Path(orig_name).suffix.lower() if orig_name else (".ogg" if message.voice else ".mp3")
    if ext not in ALLOWED_AUDIO_DOC_EXTS:
        ext = ".mp3"

    local_file = session.work_dir / f"orig_song{ext}"
    try:
        await _download_incoming_tg_file(message, media_obj, local_file)
        id3_title, id3_artist, orig_cov, dur = await read_audio_tags(local_file, session.work_dir)
    except Exception as exc:
        await _safe_edit_text(wait_m, f"❌ <b>Faylni o'qishda xatolik:</b> <code>{html.escape(str(exc)[:180])}</code>")
        return

    session.source_path = local_file
    session.orig_title = id3_title or str(getattr(media_obj, "title", None) or "").strip() or (
        Path(orig_name).stem if orig_name else ""
    )
    session.orig_artist = id3_artist or str(getattr(media_obj, "performer", None) or "").strip()
    session.orig_cover_path = orig_cov
    session.duration = dur or (int(getattr(media_obj, "duration", 0) or 0) or None)
    session.step = "wait_title"

    t_disp = html.escape(session.orig_title) if session.orig_title else "<i>(bo'sh)</i>"
    a_disp = html.escape(session.orig_artist) if session.orig_artist else "<i>(bo'sh)</i>"
    c_disp = "✅ Bor" if session.orig_cover_path else "❌ Yo'q"

    await _safe_edit_text(
        wait_m,
        "🎵 <b>Qo'shiq qabul qilindi!</b>\n"
        f"• <b>Hozirgi nomi:</b> {t_disp}\n"
        f"• <b>Hozirgi muallifi:</b> {a_disp}\n"
        f"• <b>Hozirgi muqovasi:</b> {c_disp}\n\n"
        "🎼 <b>1/3-qadam: Qo'shiq nomiga nima qo'yay?</b>\n"
        "✍️ Yangi nom yozib yuboring yoki pastdagi tugmalardan tanlang:",
        reply_markup=build_tag_editor_step_keyboard("title"),
    )
    session.prompt_msg_id = wait_m.message_id


@router.message(F.photo)
async def handle_studio_photo(message: Message) -> None:
    if message.chat.type != "private" or not message.photo:
        return
    uid = message.from_user.id if message.from_user else 0

    # 1) Agar foydalanuvchi Qo'shiqni tahrirlash 3-bosqichida (rasm kutish) bo'lsa
    tag_sess = TAG_EDITOR_SESSIONS.get(uid)
    if tag_sess is not None and tag_sess.step == "wait_cover":
        cov_file = tag_sess.work_dir / "custom_cover.jpg"
        assert message.bot is not None
        await message.bot.download(message.photo[-1], destination=cov_file)
        if cov_file.is_file() and cov_file.stat().st_size > 0:
            tag_sess.custom_cover_path = cov_file
            tag_sess.cover_action = "custom"
            await _finalize_tag_editor(message, tag_sess)
        return

    # 2) Agar foydalanuvchi Audio Studio (Playlist / Merge) rejimida bo'lsa
    session = STUDIO_SESSIONS.get(uid)
    if session is None:
        return

    lock = _get_studio_lock(uid)
    async with lock:
        if STUDIO_SESSIONS.get(uid) is not session:
            return
        cover_file = session.work_dir / "user_cover.jpg"
        assert message.bot is not None
        await message.bot.download(message.photo[-1], destination=cover_file)
        if cover_file.is_file() and cover_file.stat().st_size > 0:
            session.cover_path = cover_file
            await _refresh_studio_card(message.bot, message.chat.id, session)


@router.message(F.document)
async def handle_studio_audio_document(message: Message) -> None:
    if message.chat.type != "private" or not message.document:
        return
    uid = message.from_user.id if message.from_user else 0
    fname = (message.document.file_name or "").lower()
    mime = (message.document.mime_type or "").lower()
    is_audio_doc = any(fname.endswith(ext) for ext in ALLOWED_AUDIO_DOC_EXTS) or mime.startswith("audio/")

    tag_sess = TAG_EDITOR_SESSIONS.get(uid)
    if tag_sess is not None and tag_sess.step == "wait_audio":
        if is_audio_doc:
            await _handle_tag_editor_audio_upload(message, tag_sess)
        else:
            await message.reply("⚠️ Iltimos, MP3 yoki audio fayl yuboring.")
        return

    session = STUDIO_SESSIONS.get(uid)
    if session is None:
        return

    if is_audio_doc:
        await _handle_studio_audio_upload(message, session)
    else:
        await message.reply("⚠️ Iltimos, faqat audio fayllar (MP3, M4A, WAV, OGG, FLAC) yuboring.")


@router.message(F.voice | F.video_note | F.video | F.audio)
async def handle_direct_media_shazam(message: Message) -> None:
    if message.chat.type != "private":
        return
    uid = message.from_user.id if message.from_user else 0

    tag_sess = TAG_EDITOR_SESSIONS.get(uid)
    if tag_sess is not None and tag_sess.step == "wait_audio" and (message.audio or message.voice):
        await _handle_tag_editor_audio_upload(message, tag_sess)
        return

    session = STUDIO_SESSIONS.get(uid)
    if session is not None and (message.audio or message.voice):
        await _handle_studio_audio_upload(message, session)
        return

    await _recognize_telegram_media_message(message, requester_id=uid)


async def _handle_spotify_url(message: Message, url: str) -> None:
    """
    Spotify track (musiqa va qisqa/slowed Phonk'lar!), playlist, album va artist
    havolalarini qabul qilib, 320kbps MP3 + original Spotify HD muqovasi bilan yuklab beradi.
    """
    _prune_cache()
    uid = message.from_user.id if message.from_user else 0
    status_msg = await message.reply("🟢 <b>Spotify havolasi tahlil qilinmoqda...</b>")

    try:
        sp_entity = await fetch_spotify_entity(url)
    except DownloadError as exc:
        await _safe_edit_text(status_msg, f"❌ <b>Spotify xatosi:</b> {html.escape(str(exc))}")
        return
    except Exception as exc:
        logger.exception("Spotify tahlil xatosi (%s)", url)
        await _safe_edit_text(
            status_msg,
            f"❌ <b>Spotify havolasini o'qishda xatolik:</b>\n<code>{html.escape(str(exc)[:220])}</code>",
        )
        return

    # 1-HOLAT: Bitta Spotify qo'shiq yoki Phonk (track) -> Darhol 320kbps MP3 qilib yuklab beramiz!
    if sp_entity.kind == "track" and sp_entity.tracks:
        sp_track = sp_entity.tracks[0]
        sid = secrets.token_hex(4)
        MUSIC_CACHE[sid] = CachedMusicSession(
            user_id=uid,
            query=f"{sp_track.artist} - {sp_track.title}" if sp_track.artist else sp_track.title,
            tracks=[sp_track],
            created_at=time.monotonic(),
            artist=sp_track.artist,
            song_title=sp_track.title,
            cover_url=sp_entity.cover_url,
        )
        action_kb = build_spotify_track_actions_keyboard(sid, sp_track.artist)

        # Keshdan 0.2 soniyada yuborish!
        if await _try_send_from_file_id_cache(
            message,
            sp_entity.canonical_url,
            "spotify_mp3",
            sp_track.title,
            reply_markup=action_kb,
        ):
            try:
                await status_msg.delete()
            except Exception:
                pass
            return

        dur_txt = f" <code>[{format_duration(sp_track.duration)}]</code>" if sp_track.duration else ""
        await _safe_edit_text(
            status_msg,
            f"🟢 <b>Spotify:</b> {html.escape(sp_track.full_label[:120])}{dur_txt}\n"
            + (
                "⏳ <i>Navbatda kutilmoqda...</i>"
                if DOWNLOAD_SEMAPHORE.locked()
                else "📥 <i>To'liq 320kbps MP3 va Spotify muqovasi yuklanmoqda...</i>"
            ),
        )

        task_dir = DOWNLOAD_DIR / f"sp_{uuid.uuid4().hex[:12]}"
        task_dir.mkdir(parents=True, exist_ok=True)
        progress = ProgressState(phase="🟢 Spotify treki qidirilmoqda...")
        stop_event = asyncio.Event()

        try:
            async with DOWNLOAD_SEMAPHORE:
                watcher = asyncio.create_task(
                    _progress_watcher(status_msg, progress, sp_track.full_label, stop_event)
                )
                try:
                    resolved = await resolve_spotify_track_for_download(sp_track)
                    MUSIC_CACHE[sid].tracks[0] = resolved
                    audio_res = await download_music_track_mp3(
                        resolved,
                        work_dir=task_dir,
                        progress=progress,
                        override_cover_url=sp_entity.cover_url,
                    )
                    fid = await send_audio_file(
                        message,
                        audio_res,
                        progress,
                        reply_markup=action_kb,
                    )
                    if fid:
                        MEDIA_ID_CACHE[_cache_key(sp_entity.canonical_url, "spotify_mp3")] = {
                            "kind": "audio",
                            "file_ids": [fid],
                            "title": audio_res.title,
                            "performer": audio_res.performer,
                        }
                        _save_persistent_cache()
                finally:
                    stop_event.set()
                    await watcher

            try:
                await status_msg.delete()
            except Exception:
                pass
        except DownloadError as exc:
            await _safe_edit_text(status_msg, f"❌ <b>Xatolik:</b> {html.escape(str(exc))}")
        except Exception as exc:
            logger.exception("Spotify trek yuklashda xato (%s)", url)
            await _safe_edit_text(
                status_msg,
                f"❌ <b>Spotify trekini yuklab bo'lmadi:</b>\n<code>{html.escape(str(exc)[:220])}</code>",
            )
        finally:
            cleanup_dir(task_dir)
        return

    # 2-HOLAT: Spotify Playlist, Albom yoki Artist to'plami (jumladan 50 talik Phonk pleylistlar!)
    kind_labels = {
        "playlist": "🟢 <b>Spotify Pleylist:</b>",
        "album": "💿 <b>Spotify Albom:</b>",
        "artist": "🎤 <b>Spotify Ijrochi Top Treklari:</b>",
    }
    prefix = kind_labels.get(sp_entity.kind, "🟢 <b>Spotify To'plam:</b>")
    sub_part = f"\n👤 <b>Muallif:</b> {html.escape(sp_entity.subtitle[:70])}" if sp_entity.subtitle else ""
    header = f"{prefix} <i>«{html.escape(sp_entity.title[:80])}»</i>{sub_part}"

    sid = secrets.token_hex(4)
    MUSIC_CACHE[sid] = CachedMusicSession(
        user_id=uid,
        query=sp_entity.title,
        tracks=sp_entity.tracks,
        created_at=time.monotonic(),
        artist=sp_entity.subtitle,
        cover_url=sp_entity.cover_url,
        header_title=header,
        is_spotify_collection=True,
    )

    page_text = _render_music_search_page(
        sp_entity.title,
        sp_entity.tracks,
        page=0,
        per_page=TRACKS_PER_PAGE,
        header_title=header,
    )
    kb = build_music_search_keyboard(
        sid=sid,
        total_tracks=len(sp_entity.tracks),
        page=0,
        per_page=TRACKS_PER_PAGE,
        show_batch_download=True,
    )
    await _safe_edit_text(status_msg, page_text, reply_markup=kb)


@router.message(F.text | F.caption)
async def handle_text_or_link_message(message: Message) -> None:
    raw_text = (message.text or message.caption or "").strip()
    url = _extract_url_from_message(message)

    # spotify:track:... URI yoki https://open.spotify.com/... / spotify.link/... havolalari
    if (url and is_spotify_url(url)) or (not url and is_spotify_url(raw_text)):
        await _handle_spotify_url(message, url or raw_text)
        return

    if not url:
        if message.chat.type == "private":
            if raw_text and not raw_text.startswith("/"):
                uid = message.from_user.id if message.from_user else 0

                # 1) Agar Qo'shiqni tahrirlash rejimida matn yozilsa (1-qadam: nom, 2-qadam: muallif)
                tag_sess = TAG_EDITOR_SESSIONS.get(uid)
                if tag_sess is not None:
                    if tag_sess.step == "wait_title":
                        tag_sess.new_title = raw_text[:120]
                        await _ask_tag_editor_artist(message, tag_sess)
                        return
                    if tag_sess.step == "wait_artist":
                        tag_sess.new_artist = raw_text[:120]
                        await _ask_tag_editor_cover(message, tag_sess)
                        return
                    if tag_sess.step == "wait_cover":
                        await message.reply(
                            "🖼 Iltimos, muqova uchun <b>rasm yuboring</b> yoki yuqoridagi tugmalardan birini tanlang."
                        )
                        return
                    if tag_sess.step == "wait_audio":
                        await message.reply("🎵 Avval tahrirlamoqchi bo'lgan <b>MP3 / audio</b> faylingizni yuboring.")
                        return

                # 2) Agar foydalanuvchi Audio Studio rejimida matn yozsa -> playlist/MP3 nomini saqlaydi!
                studio_sess = STUDIO_SESSIONS.get(uid)
                if studio_sess is not None:
                    studio_sess.custom_title = raw_text[:70]
                    assert message.bot is not None
                    await _refresh_studio_card(message.bot, message.chat.id, studio_sess)
                    return
                await _run_music_text_search(message, raw_text, uid)
        return

    _prune_cache()
    status_msg = await message.reply("🔍 <b>Havola tekshirilmoqda, iltimos kuting...</b>")

    try:
        probe = await probe_media(url)
    except Exception as exc:
        logger.exception("Havolani tekshirishda xatolik (%s)", url)
        await _safe_edit_text(
            status_msg,
            f"❌ <b>Havolani tahlil qilishda xatolik yuz berdi:</b>\n<code>{html.escape(str(exc)[:250])}</code>",
        )
        return

    if probe.kind == "video":
        req_id = secrets.token_hex(4)
        REQUEST_CACHE[req_id] = CachedProbe(
            user_id=message.from_user.id if message.from_user else 0,
            probe=probe,
            created_at=time.monotonic(),
        )

        info_lines = [f"🎬 <b>{html.escape(probe.title[:180])}</b>\n"]
        if probe.uploader:
            info_lines.append(f"👤 <b>Muallif:</b> {html.escape(probe.uploader[:80])}")
        if probe.duration:
            info_lines.append(f"⏱ <b>Davomiyligi:</b> {format_duration(probe.duration)}")
        if probe.platform:
            info_lines.append(f"🌐 <b>Manba:</b> {html.escape(probe.platform)}")
        info_lines.append("\n👇 <b>Sifatni, MP3 audioni, Shazam yoki HD Prevyuni tanlang:</b>")

        kb = build_video_keyboard(
            req_id=req_id,
            qualities=probe.qualities,
            single_stream_size=probe.single_stream_size,
        )
        await status_msg.edit_text(
            "\n".join(info_lines),
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return

    await _execute_collection_download(message, status_msg, probe)


async def _execute_collection_download(
    source_msg: Message,
    status_msg: Message,
    probe: ProbeResult,
) -> None:
    if DOWNLOAD_SEMAPHORE.locked():
        await _safe_edit_text(
            status_msg,
            "⏳ <b>Navbatga qo'shildi...</b>\n"
            "<i>Hozirda boshqa yuklashlar bajarilmoqda, bo'sh joy chiqishi bilan boshlanadi.</i>",
        )

    task_dir = DOWNLOAD_DIR / f"col_{uuid.uuid4().hex[:12]}"
    task_dir.mkdir(parents=True, exist_ok=True)
    progress = ProgressState(phase="🖼 Media fayllar yuklanmoqda...")
    stop_event = asyncio.Event()

    try:
        async with DOWNLOAD_SEMAPHORE:
            watcher = asyncio.create_task(
                _progress_watcher(status_msg, progress, probe.title, stop_event)
            )
            try:
                items = await download_media_collection(probe.url, task_dir, progress)
                # Agar karusel/story ichida video bo'lsa yoki TikTok foto-karuseli bo'lsa, Shazam tugmasini qo'shamiz!
                has_music_source = any(i.media_type == "video" for i in items) or (
                    "tiktok.com" in probe.url.lower()
                )
                shz_req_id: str | None = None
                if has_music_source:
                    shz_req_id = secrets.token_hex(4)
                    REQUEST_CACHE[shz_req_id] = CachedProbe(
                        user_id=source_msg.from_user.id if source_msg.from_user else 0,
                        probe=probe,
                        created_at=time.monotonic(),
                    )
                await send_collection_items(
                    source_msg,
                    items,
                    probe.title,
                    progress,
                    shazam_req_id=shz_req_id,
                )
            finally:
                stop_event.set()
                await watcher

        try:
            await status_msg.delete()
        except Exception:
            pass

    except DownloadError as exc:
        await _safe_edit_text(status_msg, f"❌ <b>Xatolik:</b> {html.escape(str(exc))}")
    except TelegramEntityTooLarge:
        await _safe_edit_text(
            status_msg,
            "❌ <b>Fayl hajmi Telegram chegarasidan oshib ketdi!</b>",
        )
    except Exception as exc:
        logger.exception("Collection yuklashda kutilmagan xato (%s)", probe.url)
        await _safe_edit_text(
            status_msg,
            f"❌ <b>Yuklashda xatolik yuz berdi:</b>\n<code>{html.escape(str(exc)[:250])}</code>",
        )
    finally:
        cleanup_dir(task_dir)


@router.callback_query(MediaCallback.filter())
async def handle_quality_callback(callback: CallbackQuery, callback_data: MediaCallback) -> None:
    _prune_cache()
    req_id = callback_data.req_id
    action = callback_data.action
    msg = callback.message

    if not isinstance(msg, Message):
        await callback.answer("Xabar topilmadi.", show_alert=True)
        return

    cached = REQUEST_CACHE.get(req_id)
    if not cached:
        await callback.answer(
            "⚠️ So'rov muddati tugagan. Iltimos, havolani qaytadan yuboring.",
            show_alert=True,
        )
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if cached.user_id and callback.from_user and callback.from_user.id != cached.user_id:
        await callback.answer("Bu tugmalar boshqa foydalanuvchi uchun yaratilgan.", show_alert=True)
        return

    if action == "cancel":
        REQUEST_CACHE.pop(req_id, None)
        await callback.answer("Yopildi")
        try:
            await msg.delete()
        except Exception:
            await _safe_edit_text(msg, "✅ <b>Menyu yopildi.</b>")
        return

    probe = cached.probe
    target_chat_msg = msg.reply_to_message if msg.reply_to_message else msg
    job_key = (msg.chat.id, req_id, action)

    if job_key in ACTIVE_JOBS:
        await callback.answer("⏳ Hozir bajarilmoqda, biroz kuting...", show_alert=False)
        return

    # 1) Videodagi fon musiqasini / fonkni 5-qavatli Shazam orqali topish!
    if action == "shazam":
        ACTIVE_JOBS.add(job_key)
        await callback.answer("🎧 Fon musiqasi / Fonk tahlil qilinmoqda...")
        shz_status = await target_chat_msg.reply(
            "🎧 <b>Videodagi orqa fon musiqasi / Fonk chuqur tahlil qilinmoqda (Shazam DSP)...</b>\n"
            "<i>Nutqni ajratish va Slowed/Phonk filtrlari tekshirilmoqda...</i>",
            disable_web_page_preview=True,
        )
        task_dir = DOWNLOAD_DIR / f"shz_{uuid.uuid4().hex[:12]}"
        task_dir.mkdir(parents=True, exist_ok=True)
        try:
            match = await recognize_music_from_url(
                probe.url,
                work_dir=task_dir,
                duration_hint=probe.duration,
            )
            uid = callback.from_user.id if callback.from_user else cached.user_id
            await _present_shazam_match(
                target_chat_msg,
                shz_status,
                match,
                uid,
                task_dir,
                source_req_id=req_id,
            )
        except DownloadError as exc:
            await _safe_edit_text(shz_status, f"❌ <b>Shazam xatosi:</b> {html.escape(str(exc))}")
        except Exception as exc:
            logger.exception("Havoladan Shazam qilishda xato (%s)", probe.url)
            await _safe_edit_text(
                shz_status,
                f"❌ <b>Musiqani aniqlashda xatolik:</b>\n<code>{html.escape(str(exc)[:200])}</code>",
            )
        finally:
            ACTIVE_JOBS.discard(job_key)
            cleanup_dir(task_dir)
        return

    # 2) Agar ilgari yuklangan bo'lsa — 0.3 soniyada Telegram file_id keshidan yuboramiz!
    if await _try_send_from_file_id_cache(target_chat_msg, probe.url, action, probe.title):
        await callback.answer("⚡ Tayyor (lahzada yuborildi)!")
        return

    # 3) HD Video Prevyu yuklab olish
    if action == "preview":
        ACTIVE_JOBS.add(job_key)
        await callback.answer("🖼 HD Prevyu yuklanmoqda...")
        task_dir = DOWNLOAD_DIR / f"prv_{uuid.uuid4().hex[:12]}"
        task_dir.mkdir(parents=True, exist_ok=True)
        try:
            preview_res = await download_video_preview(probe, task_dir)
            fid = await send_preview_photo(target_chat_msg, preview_res, probe.title)
            if fid:
                MEDIA_ID_CACHE[_cache_key(probe.url, action)] = {
                    "kind": "preview",
                    "file_ids": [fid],
                    "width": preview_res.width,
                    "height": preview_res.height,
                }
                _save_persistent_cache()
        except DownloadError as exc:
            await target_chat_msg.reply(f"❌ <b>Prevyu xatosi:</b> {html.escape(str(exc))}")
        except Exception as exc:
            logger.exception("Prevyu yuklashda xato (%s)", probe.url)
            await target_chat_msg.reply(
                f"❌ <b>Prevyuni yuklab bo'lmadi:</b> <code>{html.escape(str(exc)[:180])}</code>"
            )
        finally:
            ACTIVE_JOBS.discard(job_key)
            cleanup_dir(task_dir)
        return

    # 4) Video sifat yoki Videodagi ovoz (MP3) yuklab olish
    ACTIVE_JOBS.add(job_key)
    await callback.answer("🚀 Yuklash boshlandi!")

    init_text = (
        f"🎬 <b>{html.escape(probe.title[:100])}</b>\n\n"
        + (
            "⏳ <b>Navbatda kutilmoqda...</b>\n<i>Bo'sh joy chiqishi bilan yuklash boshlanadi.</i>"
            if DOWNLOAD_SEMAPHORE.locked()
            else "🚀 <b>Tezkor yuklashga tayyorlanmoqda...</b>"
        )
    )
    progress_msg = await target_chat_msg.reply(init_text, disable_web_page_preview=True)

    task_dir = DOWNLOAD_DIR / f"vid_{uuid.uuid4().hex[:12]}"
    task_dir.mkdir(parents=True, exist_ok=True)
    progress = ProgressState(phase="📥 Yuklashga tayyorlanmoqda...")
    stop_event = asyncio.Event()

    try:
        async with DOWNLOAD_SEMAPHORE:
            watcher = asyncio.create_task(
                _progress_watcher(progress_msg, progress, probe.title, stop_event)
            )
            try:
                if action == "mp3":
                    audio_res = await extract_audio_mp3(probe, task_dir, progress)
                    fid = await send_audio_file(target_chat_msg, audio_res, progress)
                    if fid:
                        MEDIA_ID_CACHE[_cache_key(probe.url, action)] = {
                            "kind": "audio",
                            "file_ids": [fid],
                            "title": audio_res.title,
                            "performer": audio_res.performer,
                        }
                        _save_persistent_cache()
                elif action == "bg_mp3":
                    audio_res = await extract_background_instrumental_mp3(probe, task_dir, progress)
                    fid = await send_audio_file(target_chat_msg, audio_res, progress)
                    if fid:
                        MEDIA_ID_CACHE[_cache_key(probe.url, action)] = {
                            "kind": "audio",
                            "file_ids": [fid],
                            "title": audio_res.title,
                            "performer": audio_res.performer,
                        }
                        _save_persistent_cache()
                else:
                    video_parts = await process_video_request(probe, action, task_dir, progress)
                    collected_fids: list[str] = []
                    for part in video_parts:
                        fid = await send_video_part(target_chat_msg, part, probe.title, progress)
                        if fid:
                            collected_fids.append(fid)
                    if len(collected_fids) == len(video_parts) and collected_fids:
                        MEDIA_ID_CACHE[_cache_key(probe.url, action)] = {
                            "kind": "video",
                            "file_ids": collected_fids,
                        }
                        _save_persistent_cache()
            finally:
                stop_event.set()
                await watcher

        try:
            await progress_msg.delete()
        except Exception:
            pass

    except DownloadError as exc:
        await _safe_edit_text(progress_msg, f"❌ <b>Xatolik:</b>\n{html.escape(str(exc))}")
    except TelegramEntityTooLarge:
        await _safe_edit_text(
            progress_msg,
            "❌ <b>Fayl hajmi Telegram chegarasidan oshdi!</b>",
        )
    except TelegramNetworkError as exc:
        logger.exception("Telegram tarmoq xatosi")
        await _safe_edit_text(
            progress_msg,
            f"❌ <b>Tarmoq taymauti yoki ulanish xatosi:</b>\n<code>{html.escape(str(exc)[:200])}</code>",
        )
    except Exception as exc:
        logger.exception("Yuklash jarayonida kutilmagan xato (%s)", probe.url)
        await _safe_edit_text(
            progress_msg,
            f"❌ <b>Kutilmagan xatolik yuz berdi:</b>\n<code>{html.escape(str(exc)[:250])}</code>",
        )
    finally:
        ACTIVE_JOBS.discard(job_key)
        cleanup_dir(task_dir)


@router.callback_query(MusicCallback.filter())
async def handle_music_callback(callback: CallbackQuery, callback_data: MusicCallback) -> None:
    _prune_cache()
    sid = callback_data.sid
    act = callback_data.act
    msg = callback.message

    if not isinstance(msg, Message):
        await callback.answer("Xabar topilmadi.", show_alert=True)
        return

    session = MUSIC_CACHE.get(sid)
    if not session:
        await callback.answer(
            "⚠️ Qidiruv muddati tugagan. Qo'shiq nomini qaytadan yozing.",
            show_alert=True,
        )
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if session.user_id and callback.from_user and callback.from_user.id != session.user_id:
        await callback.answer("Bu menyu boshqa foydalanuvchi uchun yaratilgan.", show_alert=True)
        return

    if act == "noop":
        await callback.answer()
        return

    if act == "cls":
        MUSIC_CACHE.pop(sid, None)
        await callback.answer("Yopildi")
        try:
            await msg.delete()
        except Exception:
            await _safe_edit_text(msg, "✅ <b>Menyu yopildi.</b>")
        return

    # Sahifani almashtirish (p_0, p_1, ...)
    if act.startswith("p_"):
        page = int(act.split("_", 1)[1])
        await callback.answer(f"Sahifa {page + 1}")
        text = _render_music_search_page(
            session.query,
            session.tracks,
            page=page,
            header_title=session.header_title,
        )
        kb = build_music_search_keyboard(
            sid=sid,
            total_tracks=len(session.tracks),
            page=page,
            per_page=TRACKS_PER_PAGE,
            show_batch_download=session.is_spotify_collection,
        )
        await _safe_edit_text(msg, text, reply_markup=kb)
        return

    target_chat_msg = msg.reply_to_message if msg.reply_to_message else msg
    uid = callback.from_user.id if callback.from_user else session.user_id

    # Shazam natijasidan shu ijrochining barcha musiqalarini chiqarish
    if act == "art":
        artist_q = session.artist or session.query
        await callback.answer(f"🎤 {artist_q[:25]} musiqalari qidirilmoqda...")
        await _run_music_text_search(target_chat_msg, artist_q, uid)
        return

    # Shazam natijasidan qo'shiqning Slowed / Phonk Edit versiyalarini chiqarish
    if act == "slw":
        slw_q = f"{session.query} slowed"
        await callback.answer("🔥 Slowed / Edit versiyalar qidirilmoqda...")
        await _run_music_text_search(target_chat_msg, slw_q, uid)
        return

    # Shazam natijasidan qo'shiqning barcha versiya / remixlarini chiqarish
    if act == "alt":
        alt_q = session.query
        await callback.answer("🔎 Barcha versiyalar qidirilmoqda...")
        await _run_music_text_search(target_chat_msg, alt_q, uid)
        return

    # Spotify pleylist / albom sahifasidan 5 tagacha trekni ketma-ket yuklab olish (b5_0, b5_1...)
    if act.startswith("b5_"):
        page = int(act.split("_", 1)[1])
        start_i = page * TRACKS_PER_PAGE
        batch_indices = list(range(start_i, min(len(session.tracks), start_i + 5)))
        if not batch_indices:
            await callback.answer("Treklar topilmadi.", show_alert=True)
            return

        job_key = (msg.chat.id, sid, act)
        if job_key in ACTIVE_JOBS:
            await callback.answer("⏳ To'plam hozir yuklanmoqda, biroz kuting...", show_alert=False)
            return

        ACTIVE_JOBS.add(job_key)
        await callback.answer(f"📥 {len(batch_indices)} ta trek yuklanmoqda...")
        prog_msg = await target_chat_msg.reply(
            f"🟢 <b>Spotify to'plam yuklanmoqda (0/{len(batch_indices)})...</b>",
            disable_web_page_preview=True,
        )
        try:
            for step_n, tr_idx in enumerate(batch_indices, start=1):
                tr = session.tracks[tr_idx]
                orig_url = tr.url
                cache_tag = "spotify_mp3" if tr.is_spotify_lazy else "music_mp3"
                await _safe_edit_text(
                    prog_msg,
                    f"🟢 <b>Spotify to'plam ({step_n}/{len(batch_indices)}):</b>\n"
                    f"🎵 {html.escape(tr.full_label[:90])}",
                )
                if await _try_send_from_file_id_cache(target_chat_msg, orig_url, cache_tag, tr.title):
                    continue

                task_dir = DOWNLOAD_DIR / f"spb_{uuid.uuid4().hex[:12]}"
                task_dir.mkdir(parents=True, exist_ok=True)
                progress = ProgressState(phase=f"🎵 ({step_n}/{len(batch_indices)}) Yuklanmoqda...")
                try:
                    async with DOWNLOAD_SEMAPHORE:
                        resolved_tr = (
                            await resolve_spotify_track_for_download(tr)
                            if tr.is_spotify_lazy
                            else tr
                        )
                        audio_res = await download_music_track_mp3(
                            resolved_tr,
                            work_dir=task_dir,
                            progress=progress,
                            override_cover_url=resolved_tr.thumbnail_url or session.cover_url,
                        )
                        fid = await send_audio_file(target_chat_msg, audio_res, progress)
                        if fid:
                            MEDIA_ID_CACHE[_cache_key(orig_url, cache_tag)] = {
                                "kind": "audio",
                                "file_ids": [fid],
                                "title": audio_res.title,
                                "performer": audio_res.performer,
                            }
                            _save_persistent_cache()
                except Exception as item_exc:
                    logger.warning("To'plam treki #%s yuklanmadi: %s", tr_idx + 1, item_exc)
                finally:
                    cleanup_dir(task_dir)
            try:
                await prog_msg.delete()
            except Exception:
                pass
        finally:
            ACTIVE_JOBS.discard(job_key)
        return

    # Tanlangan qo'shiqni to'liq MP3 qilib yuklab olish (t_0 .. t_49)
    if act.startswith("t_"):
        idx = int(act.split("_", 1)[1])
        if idx < 0 or idx >= len(session.tracks):
            await callback.answer("Qo'shiq topilmadi.", show_alert=True)
            return

        track = session.tracks[idx]
        orig_track_url = track.url
        cache_action = "spotify_mp3" if track.is_spotify_lazy else "music_mp3"
        job_key = (msg.chat.id, sid, act)
        if job_key in ACTIVE_JOBS:
            await callback.answer("⏳ Ushbu musiqa hozir yuklanmoqda...", show_alert=False)
            return

        # Keshdan 0.2 soniyada yuborish!
        if await _try_send_from_file_id_cache(target_chat_msg, orig_track_url, cache_action, track.title):
            await callback.answer("⚡ Tayyor!")
            return

        ACTIVE_JOBS.add(job_key)
        await callback.answer("🎵 MP3 yuklanmoqda...")

        prog_msg = await target_chat_msg.reply(
            f"🎵 <b>{html.escape(track.full_label[:100])}</b>\n"
            "📥 <i>To'liq MP3 tayyorlanmoqda...</i>",
            disable_web_page_preview=True,
        )
        task_dir = DOWNLOAD_DIR / f"mus_{uuid.uuid4().hex[:12]}"
        task_dir.mkdir(parents=True, exist_ok=True)
        progress = ProgressState(phase="🎵 Musiqa yuklanmoqda...")
        stop_event = asyncio.Event()

        try:
            async with DOWNLOAD_SEMAPHORE:
                watcher = asyncio.create_task(
                    _progress_watcher(prog_msg, progress, track.full_label, stop_event)
                )
                try:
                    resolved_track = (
                        await resolve_spotify_track_for_download(track)
                        if track.is_spotify_lazy
                        else track
                    )
                    cover_override = (
                        resolved_track.thumbnail_url
                        if track.is_spotify_lazy
                        else (session.cover_url if idx == 0 else None)
                    )
                    audio_res = await download_music_track_mp3(
                        resolved_track,
                        work_dir=task_dir,
                        progress=progress,
                        override_cover_url=cover_override,
                    )
                    fid = await send_audio_file(target_chat_msg, audio_res, progress)
                    if fid:
                        MEDIA_ID_CACHE[_cache_key(orig_track_url, cache_action)] = {
                            "kind": "audio",
                            "file_ids": [fid],
                            "title": audio_res.title,
                            "performer": audio_res.performer,
                        }
                        _save_persistent_cache()
                finally:
                    stop_event.set()
                    await watcher

            try:
                await prog_msg.delete()
            except Exception:
                pass
        except DownloadError as exc:
            await _safe_edit_text(prog_msg, f"❌ <b>Xatolik:</b> {html.escape(str(exc))}")
        except Exception as exc:
            logger.exception("Musiqa yuklashda xato (%s)", track.url)
            await _safe_edit_text(
                prog_msg,
                f"❌ <b>Musiqani yuklab bo'lmadi:</b>\n<code>{html.escape(str(exc)[:200])}</code>",
            )
        finally:
            ACTIVE_JOBS.discard(job_key)
            cleanup_dir(task_dir)


@router.callback_query(TagEditorCallback.filter())
async def handle_tag_editor_callback(
    callback: CallbackQuery,
    callback_data: TagEditorCallback,
) -> None:
    uid = callback.from_user.id if callback.from_user else 0
    step = callback_data.step
    act = callback_data.act
    msg = callback.message

    if not isinstance(msg, Message):
        await callback.answer("Xabar topilmadi.", show_alert=True)
        return

    session = TAG_EDITOR_SESSIONS.get(uid)
    if session is None:
        await callback.answer("⚠️ Tahrirlash sessiyasi yakunlangan.", show_alert=True)
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if act == "cancel":
        _close_tag_editor_session(uid)
        await callback.answer("Bekor qilindi")
        await _safe_edit_text(msg, "❌ <b>Qo'shiqni tahrirlash bekor qilindi.</b>")
        return

    if step == "title" and session.step == "wait_title":
        if act == "keep":
            session.new_title = None
            await callback.answer("Asl nomi qoldirildi")
        elif act == "clear":
            session.new_title = ""
            await callback.answer("Nomi olib tashlandi")
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _ask_tag_editor_artist(msg, session)
        return

    if step == "artist" and session.step == "wait_artist":
        if act == "keep":
            session.new_artist = None
            await callback.answer("Asl muallifi qoldirildi")
        elif act == "clear":
            session.new_artist = ""
            await callback.answer("Muallifi olib tashlandi")
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _ask_tag_editor_cover(msg, session)
        return

    if step == "cover" and session.step == "wait_cover":
        if act == "keep":
            session.cover_action = "keep"
            await callback.answer("Asl rasmi qoldirildi")
        elif act == "clear":
            session.cover_action = "clear"
            await callback.answer("Rasmi to'liq olib tashlandi")
        elif act == "auto":
            session.cover_action = "auto"
            await callback.answer("🎨 Chiroyli muqova yasalmoqda...")
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _finalize_tag_editor(msg, session)
        return

    await callback.answer("⏳ Avval joriy bosqichni yakunlang.")


@router.callback_query(StudioCallback.filter())
async def handle_studio_callback(callback: CallbackQuery, callback_data: StudioCallback) -> None:
    uid = callback.from_user.id if callback.from_user else 0
    act = callback_data.act
    msg = callback.message

    if not isinstance(msg, Message):
        await callback.answer("Xabar topilmadi.", show_alert=True)
        return

    session = STUDIO_SESSIONS.get(uid)
    if session is None:
        await callback.answer("⚠️ Audio Studio sessiyasi yakunlangan.", show_alert=True)
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if act == "exit":
        _close_studio_session(uid)
        await callback.answer("Rejimdan chiqildi")
        await _safe_edit_text(msg, "✅ <b>Audio Studio rejimi yopildi.</b>")
        return

    if act == "pop":
        if session.items:
            removed = session.items.pop()
            removed.path.unlink(missing_ok=True)
            await callback.answer(f"🗑 O'chirildi: {removed.title[:25]}")
        else:
            await callback.answer("Ro'yxat bo'sh")
        assert msg.bot is not None
        await _refresh_studio_card(msg.bot, msg.chat.id, session)
        return

    if act == "clr":
        for it in session.items:
            it.path.unlink(missing_ok=True)
        session.items.clear()
        if session.cover_path:
            session.cover_path.unlink(missing_ok=True)
            session.cover_path = None
        await callback.answer("🔄 Ro'yxat tozalandi")
        assert msg.bot is not None
        await _refresh_studio_card(msg.bot, msg.chat.id, session)
        return

    if act == "build":
        if len(session.items) < 2:
            await callback.answer("⚠️ Kamida 2 ta audio fayl yuboring!", show_alert=True)
            return

        # Qayta-qayta bosilishining oldini olish uchun sessiyani darhol o'zimizga olamiz
        STUDIO_SESSIONS.pop(uid, None)
        await callback.answer("🚀 Tayyorlash boshlandi!")

        is_playlist = session.mode == "make_playlist"
        prog_msg = await msg.edit_text(
            "🎞 <b>Audio Playlist (1 Video + 1 MP3) tayyorlanmoqda...</b>"
            if is_playlist
            else "🔀 <b>Audiolar bitta MP3 faylga birlashtirilmoqda...</b>",
            disable_web_page_preview=True,
        )
        assert isinstance(prog_msg, Message)

        progress = ProgressState(
            phase="🎞 Playlist yig'ilmoqda..." if is_playlist else "🔀 MP3 birlashtirilmoqda..."
        )
        stop_event = asyncio.Event()

        try:
            async with DOWNLOAD_SEMAPHORE:
                watcher = asyncio.create_task(
                    _progress_watcher(
                        prog_msg,
                        progress,
                        session.custom_title or "Audio Playlist",
                        stop_event,
                    )
                )
                try:
                    if is_playlist:
                        audio_res, video_part, timestamps = await build_audio_playlist_bundle(
                            session, progress
                        )
                        await send_video_part(msg, video_part, audio_res.title, progress)
                        await send_audio_file(msg, audio_res, progress)
                    else:
                        audio_res, timestamps = await build_merged_mp3(session, progress)
                        await send_audio_file(msg, audio_res, progress)
                finally:
                    stop_event.set()
                    await watcher

            # Tayyor bo'lgach vaqt ko'rsatkichli treklist (00:00 ...) ni chiroyli ko'rinishda yuboramiz
            ts_text = (
                f"📋 <b>{html.escape(audio_res.title)} — Treklist:</b>\n\n"
                + "\n".join(f"<code>{html.escape(line)}</code>" for line in timestamps[:35])
            )
            await msg.answer(ts_text, reply_markup=build_main_menu_keyboard())
            try:
                await prog_msg.delete()
            except Exception:
                pass
        except DownloadError as exc:
            await _safe_edit_text(prog_msg, f"❌ <b>Xatolik:</b> {html.escape(str(exc))}")
        except Exception as exc:
            logger.exception("Audio Studio build xatosi")
            await _safe_edit_text(
                prog_msg,
                f"❌ <b>Tayyorlashda xatolik yuz berdi:</b>\n<code>{html.escape(str(exc)[:220])}</code>",
            )
        finally:
            cleanup_dir(session.work_dir)


def _prepare_download_root() -> None:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    for child in DOWNLOAD_DIR.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        elif child.is_file():
            child.unlink(missing_ok=True)


async def _init_mtproto_client() -> tuple[Any, Any]:
    if IS_LOCAL_API or not HAS_MTPROTO_2GB:
        return None, None
    try:
        from telethon import TelegramClient
        from fast_mtproto import ParallelMTProtoUploader

        session_path = str(BASE_DIR / "bot_mtproto_session")
        client = TelegramClient(
            session_path,
            int(TELEGRAM_API_ID),  # type: ignore[arg-type]
            TELEGRAM_API_HASH,
            receive_updates=False,
        )
        await client.start(bot_token=BOT_TOKEN)
        uploader = ParallelMTProtoUploader(client, workers=10)
        await uploader.warmup()
        logger.info("10-kanalli Tezkor MTProto 2 GB Uploader ulandi va oldindan qizdirildi!")
        return client, uploader
    except Exception as exc:
        logger.error("MTProto 2 GB Uploader ulanishda xato (avto-splitter rejimida davom etadi): %s", exc)
        return None, None


def create_bot() -> Bot:
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        logger.critical(".env faylida BOT_TOKEN ko'rsatilmagan!")
        sys.exit(1)

    if IS_LOCAL_API:
        api_server = TelegramAPIServer.from_base(LOCAL_API_URL, is_local=True)
        session = AiohttpSession(api=api_server, timeout=float(SESSION_TIMEOUT))
    else:
        session = AiohttpSession(timeout=float(SESSION_TIMEOUT))

    return Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


async def _start_healthcheck_server() -> Any:
    """Render / Koyeb Web Service uchun yengil HTTP healthcheck (PORT berilganda)."""
    raw_port = os.getenv("PORT", "").strip()
    if not raw_port:
        return None
    try:
        port = int(raw_port)
    except ValueError:
        logger.warning("PORT noto'g'ri formatda: %s", raw_port)
        return None

    from aiohttp import web

    async def _health_handler(_request: web.Request) -> web.Response:
        return web.Response(text="OK - All-in-One Telegram Bot is running")

    app = web.Application()
    app.router.add_get("/", _health_handler)
    app.router.add_get("/health", _health_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("HTTP Healthcheck server ishga tushdi: http://0.0.0.0:%s/health", port)
    return runner


async def main() -> None:
    global MTPROTO_CLIENT, FAST_UPLOADER
    _prepare_download_root()
    _load_persistent_cache()
    health_runner = await _start_healthcheck_server()
    bot = create_bot()
    dp = Dispatcher()
    dp.include_router(router)

    MTPROTO_CLIENT, FAST_UPLOADER = await _init_mtproto_client()
    cookies = get_cookies_path()

    if IS_LOCAL_API:
        mode_desc = f"LOCAL BOT API ({LOCAL_API_URL}, file:// URI — 2 GB gacha bitta fayl)"
    elif MTPROTO_CLIENT is not None:
        mode_desc = "TEZKOR 10-KANALLI MTPROTO 2 GB REJIMI (Docker'siz 2 GB gacha bitta fayl)"
    else:
        mode_desc = "STANDARD API + AVTO-SPLITTER (>49 MB videolar qismlarga bo'linadi)"

    logger.info("====================================================")
    logger.info("Universal Media + Shazam Music Bot ishga tushmoqda...")
    logger.info("Yuborish rejimi: %s", mode_desc)
    logger.info("Musiqa tizimi: Shazam (4-bosqichli + Slowed/SpedUp) & Ijrochi/Qo'shiq Qidiruvi FAOL")
    logger.info("Yuklash dvigateli: 16-oqimli yt-dlp%s", f" + aria2c ({ARIA2C_BIN})" if ARIA2C_BIN else "")
    logger.info("Session timeout: %s soniya | Max parallel yuklash: %s", SESSION_TIMEOUT, MAX_CONCURRENT_DOWNLOADS)
    logger.info("FFmpeg yo'li: %s", FFMPEG_BIN)
    logger.info("Cookies holati: %s", f"ULANGAN ({cookies})" if cookies else "Topilmadi (ixtiyoriy)")
    logger.info("====================================================")

    try:
        me = await bot.get_me()
        logger.info("Bot muvaffaqiyatli ulandi: @%s (ID: %s)", me.username, me.id)
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if health_runner is not None:
            await health_runner.cleanup()
        await close_shazam_client()
        if FAST_UPLOADER is not None:
            await FAST_UPLOADER.close()
        if MTPROTO_CLIENT is not None:
            await MTPROTO_CLIENT.disconnect()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot to'xtatildi.")
