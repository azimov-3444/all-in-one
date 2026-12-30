from __future__ import annotations

import asyncio
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TIT2, TPE1
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from config import CAN_UPLOAD_2GB, FFMPEG_BIN
from downloader import (
    AudioResult,
    DownloadError,
    ProgressState,
    VideoPart,
    _write_mp3_id3_tags,
    format_duration,
    probe_video_metadata,
    sanitize_filename,
)

logger = logging.getLogger("audio_studio")

ALLOWED_AUDIO_DOC_EXTS = {".mp3", ".m4a", ".wav", ".ogg", ".oga", ".opus", ".flac", ".aac", ".wma"}


@dataclass
class StudioAudioItem:
    path: Path
    title: str
    artist: str = ""
    duration: float = 0.0
    file_size: int = 0

    @property
    def label(self) -> str:
        if self.artist:
            return f"{self.artist} — {self.title}"
        return self.title


@dataclass
class StudioSession:
    user_id: int
    mode: str  # "merge_audio" yoki "make_playlist"
    work_dir: Path
    items: list[StudioAudioItem] = field(default_factory=list)
    cover_path: Path | None = None
    custom_title: str = ""
    crossfade_sec: float = 2.0  # Avtomatik 2 soniyalik silliq o'tish (crossfade)
    status_msg_id: int | None = None

    @property
    def total_duration(self) -> float:
        raw_total = sum(max(0.0, it.duration) for it in self.items)
        if self.crossfade_sec > 0 and len(self.items) > 1:
            overlap = self.crossfade_sec * (len(self.items) - 1)
            return max(1.0, raw_total - overlap)
        return raw_total


def build_tracklist_timestamps(
    items: list[StudioAudioItem],
    crossfade_sec: float = 0.0,
) -> list[str]:
    """Har bir qo'shiqning birlashtirilgan MP3/video ichidagi boshlanish vaqtini (00:00) hisoblaydi."""
    lines: list[str] = []
    cursor = 0.0
    for idx, item in enumerate(items, start=1):
        lines.append(f"{format_duration(cursor)} — {idx}. {item.label[:65]}")
        dur = max(0.0, item.duration)
        if idx < len(items) and crossfade_sec > 0 and dur > crossfade_sec + 1.0:
            cursor += dur - crossfade_sec
        else:
            cursor += dur
    return lines


def _prepare_hd_playlist_cover_sync(
    out_jpg: Path,
    title: str,
    items: list[StudioAudioItem],
    user_cover_path: Path | None = None,
) -> Path:
    """
    Playlist videosi uchun 1280x720 HD muqova rasmini tayyorlaydi:
    - Agar foydalanuvchi rasm yuborgan bo'lsa, cho'zmasdan (xiralashtirilgan fon + tiniq markaz) 1280x720 ga moslaydi.
    - Agar rasm yuborilmagan bo'lsa, zamonaviy to'q-ko'k gradientli HD muqova chizadi.
    """
    W, H = 1280, 720

    if user_cover_path and user_cover_path.is_file():
        try:
            with Image.open(user_cover_path) as src:
                rgb = src.convert("RGB")
                # Xiralashtirilgan to'liq ekranli fon
                bg = rgb.resize((W, H), Image.Resampling.BILINEAR).filter(
                    ImageFilter.GaussianBlur(radius=28)
                )
                # Asl rasmni nisbatini buzmasdan markazga joylash
                fg = rgb.copy()
                fg.thumbnail((W, H), Image.Resampling.LANCZOS)
                x = (W - fg.width) // 2
                y = (H - fg.height) // 2
                bg.paste(fg, (x, y))
                bg.save(out_jpg, format="JPEG", quality=92)
                return out_jpg
        except Exception as exc:
            logger.warning("Foydalanuvchi muqovasini qayta ishlashda ogohlantirish: %s", exc)

    # Avtomatik chiroyli to'q gradientli HD muqova yaratish
    canvas = Image.new("RGB", (W, H), (14, 18, 32))
    draw = ImageDraw.Draw(canvas)
    for row in range(H):
        t = row / float(H)
        r = int(14 + 26 * t)
        g = int(18 + 20 * t)
        b = int(34 + 48 * t)
        draw.line([(0, row), (W, row)], fill=(r, g, b))

    # Dekorativ markaziy karta
    draw.rounded_rectangle(
        [(90, 90), (W - 90, H - 90)],
        radius=36,
        fill=(22, 28, 48),
        outline=(82, 118, 255),
        width=3,
    )

    try:
        font_title = ImageFont.truetype("arial.ttf", 54)
        font_sub = ImageFont.truetype("arial.ttf", 30)
        font_list = ImageFont.truetype("arial.ttf", 24)
    except Exception:
        font_title = ImageFont.load_default()
        font_sub = ImageFont.load_default()
        font_list = ImageFont.load_default()

    safe_title = (title or "Audio Playlist")[:38]
    total_dur = format_duration(sum(max(0.0, it.duration) for it in items))
    subtitle = f"{len(items)} tracks  |  {total_dur}"

    draw.text((140, 145), safe_title, fill=(245, 248, 255), font=font_title)
    draw.text((140, 225), subtitle, fill=(140, 175, 255), font=font_sub)

    y_pos = 295
    for idx, it in enumerate(items[:8], start=1):
        line = f"{idx}. {it.label[:56]}"
        draw.text((140, y_pos), line, fill=(215, 222, 240), font=font_list)
        y_pos += 38
    if len(items) > 8:
        draw.text((140, y_pos + 4), f"... +{len(items) - 8} more tracks", fill=(145, 160, 195), font=font_list)

    canvas.save(out_jpg, format="JPEG", quality=92)
    return out_jpg


