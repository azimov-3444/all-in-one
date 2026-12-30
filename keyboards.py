from __future__ import annotations

import math
from dataclasses import dataclass
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)


BTN_MENU_MUSIC = "🎵 Musiqa yuklamoqchiman"
BTN_MENU_VIDEO = "🎬 Video yuklamoqchiman"
BTN_MENU_PLAYLIST = "🎞 Audio playlist yasamoqchiman"
BTN_MENU_MERGE = "🔀 Audiolarni birlashtirmoqchiman"
BTN_MENU_TAG_EDITOR = "✏️ Qo'shiqni tahrirlash"
ALL_MAIN_MENU_BUTTONS = {
    BTN_MENU_MUSIC,
    BTN_MENU_VIDEO,
    BTN_MENU_PLAYLIST,
    BTN_MENU_MERGE,
    BTN_MENU_TAG_EDITOR,
}


class MediaCallback(CallbackData, prefix="dl"):
    req_id: str
    action: str


class MusicCallback(CallbackData, prefix="ms"):
    sid: str
    act: str


class StudioCallback(CallbackData, prefix="st"):
    act: str


class TagEditorCallback(CallbackData, prefix="te"):
    step: str
    act: str


def build_main_menu_keyboard() -> ReplyKeyboardMarkup:
    """Botning doimiy bosh menyusi — kelajakda yangi funksiyalar qo'shishga qulay tuzilma."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=BTN_MENU_MUSIC),
                KeyboardButton(text=BTN_MENU_VIDEO),
            ],
            [
                KeyboardButton(text=BTN_MENU_PLAYLIST),
                KeyboardButton(text=BTN_MENU_MERGE),
            ],
            [
                KeyboardButton(text=BTN_MENU_TAG_EDITOR),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Havola, qo'shiq nomi yoki menyudan tanlang...",
    )


def build_tag_editor_step_keyboard(
    step: str,
    has_orig_cover: bool = False,
) -> InlineKeyboardMarkup:
    """Qo'shiq nomi, muallifi va rasmini bosqichma-bosqich tahrirlash tugmalari."""
    rows: list[list[InlineKeyboardButton]] = []

    if step == "title":
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏭ O'zgartirmaslik (Aslini qoldirish)",
                    callback_data=TagEditorCallback(step="title", act="keep").pack(),
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 Nomini olib tashlash (Bo'sh qoldirish)",
                    callback_data=TagEditorCallback(step="title", act="clear").pack(),
                )
            ]
        )
    elif step == "artist":
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏭ O'zgartirmaslik (Aslini qoldirish)",
                    callback_data=TagEditorCallback(step="artist", act="keep").pack(),
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 Muallifni olib tashlash (Bo'sh qoldirish)",
                    callback_data=TagEditorCallback(step="artist", act="clear").pack(),
                )
            ]
        )
    elif step == "cover":
        keep_txt = "⏭ Asl rasmini qoldirish" if has_orig_cover else "⏭ Rasmsiz davom etish"
        rows.append(
            [
                InlineKeyboardButton(
                    text=keep_txt,
                    callback_data=TagEditorCallback(step="cover", act="keep").pack(),
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 Rasmini to'liq olib tashlash",
                    callback_data=TagEditorCallback(step="cover", act="clear").pack(),
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎨 Chiroyli muqova yasab berish",
                    callback_data=TagEditorCallback(step="cover", act="auto").pack(),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Bekor qilish",
                callback_data=TagEditorCallback(step="any", act="cancel").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_studio_controls_keyboard(
    mode: str,
    item_count: int,
) -> InlineKeyboardMarkup:
    """Audiolarni birlashtirish va Audio Playlist yasash rejimidagi boshqaruv tugmalari."""
    rows: list[list[InlineKeyboardButton]] = []

    if item_count >= 2:
        go_text = (
            "✅ Playlist yasash (1 Video + 1 MP3)"
            if mode == "make_playlist"
            else "✅ Bitta MP3 qilib birlashtirish"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=go_text,
                    callback_data=StudioCallback(act="build").pack(),
                )
            ]
        )

    if item_count >= 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 Oxirgisini o'chirish",
                    callback_data=StudioCallback(act="pop").pack(),
                ),
                InlineKeyboardButton(
                    text="🔄 Tozalash",
                    callback_data=StudioCallback(act="clr").pack(),
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Bekor qilish / Chiqish",
                callback_data=StudioCallback(act="exit").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


QUALITY_LABELS: dict[int, str] = {
    360: "360p",
    480: "480p",
    720: "720p",
    1080: "1080p",
    1440: "1440p (2K)",
    2160: "2160p (4K)",
}


@dataclass(slots=True)
class QualityOption:
    resolution: int
    label: str
    format_selector: str
    approx_size: int | None = None
    has_audio: bool = False
    ext: str = "mp4"


def format_bytes(num_bytes: int | float | None) -> str:
    """Baytlarni o'qishga qulay MB / GB ko'rinishiga o'tkazadi."""
    if not num_bytes or num_bytes <= 0:
        return ""
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        gb = mb / 1024
        return f"{gb:.2f} GB"
    if mb >= 100:
        return f"{round(mb)} MB"
    return f"{mb:.1f} MB"


def build_video_keyboard(
    req_id: str,
    qualities: dict[int, QualityOption],
    single_stream_size: int | None = None,
) -> InlineKeyboardMarkup:
    """
    Video sifatlari, MP3 ajratish, Shazam orqali fon musiqasini/fonkni topish,
    orqa fonni nutqsiz ajratish va HD Prevyu olish uchun Inline tugmalarni yaratadi.
    """
    rows: list[list[InlineKeyboardButton]] = []
    sorted_res = sorted(qualities.keys())

    if len(sorted_res) >= 2:
        current_row: list[InlineKeyboardButton] = []
        for res in sorted_res:
            opt = qualities[res]
            size_txt = format_bytes(opt.approx_size)
            btn_text = f"🎬 {opt.label} (~{size_txt})" if size_txt else f"🎬 {opt.label}"
            btn = InlineKeyboardButton(
                text=btn_text,
                callback_data=MediaCallback(req_id=req_id, action=f"q_{res}").pack(),
            )
            if len(btn_text) > 20:
                if current_row:
                    rows.append(current_row)
                    current_row = []
                rows.append([btn])
            else:
                current_row.append(btn)
                if len(current_row) == 2:
                    rows.append(current_row)
                    current_row = []
        if current_row:
            rows.append(current_row)
    else:
        best_size = single_stream_size
        if not best_size and sorted_res:
            best_size = qualities[sorted_res[0]].approx_size
        size_suffix = f" (~{format_bytes(best_size)})" if best_size else ""

        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🎬 Eng yuqori sifatda (Video){size_suffix}",
                    callback_data=MediaCallback(req_id=req_id, action="best").pack(),
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="📉 Pastroq sifatda (480p / Siqilgan)",
                    callback_data=MediaCallback(req_id=req_id, action="comp480").pack(),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="🔍 Fon musiqasi / Fonkni topish (Shazam)",
                callback_data=MediaCallback(req_id=req_id, action="shazam").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🎼 Orqa fonni ajratish (Nutqsiz MP3)",
                callback_data=MediaCallback(req_id=req_id, action="bg_mp3").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🎵 Videodagi ovoz (Asl MP3)",
                callback_data=MediaCallback(req_id=req_id, action="mp3").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🖼 Video Prevyusi (HD Rasm)",
                callback_data=MediaCallback(req_id=req_id, action="preview").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Yopish",
                callback_data=MediaCallback(req_id=req_id, action="cancel").pack(),
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_collection_shazam_keyboard(req_id: str) -> InlineKeyboardMarkup:
    """Story, karusel yoki avto-yuklangan video postlar ostida fon musiqasini topish va ajratish tugmalari."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔍 Fon musiqasi / Fonkni topish (Shazam)",
                    callback_data=MediaCallback(req_id=req_id, action="shazam").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎼 Orqa fonni ajratish (Nutqsiz MP3)",
                    callback_data=MediaCallback(req_id=req_id, action="bg_mp3").pack(),
                )
            ],
        ]
    )


def build_shazam_not_found_keyboard(req_id: str | None) -> InlineKeyboardMarkup | None:
    """Agar eksklyuziv edit Shazam bazasida topilmasa, orqa fonning o'zini nutqdan tozalab MP3 qilib olish tugmasi."""
    if not req_id:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎼 Shu videodan orqa fonni kesib olish (MP3)",
                    callback_data=MediaCallback(req_id=req_id, action="bg_mp3").pack(),
                )
            ]
        ]
    )


def build_music_search_keyboard(
    sid: str,
    total_tracks: int,
    page: int = 0,
    per_page: int = 10,
    show_batch_download: bool = False,
) -> InlineKeyboardMarkup:
    """Qo'shiq, ijrochi yoki Spotify playlist/albom uchun raqamli (1..10) va sahifalangan tugmalar."""
    rows: list[list[InlineKeyboardButton]] = []
    total_pages = max(1, math.ceil(total_tracks / per_page))
    page = max(0, min(page, total_pages - 1))

    start_idx = page * per_page
    end_idx = min(total_tracks, start_idx + per_page)

    num_row: list[InlineKeyboardButton] = []
    for idx in range(start_idx, end_idx):
        num_row.append(
            InlineKeyboardButton(
                text=str(idx + 1),
                callback_data=MusicCallback(sid=sid, act=f"t_{idx}").pack(),
            )
        )
        if len(num_row) == 5:
            rows.append(num_row)
            num_row = []
    if num_row:
        rows.append(num_row)

    if show_batch_download and (end_idx - start_idx) > 1:
        batch_cnt = min(5, end_idx - start_idx)
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📥 Shu sahifadan {batch_cnt} tasini birdan yuklash",
                    callback_data=MusicCallback(sid=sid, act=f"b5_{page}").pack(),
                )
            ]
        )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Oldingi",
                    callback_data=MusicCallback(sid=sid, act=f"p_{page - 1}").pack(),
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                text=f"📄 {page + 1}/{total_pages}",
                callback_data=MusicCallback(sid=sid, act="noop").pack(),
            )
        )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="Keyingi ➡️",
                    callback_data=MusicCallback(sid=sid, act=f"p_{page + 1}").pack(),
                )
            )
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Yopish",
                callback_data=MusicCallback(sid=sid, act="cls").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_spotify_track_actions_keyboard(sid: str, artist: str) -> InlineKeyboardMarkup:
    """Spotify trek yuklab berilgach, uning Slowed/Phonk versiyalari yoki ijrochining boshqa treklarini olish tugmalari."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🔥 Slowed / Phonk Edit versiyalari",
                callback_data=MusicCallback(sid=sid, act="slw").pack(),
            )
        ]
    ]
    if artist:
        primary_artist = artist.split(",")[0].strip()
        short_a = primary_artist[:22] + ("..." if len(primary_artist) > 22 else "")
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🎤 {short_a} — boshqa musiqalari",
                    callback_data=MusicCallback(sid=sid, act="art").pack(),
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_shazam_result_keyboard(
    sid: str,
    artist: str,
    track_buttons: list[tuple[int, str]],
) -> InlineKeyboardMarkup:
    """
    Shazam orqali topilgan qo'shiqni to'liq MP3 qilib yuklab olish,
    boshqa versiyalarini olish va shu ijrochining barcha musiqalarini ko'rish tugmalari.
    """
    rows: list[list[InlineKeyboardButton]] = []

    for idx, label in track_buttons:
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=MusicCallback(sid=sid, act=f"t_{idx}").pack(),
                )
            ]
        )

    if artist and artist != "Unknown Artist":
        short_artist = artist[:22] + ("..." if len(artist) > 22 else "")
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🎤 {short_artist} — barcha musiqalari",
                    callback_data=MusicCallback(sid=sid, act="art").pack(),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="🔥 Slowed / Phonk Edit versiyalari",
                callback_data=MusicCallback(sid=sid, act="slw").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔎 Boshqa versiyalar / Remix'lar",
                callback_data=MusicCallback(sid=sid, act="alt").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Yopish",
                callback_data=MusicCallback(sid=sid, act="cls").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