def _merge_audios_sync(
    items: list[StudioAudioItem],
    work_dir: Path,
    title: str,
    cover_jpg: Path | None,
    crossfade_sec: float,
    progress: ProgressState,
) -> tuple[AudioResult, list[str]]:
    """
    Bir nechta audio fayllarni (har xil bitreyt / format bo'lsa ham) yagona sifatli
    stereo MP3 faylga birlashtiradi (xohishga ko'ra 2s silliq crossfade bilan).
    """
    if len(items) < 2:
        raise DownloadError("Birlashtirish uchun kamida 2 ta audio fayl yuboring.")

    total_dur = sum(max(0.0, it.duration) for it in items)
    effective_cf = crossfade_sec if (crossfade_sec > 0 and all(it.duration > crossfade_sec + 1.5 for it in items)) else 0.0
    timestamps = build_tracklist_timestamps(items, crossfade_sec=effective_cf)

    # Oddiy 50 MB Bot API rejimida ham xatolik chiqmasligi uchun bitreyt moslashuvi
    if not CAN_UPLOAD_2GB and total_dur > 0:
        max_bits = 45 * 1024 * 1024 * 8
        safe_kbps = int(max_bits / total_dur / 1000)
        bitrate = "320k" if safe_kbps >= 320 else ("192k" if safe_kbps >= 192 else ("128k" if safe_kbps >= 128 else "96k"))
    else:
        bitrate = "192k" if total_dur > 3600 else "320k"

    progress.phase = f"🔀 {len(items)} ta audio bitta MP3 ga birlashtirilmoqda ({bitrate})..."
    progress.percent = 30.0

    cmd: list[str] = [FFMPEG_BIN, "-y"]
    for it in items:
        cmd.extend(["-i", str(it.path)])

    n = len(items)
    filter_parts: list[str] = []
    for i in range(n):
        filter_parts.append(
            f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{i}]"
        )

    if effective_cf > 0:
        prev_label = "a0"
        for i in range(1, n):
            out_label = f"cf{i}" if i < n - 1 else "aout"
            filter_parts.append(
                f"[{prev_label}][a{i}]acrossfade=d={effective_cf:.2f}:c1=tri:c2=tri[{out_label}]"
            )
            prev_label = out_label
    else:
        concat_inputs = "".join(f"[a{i}]" for i in range(n))
        filter_parts.append(f"{concat_inputs}concat=n={n}:v=0:a=1[aout]")

    filter_complex = ";".join(filter_parts)
    out_mp3 = work_dir / "merged_playlist.mp3"

    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[aout]",
            "-acodec",
            "libmp3lame",
            "-b:a",
            bitrate,
            "-metadata",
            f"title={title}",
            "-metadata",
            "artist=Audio Playlist",
            str(out_mp3),
        ]
    )

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not out_mp3.is_file() or out_mp3.stat().st_size == 0:
        logger.error("FFmpeg audio merge xatosi: %s", res.stderr[-600:])
        raise DownloadError("Audiolarni birlashtirishda FFmpeg xatosi yuz berdi.")

    _write_mp3_id3_tags(out_mp3, title=title, artist="Audio Playlist", cover_jpg=cover_jpg)
    _, _, merged_dur = probe_video_metadata(out_mp3)

    progress.percent = 100.0
    safe_name = sanitize_filename(title or "Merged_Audio")
    audio_result = AudioResult(
        path=out_mp3,
        title=title,
        performer="Audio Playlist",
        display_filename=f"{safe_name}.mp3",
        duration=int(round(merged_dur)) if merged_dur else int(round(total_dur)),
        thumbnail_path=cover_jpg,
    )
    return audio_result, timestamps


def _render_playlist_video_sync(
    merged_mp3: Path,
    cover_jpg: Path,
    work_dir: Path,
    duration_sec: int | None,
    progress: ProgressState,
) -> VideoPart:
    """
    HD 1280x720 muqova + birlashtirilgan playlist MP3 dan tezkor (-r 1 -tune stillimage)
    bitta yaxlit MP4 playlist videosini yaratadi.
    """
    progress.phase = "🎞 Playlist videosi (HD 1280×720) tayyorlanmoqda..."
    progress.percent = 55.0

    _, _, exact_audio_dur = probe_video_metadata(merged_mp3)
    target_dur = exact_audio_dur or (float(duration_sec) if duration_sec else None)

    out_mp4 = work_dir / "playlist_video.mp4"
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-loop",
        "1",
        "-framerate",
        "1",
        "-i",
        str(cover_jpg),
        "-i",
        str(merged_mp3),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-tune",
        "stillimage",
        "-preset",
        "ultrafast",
        "-crf",
        "26",
        "-pix_fmt",
        "yuv420p",
        "-vf",
        "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
    ]
    if target_dur and target_dur > 0:
        cmd.extend(["-t", f"{target_dur:.3f}"])
    else:
        cmd.append("-shortest")
    cmd.extend(["-movflags", "+faststart", str(out_mp4)])
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not out_mp4.is_file() or out_mp4.stat().st_size == 0:
        logger.error("FFmpeg playlist video xatosi: %s", res.stderr[-600:])
        raise DownloadError("Playlist videosini yaratishda FFmpeg xatosi yuz berdi.")

    w, h, v_dur = probe_video_metadata(out_mp4)
    thumb_small = work_dir / "pl_thumb_small.jpg"
    try:
        with Image.open(cover_jpg) as im:
            im.thumbnail((320, 320))
            im.save(thumb_small, format="JPEG", quality=88)
    except Exception:
        thumb_small = cover_jpg

    progress.percent = 100.0
    return VideoPart(
        path=out_mp4,
        part_index=1,
        total_parts=1,
        width=w or 1280,
        height=h or 720,
        duration=int(round(v_dur)) if v_dur else duration_sec,
        thumbnail_path=thumb_small if thumb_small.is_file() else cover_jpg,
    )


async def build_merged_mp3(
    session: StudioSession,
    progress: ProgressState,
) -> tuple[AudioResult, list[str]]:
    title = session.custom_title.strip() or f"Birlashtirilgan Audio ({len(session.items)} ta)"
    cover_jpg: Path | None = None
    if session.cover_path and session.cover_path.is_file():
        cover_jpg = await asyncio.to_thread(
            _prepare_hd_playlist_cover_sync,
            session.work_dir / "studio_cover.jpg",
            title,
            session.items,
            session.cover_path,
        )
    return await asyncio.to_thread(
        _merge_audios_sync,
        session.items,
        session.work_dir,
        title,
        cover_jpg,
        session.crossfade_sec,
        progress,
    )


async def build_audio_playlist_bundle(
    session: StudioSession,
    progress: ProgressState,
) -> tuple[AudioResult, VideoPart, list[str]]:
    """
    Audio Playlist rejimi:
    1) Barcha MP3'larni bitta sifatli MP3 ga birlashtiradi
    2) HD 1280x720 muqova bilan bitta yaxlit Playlist MP4 videosini ham yaratadi!
    """
    title = session.custom_title.strip() or f"Audio Playlist ({len(session.items)} ta)"
    cover_jpg = await asyncio.to_thread(
        _prepare_hd_playlist_cover_sync,
        session.work_dir / "playlist_cover.jpg",
        title,
        session.items,
        session.cover_path,
    )
    audio_res, timestamps = await asyncio.to_thread(
        _merge_audios_sync,
        session.items,
        session.work_dir,
        title,
        cover_jpg,
        session.crossfade_sec,
        progress,
    )
    video_part = await asyncio.to_thread(
        _render_playlist_video_sync,
        audio_res.path,
        cover_jpg,
        session.work_dir,
        audio_res.duration,
        progress,
    )
    return audio_res, video_part, timestamps


@dataclass
class TagEditorSession:
    user_id: int
    work_dir: Path
    source_path: Path | None = None
    step: str = "wait_audio"  # "wait_audio", "wait_title", "wait_artist", "wait_cover"
    orig_title: str = ""
    orig_artist: str = ""
    orig_cover_path: Path | None = None
    duration: int | None = None
    new_title: str | None = None  # None = aslini qoldirish, "" = olib tashlash, str = yangi nom
    new_artist: str | None = None  # None = aslini qoldirish, "" = olib tashlash, str = yangi muallif
    cover_action: str = "keep"  # "keep", "clear", "custom", "auto"
    custom_cover_path: Path | None = None
    prompt_msg_id: int | None = None


def _read_audio_tags_sync(audio_path: Path, work_dir: Path) -> tuple[str, str, Path | None, int | None]:
    """MP3/audio faylning mavjud nomi, muallifi, muqova rasmi va davomiyligini o'qiydi."""
    title = ""
    artist = ""
    orig_cover: Path | None = None

    try:
        tags = ID3(str(audio_path))
        if "TIT2" in tags and tags["TIT2"].text:
            title = str(tags["TIT2"].text[0]).strip()
        if "TPE1" in tags and tags["TPE1"].text:
            artist = str(tags["TPE1"].text[0]).strip()
        for key in tags.keys():
            if key.startswith("APIC"):
                apic = tags[key]
                if getattr(apic, "data", None):
                    cov_p = work_dir / "orig_cover.jpg"
                    cov_p.write_bytes(apic.data)
                    try:
                        with Image.open(cov_p) as im:
                            im.convert("RGB").save(cov_p, format="JPEG", quality=92)
                        orig_cover = cov_p
                    except Exception:
                        cov_p.unlink(missing_ok=True)
                break
    except Exception:
        pass

    _, _, dur = probe_video_metadata(audio_path)
    return title, artist, orig_cover, (int(round(dur)) if dur else None)


async def read_audio_tags(audio_path: Path, work_dir: Path) -> tuple[str, str, Path | None, int | None]:
    return await asyncio.to_thread(_read_audio_tags_sync, audio_path, work_dir)


def _make_square_cover_sync(
    src_img: Path | None,
    out_jpg: Path,
    title: str = "",
    artist: str = "",
    size: int = 600,
) -> Path:
    """Foydalanuvchi rasmini kvadrat (600x600) qilib chiroyli kesadi yoki avtomatik zamonaviy muqova chizadi."""
    if src_img and src_img.is_file():
        with Image.open(src_img) as im:
            rgb = im.convert("RGB")
            fitted = ImageOps.fit(rgb, (size, size), method=Image.Resampling.LANCZOS)
            fitted.save(out_jpg, format="JPEG", quality=93)
            return out_jpg

    # Chiroyli avtomatik 600x600 muqova yaratish
    canvas = Image.new("RGB", (size, size), (16, 20, 38))
    draw = ImageDraw.Draw(canvas)
    for y in range(size):
        t = y / float(size)
        r = int(20 + 55 * t)
        g = int(16 + 22 * (1 - t))
        b = int(48 + 72 * t)
        draw.line([(0, y), (size, y)], fill=(r, g, b))

    draw.rounded_rectangle(
        [(44, 44), (size - 44, size - 44)],
        radius=36,
        fill=(18, 22, 40),
        outline=(110, 145, 255),
        width=4,
    )
    try:
        f_big = ImageFont.truetype("arial.ttf", 44)
        f_sub = ImageFont.truetype("arial.ttf", 30)
    except Exception:
        f_big = ImageFont.load_default()
        f_sub = ImageFont.load_default()

    disp_title = (title or "Music")[:22]
    disp_artist = (artist or "")[:28]
    draw.text((80, size // 2 - 55), disp_title, fill=(248, 250, 255), font=f_big)
    if disp_artist:
        draw.text((80, size // 2 + 12), disp_artist, fill=(155, 185, 255), font=f_sub)

    canvas.save(out_jpg, format="JPEG", quality=93)
    return out_jpg


def _apply_mp3_tag_edits_sync(session: TagEditorSession) -> tuple[Path, str, str, Path | None, str]:
    """
    Qo'shiqqa yangi nom, muallif va muqova rasmini qo'llaydi (yoki ularni butunlay olib tashlaydi!).
    Qaytaradi: (final_mp3_path, final_title, final_artist, telegram_thumb_320_or_None, display_filename).
    """
    if not session.source_path or not session.source_path.is_file():
        raise DownloadError("Manba audio fayl topilmadi.")

    final_title = session.orig_title if session.new_title is None else session.new_title
    final_artist = session.orig_artist if session.new_artist is None else session.new_artist

    out_mp3 = session.work_dir / "edited_song.mp3"
    src_ext = session.source_path.suffix.lower()

    # -vn va -map_metadata -1 eski rasm/teglarni 100% tozalaydi (olib tashlash mukammal ishlashi uchun!)
    if src_ext == ".mp3":
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-i",
            str(session.source_path),
            "-map",
            "0:a:0",
            "-vn",
            "-c:a",
            "copy",
            "-map_metadata",
            "-1",
            str(out_mp3),
        ]
    else:
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-i",
            str(session.source_path),
            "-map",
            "0:a:0",
            "-vn",
            "-acodec",
            "libmp3lame",
            "-b:a",
            "320k",
            "-map_metadata",
            "-1",
            str(out_mp3),
        ]

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not out_mp3.is_file() or out_mp3.stat().st_size == 0:
        logger.error("FFmpeg tag editor xatosi: %s", res.stderr[-500:])
        raise DownloadError("Audio faylni qayta ishlashda xatolik yuz berdi.")

    # Muqova rasmini tayyorlash (keep / clear / custom / auto)
    cover_600: Path | None = None
    tg_thumb_320: Path | None = None

    if session.cover_action == "custom" and session.custom_cover_path and session.custom_cover_path.is_file():
        cover_600 = _make_square_cover_sync(session.custom_cover_path, session.work_dir / "cov600.jpg", size=600)
    elif session.cover_action == "auto":
        cover_600 = _make_square_cover_sync(
            None, session.work_dir / "cov600.jpg", title=final_title, artist=final_artist, size=600
        )
    elif session.cover_action == "keep" and session.orig_cover_path and session.orig_cover_path.is_file():
        cover_600 = _make_square_cover_sync(session.orig_cover_path, session.work_dir / "cov600.jpg", size=600)
    # "clear" bo'lsa cover_600 = None qoladi -> rasm to'liq olib tashlanadi!

    if cover_600 and cover_600.is_file():
        tg_thumb_320 = _make_square_cover_sync(cover_600, session.work_dir / "thumb320.jpg", size=320)

    # ID3v2.3 teglarini aniq yozish (bo'sh qoldirilgan maydonlar umuman yozilmaydi!)
    try:
        try:
            tags = ID3(str(out_mp3))
        except ID3NoHeaderError:
            tags = ID3()

        tags.delete(str(out_mp3))
        tags = ID3()
        if final_title:
            tags.add(TIT2(encoding=3, text=final_title))
        if final_artist:
            tags.add(TPE1(encoding=3, text=final_artist))
        if cover_600 and cover_600.is_file():
            tags.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="Cover",
                    data=cover_600.read_bytes(),
                )
            )
        if tags.keys():
            tags.save(str(out_mp3), v2_version=3)
    except Exception as exc:
        logger.warning("ID3 teglarini yangilashda ogohlantirish: %s", exc)

    if final_artist and final_title:
        disp_name = f"{sanitize_filename(f'{final_artist} - {final_title}')}.mp3"
    elif final_title:
        disp_name = f"{sanitize_filename(final_title)}.mp3"
    elif final_artist:
        disp_name = f"{sanitize_filename(final_artist)}.mp3"
    else:
        disp_name = "audio.mp3"

    return out_mp3, final_title, final_artist, tg_thumb_320, disp_name


async def apply_mp3_tag_edits(session: TagEditorSession) -> tuple[Path, str, str, Path | None, str]:
    return await asyncio.to_thread(_apply_mp3_tag_edits_sync, session)
