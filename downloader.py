from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import config as _cfg
import yt_dlp
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TIT2, TPE1
from PIL import Image

from config import (
    CAN_UPLOAD_2GB,
    FFMPEG_BIN,
    FFPROBE_BIN,
    MP3_BITRATE,
    STANDARD_API_LIMIT_BYTES,
    get_cookies_path,
)
from keyboards import QUALITY_LABELS, QualityOption, format_bytes

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".avif", ".heic", ".jfif"}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".ts", ".flv", ".avi"}
ANIMATION_EXTENSIONS = {".gif"}
AUDIO_ONLY_PLATFORMS = {"soundcloud", "bandcamp", "mixcloud", "audiomack", "yandexmusic"}

ARIA2C_BIN = shutil.which("aria2c")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class DownloadError(Exception):
    """Yuklash yoki qayta ishlashdagi foydalanuvchiga tushunarli xatolik."""


@dataclass
class ProgressState:
    phase: str = "📥 Tayyorlanmoqda..."
    percent: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    eta_seconds: int | None = None
    detail: str = ""

    def render(self, title: str = "") -> str:
        lines: list[str] = []
        if title:
            safe_title = html.escape(title[:90] + ("..." if len(title) > 90 else ""))
            lines.append(f"🎬 <b>{safe_title}</b>\n")

        pct = max(0.0, min(100.0, self.percent))
        filled = int(round(pct / 10))
        bar = "█" * filled + "░" * (10 - filled)
        lines.append(f"{html.escape(self.phase)}")
        lines.append(f"<code>[{bar}] {pct:.1f}%</code>")

        stats: list[str] = []
        if self.downloaded_bytes > 0:
            if self.total_bytes > 0:
                stats.append(
                    f"📦 {format_bytes(self.downloaded_bytes)} / {format_bytes(self.total_bytes)}"
                )
            else:
                stats.append(f"📦 {format_bytes(self.downloaded_bytes)}")
        if self.speed_bps > 0:
            stats.append(f"⚡ {format_bytes(self.speed_bps)}/s")
        if self.eta_seconds is not None and self.eta_seconds >= 0:
            stats.append(f"⏳ {format_duration(self.eta_seconds)}")

        if stats:
            lines.append(" | ".join(stats))
        if self.detail:
            lines.append(f"<i>{html.escape(self.detail)}</i>")
        return "\n".join(lines)


@dataclass
class ProbeResult:
    kind: str  # "video" yoki "collection" (rasm, karusel, story, gif)
    url: str
    title: str = "Media"
    uploader: str = ""
    duration: float | None = None
    thumbnail_url: str | None = None
    thumbnail_urls: list[str] = field(default_factory=list)
    platform: str = ""
    qualities: dict[int, QualityOption] = field(default_factory=dict)
    single_stream_size: int | None = None


@dataclass
class VideoPart:
    path: Path
    part_index: int
    total_parts: int
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    thumbnail_path: Path | None = None


@dataclass
class AudioResult:
    path: Path
    title: str
    performer: str
    display_filename: str = "audio.mp3"
    duration: int | None = None
    thumbnail_path: Path | None = None


@dataclass
class PreviewResult:
    path: Path
    width: int
    height: int


@dataclass
class CollectionItem:
    path: Path
    media_type: str  # "photo", "video", "animation"
    width: int | None = None
    height: int | None = None
    duration: int | None = None


def format_duration(seconds: float | int | None) -> str:
    if seconds is None or seconds < 0:
        return "Noma'lum"
    total = int(round(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n\t]+', " ", name or "media").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:max_len].strip() or "media"


def _is_youtube_single_watch_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        qs = urllib.parse.parse_qs(parsed.query)
        if "youtu.be" in host or "v" in qs or "/shorts/" in parsed.path:
            return True
    return False


def _is_explicit_story_or_photo_url(url: str) -> bool:
    lower = url.lower()
    if "instagram.com/stories/" in lower:
        return True
    if "tiktok.com" in lower and ("/photo/" in lower or "/story/" in lower):
        return True
    if "snapchat.com" in lower and ("/story/" in lower or "/add/" in lower):
        return True
    return False


def _base_ydl_opts(extra: dict[str, Any] | None = None, use_aria2: bool = True) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        # 16 ta parallel HLS/DASH fragment oqimi + 10 MB HTTP chunk + Node/Deno JS challenge yechuvchi (YouTube 403 oldini oladi!)
        "concurrent_fragment_downloads": 16,
        "buffersize": 1024 * 1024,
        "http_chunk_size": 10 * 1024 * 1024,
        "js_runtimes": {"deno": {}, "node": {}, "bun": {}, "quickjs": {}},
        "ffmpeg_location": (
            str(Path(FFMPEG_BIN).parent) if Path(FFMPEG_BIN).is_absolute() else None
        ),
    }
    if opts["ffmpeg_location"] is None:
        opts.pop("ffmpeg_location", None)

    if use_aria2 and ARIA2C_BIN:
        opts["external_downloader"] = {
            "default": ARIA2C_BIN,
            "m3u8": "native",
            "m3u8_native": "native",
            "dash": "native",
        }
        opts["external_downloader_args"] = {
            "aria2c": [
                "-x",
                "16",
                "-s",
                "16",
                "-k",
                "1M",
                "--file-allocation=none",
                "--summary-interval=0",
            ]
        }

    cookies = get_cookies_path()
    if cookies:
        opts["cookiefile"] = str(cookies)

    if extra:
        opts.update(extra)
    return opts


def _collect_ranked_thumbnails(info: dict[str, Any]) -> list[str]:
    """Eng yuqori sifatli (HD / MaxRes / 4K) prevyu URL'larini birinchi o'ringa saralaydi."""
    urls: list[str] = []
    seen: set[str] = set()

    def _add(u: Any) -> None:
        if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            urls.append(u)

    extractor_lower = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    vid_id = str(info.get("id") or "").strip()
    if "youtube" in extractor_lower and vid_id and len(vid_id) == 11:
        _add(f"https://i.ytimg.com/vi/{vid_id}/maxresdefault.jpg")
        _add(f"https://i.ytimg.com/vi_webp/{vid_id}/maxresdefault.webp")
        _add(f"https://i.ytimg.com/vi/{vid_id}/sddefault.jpg")
        _add(f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg")

    thumbs = [t for t in (info.get("thumbnails") or []) if isinstance(t, dict) and t.get("url")]
    thumbs.sort(
        key=lambda t: (
            int(t.get("width") or 0) * int(t.get("height") or 0),
            int(t.get("preference") or 0),
        ),
        reverse=True,
    )
    for t in thumbs:
        _add(t.get("url"))

    _add(info.get("thumbnail"))
    return urls


def _detect_resolution_tier(fmt: dict[str, Any]) -> int | None:
    """
    Har qanday nisbatdagi (16:9, 9:16 Shorts/Reels/TikTok, 1:1, 21:9 kino, 540p/576p) videoni
    360p, 480p, 720p, 1080p, 1440p (2K), 2160p (4K) darajalariga bo'shliqsiz ajratadi.
    """
    note = str(fmt.get("format_note") or "").lower()
    for tier in (2160, 1440, 1080, 720, 480, 360):
        if f"{tier}p" in note:
            return tier

    w = fmt.get("width")
    h = fmt.get("height")
    if not w and not h:
        return None

    if w and h:
        short_side = min(int(w), int(h))
        long_side = max(int(w), int(h))
    else:
        short_side = int(h or w)
        long_side = short_side

    if short_side >= 1800 or long_side >= 3200:
        return 2160
    if short_side >= 1260 or long_side >= 2250:
        return 1440
    if short_side >= 900 or long_side >= 1650:
        return 1080
    if short_side >= 620 or long_side >= 1150:
        return 720
    if short_side >= 430 or long_side >= 780:
        return 480
    if short_side >= 240 or long_side >= 420:
        return 360
    return None


def _estimate_format_bytes(fmt: dict[str, Any], duration: float | None) -> int | None:
    exact = fmt.get("filesize") or fmt.get("filesize_approx")
    if exact and int(exact) > 0:
        return int(exact)
    if duration and duration > 0:
        bitrate_kbps = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
        if bitrate_kbps and float(bitrate_kbps) > 0:
            return int((float(bitrate_kbps) * 1000.0 / 8.0) * float(duration))
    return None


def _extract_quality_options(
    info: dict[str, Any],
) -> tuple[dict[int, QualityOption], int | None]:
    formats: list[dict[str, Any]] = info.get("formats") or []
    duration: float | None = info.get("duration")

    best_audio_bytes = 0
    best_audio_abr = -1.0
    for f in formats:
        acodec = f.get("acodec")
        vcodec = f.get("vcodec")
        if acodec and acodec != "none" and (not vcodec or vcodec == "none"):
            abr = float(f.get("abr") or f.get("tbr") or 0.0)
            ext_bonus = 20.0 if f.get("ext") == "m4a" else 0.0
            if abr + ext_bonus > best_audio_abr:
                best_audio_abr = abr + ext_bonus
                est_a = _estimate_format_bytes(f, duration)
                if est_a:
                    best_audio_bytes = est_a

    if best_audio_bytes == 0 and duration and duration > 0:
        best_audio_bytes = int((128_000 / 8) * duration)

    tier_candidates: dict[int, tuple[tuple[int, int, float], QualityOption]] = {}
    fallback_best_size: int | None = _estimate_format_bytes(info, duration)

    for f in formats:
        vcodec = str(f.get("vcodec") or "none")
        ext = str(f.get("ext") or "").lower()
        protocol = str(f.get("protocol") or "").lower()
        if vcodec == "none" or ext in ("mhtml", "jpg", "png", "webp") or "mhtml" in protocol:
            continue
        if f.get("drm"):
            continue

        fmt_id = str(f.get("format_id") or "")
        if not fmt_id:
            continue

        acodec = str(f.get("acodec") or "none")
        has_audio = acodec != "none"
        v_bytes = _estimate_format_bytes(f, duration)
        total_bytes = (v_bytes + (0 if has_audio else best_audio_bytes)) if v_bytes else None

        if total_bytes and (fallback_best_size is None or total_bytes > fallback_best_size):
            fallback_best_size = total_bytes

        tier = _detect_resolution_tier(f)
        if tier is None or tier not in QUALITY_LABELS:
            continue

        is_h264 = 1 if ("avc" in vcodec.lower() or "h264" in vcodec.lower()) else 0
        has_known_size = 1 if v_bytes is not None else 0
        tbr = float(f.get("tbr") or f.get("vbr") or 0.0)
        score = (is_h264, has_known_size, tbr)

        if has_audio:
            selector = (
                f"{fmt_id}/bestvideo[height<={tier}]+bestaudio/"
                f"bestvideo[width<={tier}]+bestaudio/best[height<={tier}]/best"
            )
        else:
            selector = (
                f"{fmt_id}+bestaudio[ext=m4a]/{fmt_id}+bestaudio/"
                f"bestvideo[height<={tier}]+bestaudio/best[height<={tier}]/best"
            )

        option = QualityOption(
            resolution=tier,
            label=QUALITY_LABELS[tier],
            format_selector=selector,
            approx_size=total_bytes,
            has_audio=has_audio,
            ext="mp4",
        )

        prev = tier_candidates.get(tier)
        if prev is None or score > prev[0]:
            tier_candidates[tier] = (score, option)

    qualities = {tier: pair[1] for tier, pair in tier_candidates.items()}
    return qualities, fallback_best_size


def _probe_sync(url: str) -> ProbeResult:
    if _is_explicit_story_or_photo_url(url):
        return ProbeResult(kind="collection", url=url)

    no_playlist = _is_youtube_single_watch_url(url)
    opts = _base_ydl_opts(
        {
            "extract_flat": False,
            "check_formats": False,
            "noplaylist": no_playlist,
            "playlist_items": "1-30",
        },
        use_aria2=False,
    )

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        logger.info("yt-dlp probe natija bermadi (%s), gallery-dl rejimiga o'tiladi: %s", url, exc)
        return ProbeResult(kind="collection", url=url)

    if not info:
        return ProbeResult(kind="collection", url=url)

    webpage_url = str(info.get("webpage_url") or url)
    if _is_explicit_story_or_photo_url(webpage_url):
        return ProbeResult(
            kind="collection",
            url=url,
            title=str(info.get("title") or "Media"),
            uploader=str(info.get("uploader") or info.get("channel") or ""),
        )

    if info.get("_type") in ("playlist", "multi_video"):
        entries = [e for e in (info.get("entries") or []) if e]
        extractor_lower = str(info.get("extractor_key") or info.get("extractor") or "").lower()
        playlist_count = int(info.get("playlist_count") or len(entries))

        if "instagram" in extractor_lower or playlist_count > 1 or len(entries) != 1:
            return ProbeResult(
                kind="collection",
                url=url,
                title=str(info.get("title") or "Albom"),
                uploader=str(info.get("uploader") or ""),
                platform=extractor_lower,
            )
        info = entries[0]

    ext = f".{str(info.get('ext') or '').lower()}"
    if ext in IMAGE_EXTENSIONS or ext in ANIMATION_EXTENSIONS:
        return ProbeResult(
            kind="collection",
            url=url,
            title=str(info.get("title") or "Rasm"),
            uploader=str(info.get("uploader") or ""),
        )

    formats = info.get("formats") or []
    has_video_stream = any(
        str(f.get("vcodec") or "none") != "none"
        and str(f.get("ext") or "").lower() not in ("mhtml", "jpg", "png", "webp")
        for f in formats
    ) or (not formats and ext in VIDEO_EXTENSIONS)

    extractor_name = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    if not has_video_stream and extractor_name not in AUDIO_ONLY_PLATFORMS:
        return ProbeResult(
            kind="collection",
            url=url,
            title=str(info.get("title") or "Karusel"),
            uploader=str(info.get("uploader") or ""),
        )

    qualities, best_size = _extract_quality_options(info)
    ranked_thumbs = _collect_ranked_thumbnails(info)
    title = str(info.get("title") or "Video").strip()
    uploader = str(
        info.get("uploader")
        or info.get("channel")
        or info.get("creator")
        or info.get("uploader_id")
        or ""
    ).strip()

    return ProbeResult(
        kind="video",
        url=url,
        title=title,
        uploader=uploader,
        duration=float(info["duration"]) if info.get("duration") else None,
        thumbnail_url=ranked_thumbs[0] if ranked_thumbs else info.get("thumbnail"),
        thumbnail_urls=ranked_thumbs,
        platform=str(info.get("extractor_key") or ""),
        qualities=qualities,
        single_stream_size=best_size,
    )


async def probe_media(url: str) -> ProbeResult:
    return await asyncio.to_thread(_probe_sync, url)


def _make_ydl_progress_hook(progress: ProgressState, phase_label: str):
    def hook(d: dict[str, Any]) -> None:
        status = d.get("status")
        if status == "downloading":
            progress.phase = phase_label
            downloaded = int(d.get("downloaded_bytes") or 0)
            total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
            progress.downloaded_bytes = downloaded
            progress.total_bytes = total

            if total > 0:
                progress.percent = min(99.9, (downloaded / total) * 100.0)
            elif d.get("fragment_count") and d.get("fragment_index"):
                frag_idx = int(d["fragment_index"])
                frag_cnt = max(1, int(d["fragment_count"]))
                progress.percent = min(99.9, (frag_idx / frag_cnt) * 100.0)

            progress.speed_bps = float(d.get("speed") or 0.0)
            eta = d.get("eta")
            progress.eta_seconds = int(eta) if isinstance(eta, (int, float)) else None
        elif status == "finished":
            progress.percent = 100.0
            progress.speed_bps = 0.0
            progress.eta_seconds = 0
            progress.phase = "⚙️ Fayl birlashtirilmoqda..."

    return hook


def probe_video_metadata(file_path: Path) -> tuple[int | None, int | None, float | None]:
    """ffprobe yordamida videoning width, height va duration qiymatlarini aniqlaydi."""
    cmd = [
        FFPROBE_BIN,
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,width,height:format=duration",
        "-of",
        "json",
        str(file_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None, None, None
        data = json.loads(proc.stdout)
        width: int | None = None
        height: int | None = None
        for stream in data.get("streams") or []:
            if stream.get("codec_type") == "video" and stream.get("width") and stream.get("height"):
                width = int(stream["width"])
                height = int(stream["height"])
                break
        dur_raw = (data.get("format") or {}).get("duration")
        duration = float(dur_raw) if dur_raw is not None else None
        return width, height, duration
    except Exception as exc:
        logger.warning("ffprobe xatosi (%s): %s", file_path, exc)
        return None, None, None


def generate_video_thumbnail(video_path: Path, out_jpg: Path) -> Path | None:
    """Telegram video pleerida oldindan ko'rish (preview) uchun kadr oladi."""
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-ss",
        "00:00:01",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-vf",
        "scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease",
        "-q:v",
        "4",
        str(out_jpg),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=20, check=False)
        if out_jpg.is_file() and out_jpg.stat().st_size > 0:
            return out_jpg
    except Exception:
        pass
    return None


def _download_thumbnail_jpg(
    thumbnail_urls: list[str] | str | None,
    out_dir: Path,
    max_dim: int | None = 600,
    filename: str = "cover.jpg",
) -> tuple[Path, int, int] | None:
    """
    Berilgan URL(lar)dan eng sifatli rasmni yuklab, tiniq JPEG ga o'tkazadi.
    max_dim=None bo'lsa, asl HD / 4K o'lchamini saqlab qoladi (Video Prevyu uchun).
    """
    if not thumbnail_urls:
        return None
    candidates = [thumbnail_urls] if isinstance(thumbnail_urls, str) else list(thumbnail_urls)

    raw_path = out_dir / "thumb_raw"
    jpg_path = out_dir / filename

    for url in candidates:
        if not url:
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=12) as resp:
                if resp.status != 200:
                    continue
                data = resp.read()
            # YouTube mavjud bo'lmagan maxresdefault uchun juda kichik ~1 KB rasm qaytarishi mumkin
            if len(data) < 2200 and len(candidates) > 1:
                continue
            raw_path.write_bytes(data)
            with Image.open(raw_path) as img:
                rgb = img.convert("RGB")
                if max_dim is not None:
                    rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                else:
                    w, h = rgb.size
                    if w + h > 9500:
                        scale = 9500.0 / float(w + h)
                        rgb = rgb.resize(
                            (max(1, int(w * scale)), max(1, int(h * scale))),
                            Image.Resampling.LANCZOS,
                        )
                final_w, final_h = rgb.size
                rgb.save(jpg_path, format="JPEG", quality=95)
            raw_path.unlink(missing_ok=True)
            if jpg_path.is_file() and jpg_path.stat().st_size > 0:
                return jpg_path, final_w, final_h
        except Exception as exc:
            logger.debug("Thumbnail urinishi o'tmadi (%s): %s", url, exc)
            continue

    raw_path.unlink(missing_ok=True)
    return None


def _download_preview_sync(probe: ProbeResult, task_dir: Path) -> PreviewResult:
    """
    Videoning eng yuqori sifatli (HD / MaxRes / 4K) prevyu rasmini yuklab oladi.
    Agar manbada tayyor prevyu URL bo'lmasa, videoni to'liq yuklamasdan FFmpeg orqali 1-soniyadan HD kadr kesib oladi.
    """
    candidates = probe.thumbnail_urls or ([probe.thumbnail_url] if probe.thumbnail_url else [])
    dl = _download_thumbnail_jpg(candidates, task_dir, max_dim=None, filename="preview_hd.jpg")
    if dl is not None:
        return PreviewResult(path=dl[0], width=dl[1], height=dl[2])

    # Zaxira: videoni to'liq yuklamasdan to'g'ridan-to'g'ri oqimdan 1 ta HD kadr olish
    opts = _base_ydl_opts(
        {
            "format": "bestvideo[height<=1080]/best[height<=1080]/best",
            "noplaylist": _is_youtube_single_watch_url(probe.url),
        },
        use_aria2=False,
    )
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(probe.url, download=False)
            if info and "entries" in info and info["entries"]:
                entries = [e for e in info["entries"] if e]
                if entries:
                    info = entries[0]
            stream_url = info.get("url") if info else None
    except Exception as exc:
        stream_url = None
        logger.debug("Prevyu kadr uchun stream URL olinmadi: %s", exc)

    if stream_url:
        out_jpg = task_dir / "preview_hd.jpg"
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-ss",
            "00:00:01",
            "-i",
            str(stream_url),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(out_jpg),
        ]
        subprocess.run(cmd, capture_output=True, timeout=25, check=False)
        if out_jpg.is_file() and out_jpg.stat().st_size > 0:
            with Image.open(out_jpg) as im:
                w, h = im.size
            return PreviewResult(path=out_jpg, width=w, height=h)

    raise DownloadError("Ushbu video uchun prevyu (muqova rasmi) topilmadi.")


async def download_video_preview(probe: ProbeResult, task_dir: Path) -> PreviewResult:
    return await asyncio.to_thread(_download_preview_sync, probe, task_dir)


def _download_video_sync(
    url: str,
    format_selector: str,
    task_dir: Path,
    progress: ProgressState,
    expected_size: int | None = None,
) -> Path:
    out_tmpl = str(task_dir / "video_%(id).40s.%(ext)s")
    no_playlist = _is_youtube_single_watch_url(url)

    extra_opts: dict[str, Any] = {
        "format": format_selector,
        "outtmpl": out_tmpl,
        "noplaylist": no_playlist,
        "merge_output_format": "mp4",
        "progress_hooks": [_make_ydl_progress_hook(progress, "📥 Video tezkor yuklanmoqda (16 oqim)...")],
    }
    # 250 MB dan kichik videolarda +faststart darhol yoziladi;
    # 1 GB+ ulkan fayllarda esa diskka ikkinchi marta 1 GB qayta yozib vaqt yo'qotmaydi!
    if not expected_size or expected_size < 250 * 1024 * 1024:
        extra_opts["postprocessor_args"] = {"merger": ["-movflags", "+faststart"]}

    opts = _base_ydl_opts(extra_opts)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise DownloadError("Video ma'lumotlarini yuklab bo'lmadi.")
            if "entries" in info and info["entries"]:
                entries = [e for e in info["entries"] if e]
                if entries:
                    info = entries[0]
            prepared = Path(ydl.prepare_filename(info))
    except yt_dlp.utils.DownloadError as exc:
        raise DownloadError(f"Videoni yuklab bo'lmadi: {exc}") from exc

    mp4_candidate = prepared.with_suffix(".mp4")
    if mp4_candidate.is_file():
        return mp4_candidate
    if prepared.is_file():
        return prepared

    candidates = sorted(
        (
            p
            for p in task_dir.iterdir()
            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
        ),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not candidates:
        raise DownloadError("Yuklangan video fayli topilmadi.")
    return candidates[0]


def _compress_480p_sync(
    input_path: Path,
    output_path: Path,
    total_duration: float | None,
    progress: ProgressState,
) -> Path:
    progress.phase = "📉 FFmpeg orqali 480p formatga siqilmoqda..."
    progress.percent = 0.0
    progress.downloaded_bytes = 0
    progress.total_bytes = 0
    progress.speed_bps = 0.0
    progress.eta_seconds = None

    if not total_duration:
        _, _, total_duration = probe_video_metadata(input_path)

    vf_expr = "scale='if(gt(iw,ih),-2,min(480,iw))':'if(gt(iw,ih),min(480,ih),-2)'"
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-i",
        str(input_path),
        "-vf",
        vf_expr,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        "-progress",
        "pipe:1",
        "-nostats",
        str(output_path),
    ]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    tail_logs: list[str] = []
    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("out_time_ms=") and total_duration and total_duration > 0:
            raw_val = line.split("=", 1)[1]
            if raw_val.isdigit():
                cur_sec = int(raw_val) / 1_000_000.0
                progress.percent = min(99.5, (cur_sec / total_duration) * 100.0)
        elif line.startswith("total_size="):
            raw_sz = line.split("=", 1)[1]
            if raw_sz.isdigit():
                progress.downloaded_bytes = int(raw_sz)
        elif "=" not in line:
            tail_logs.append(line)
            if len(tail_logs) > 25:
                tail_logs.pop(0)

    ret = proc.wait()
    if ret != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
        logger.error("FFmpeg 480p siqish xatosi: %s", "\n".join(tail_logs))
        raise DownloadError("Videoni 480p sifatga siqishda FFmpeg xatosi yuz berdi.")

    progress.percent = 100.0
    return output_path


def _split_large_video_sync(
    video_path: Path,
    task_dir: Path,
    progress: ProgressState,
    threshold_bytes: int | None = None,
    part_bytes: int | None = None,
    cover_urls: list[str] | None = None,
) -> list[VideoPart]:
    """
    Videoni ruxsat etilgan hajmdan (2 GB rejimida 1.9 GB -> 1.85 GB;
    oddiy 50 MB Bot API rejimida 49 MB -> ~44 MB) katta bo'lsa,
    FFmpeg (-c copy) orqali sifatini tushirmasdan avtomatik qismlarga (Part 1, Part 2...) bo'ladi.
    """
    if threshold_bytes is None:
        threshold_bytes = _cfg.EFFECTIVE_SPLIT_THRESHOLD_BYTES
    if part_bytes is None:
        part_bytes = _cfg.EFFECTIVE_SPLIT_PART_BYTES

    file_size = video_path.stat().st_size
    width, height, total_dur = probe_video_metadata(video_path)

    if file_size <= threshold_bytes:
        thumb_res = _download_thumbnail_jpg(cover_urls, task_dir, max_dim=320, filename="thumb_main.jpg")
        thumb = thumb_res[0] if thumb_res else generate_video_thumbnail(video_path, task_dir / "thumb_main.jpg")
        return [
            VideoPart(
                path=video_path,
                part_index=1,
                total_parts=1,
                width=width,
                height=height,
                duration=int(round(total_dur)) if total_dur else None,
                thumbnail_path=thumb,
            )
        ]

    if not total_dur or total_dur <= 1.0:
        raise DownloadError("Video davomiyligini aniqlab bo'lmadi (qismlarga bo'lish uchun zarur).")

    est_parts = max(2, math.ceil(file_size / part_bytes))
    progress.phase = f"✂️ Katta video ({format_bytes(file_size)}) sifatni buzmasdan qismlarga bo'linmoqda..."
    progress.percent = 0.0
    progress.downloaded_bytes = 0
    progress.total_bytes = file_size

    parts_dir = task_dir / "parts"
    parts_dir.mkdir(parents=True, exist_ok=True)

    raw_parts: list[tuple[Path, int | None, int | None, int | None, Path | None]] = []
    start_sec = 0.0
    idx = 1

    while start_sec < total_dur - 0.25:
        part_path = parts_dir / f"part_{idx:02d}.mp4"
        progress.detail = f"Part {idx} tayyorlanmoqda (~{est_parts} qismdan)..."
        progress.percent = min(99.0, (start_sec / total_dur) * 100.0)

        target_fs = part_bytes
        for retry_step in range(3):
            cmd = [
                FFMPEG_BIN,
                "-y",
                "-ss",
                f"{start_sec:.3f}",
                "-i",
                str(video_path),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-c",
                "copy",
                "-fs",
                str(target_fs),
                "-avoid_negative_ts",
                "make_zero",
                str(part_path),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0 or not part_path.is_file() or part_path.stat().st_size == 0:
                logger.error("FFmpeg splitter xatosi: %s", res.stderr[-500:])
                raise DownloadError(f"Videoni qismlarga bo'lishda xatolik (Part {idx}).")

            if not CAN_UPLOAD_2GB and part_path.stat().st_size > STANDARD_API_LIMIT_BYTES and retry_step < 2:
                target_fs = int(target_fs * 0.72)
                continue
            break

        p_w, p_h, p_dur = probe_video_metadata(part_path)
        if not p_dur or p_dur <= 0.2:
            part_path.unlink(missing_ok=True)
            break

        thumb = generate_video_thumbnail(part_path, parts_dir / f"thumb_{idx:02d}.jpg")
        raw_parts.append(
            (
                part_path,
                p_w or width,
                p_h or height,
                int(round(p_dur)),
                thumb,
            )
        )

        if start_sec + p_dur >= total_dur - 0.25:
            break

        start_sec += p_dur
        idx += 1
        if idx > 120:
            break

    if not raw_parts:
        raise DownloadError("Videoni qismlarga bo'lib bo'lmadi.")

    video_path.unlink(missing_ok=True)

    total_parts = len(raw_parts)
    progress.percent = 100.0
    progress.detail = f"Jami {total_parts} ta qism tayyorlandi."

    return [
        VideoPart(
            path=p[0],
            part_index=i,
            total_parts=total_parts,
            width=p[1],
            height=p[2],
            duration=p[3],
            thumbnail_path=p[4],
        )
        for i, p in enumerate(raw_parts, start=1)
    ]


async def process_video_request(
    probe: ProbeResult,
    action: str,
    task_dir: Path,
    progress: ProgressState,
) -> list[VideoPart]:
    def _work() -> list[VideoPart]:
        if action.startswith("q_"):
            res = int(action.split("_", 1)[1])
            opt = probe.qualities.get(res)
            selector = (
                opt.format_selector
                if opt
                else f"bestvideo[height<={res}]+bestaudio/best[height<={res}]/best"
            )
            est_sz = opt.approx_size if opt else probe.single_stream_size
            video_file = _download_video_sync(probe.url, selector, task_dir, progress, est_sz)
        elif action == "comp480":
            selector = "bestvideo[height<=720]+bestaudio/best[height<=720]/bestvideo+bestaudio/best"
            raw_video = _download_video_sync(probe.url, selector, task_dir, progress)
            compressed_path = task_dir / "video_480p.mp4"
            video_file = _compress_480p_sync(raw_video, compressed_path, probe.duration, progress)
            if raw_video != video_file:
                raw_video.unlink(missing_ok=True)
        else:
            selector = "bestvideo+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
            video_file = _download_video_sync(
                probe.url, selector, task_dir, progress, probe.single_stream_size
            )

        return _split_large_video_sync(
            video_file,
            task_dir,
            progress,
            cover_urls=probe.thumbnail_urls,
        )

    return await asyncio.to_thread(_work)


def _write_mp3_id3_tags(
    mp3_path: Path,
    title: str,
    artist: str,
    cover_jpg: Path | None,
) -> None:
    try:
        try:
            tags = ID3(str(mp3_path))
        except ID3NoHeaderError:
            tags = ID3()

        tags.delall("TIT2")
        tags.delall("TPE1")
        tags.add(TIT2(encoding=3, text=title))
        if artist:
            tags.add(TPE1(encoding=3, text=artist))

        if cover_jpg and cover_jpg.is_file():
            tags.delall("APIC")
            tags.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="Cover",
                    data=cover_jpg.read_bytes(),
                )
            )
        tags.save(str(mp3_path), v2_version=3)
    except Exception as exc:
        logger.warning("ID3 teglarini yozishda ogohlantirish: %s", exc)


def _extract_mp3_sync(
    probe: ProbeResult,
    task_dir: Path,
    progress: ProgressState,
) -> AudioResult:
    out_tmpl = str(task_dir / "audio_src.%(ext)s")
    no_playlist = _is_youtube_single_watch_url(probe.url)

    opts = _base_ydl_opts(
        {
            "format": "bestaudio/best",
            "outtmpl": out_tmpl,
            "noplaylist": no_playlist,
            "progress_hooks": [_make_ydl_progress_hook(progress, "🎵 Audio oqim yuklanmoqda...")],
        }
    )

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(probe.url, download=True)
            if not info:
                raise DownloadError("Audio ma'lumotlarini olib bo'lmadi.")
            if "entries" in info and info["entries"]:
                entries = [e for e in info["entries"] if e]
                if entries:
                    info = entries[0]
            src_path = Path(ydl.prepare_filename(info))
    except yt_dlp.utils.DownloadError as exc:
        raise DownloadError(f"Audioni yuklab bo'lmadi: {exc}") from exc

    if not src_path.is_file():
        files = [p for p in task_dir.iterdir() if p.is_file() and p.name.startswith("audio_src.")]
        if not files:
            raise DownloadError("Yuklangan audio manbasi topilmadi.")
        src_path = files[0]

    title = (probe.title or str(info.get("title") or "Audio")).strip()
    artist = (
        probe.uploader
        or str(info.get("artist") or info.get("uploader") or info.get("channel") or "Media Bot")
    ).strip()
    duration = probe.duration or (float(info["duration"]) if info.get("duration") else None)
    thumb_candidates = probe.thumbnail_urls or (
        [info["thumbnail"]] if info.get("thumbnail") else []
    )

    if not CAN_UPLOAD_2GB and duration and duration > 0:
        max_audio_bits = 45 * 1024 * 1024 * 8
        safe_kbps = int(max_audio_bits / float(duration) / 1000)
        if safe_kbps >= 320 and MP3_BITRATE.startswith("320"):
            bitrate = "320k"
        elif safe_kbps >= 192:
            bitrate = "192k"
        elif safe_kbps >= 128:
            bitrate = "128k"
        elif safe_kbps >= 96:
            bitrate = "96k"
        else:
            bitrate = "64k"
    else:
        bitrate = "192k" if (duration and duration > 2700) else MP3_BITRATE

    progress.phase = f"🎵 FFmpeg orqali MP3 ({bitrate}) formatga o'girilmoqda..."
    progress.percent = 95.0

    safe_name = sanitize_filename(f"{artist} - {title}" if artist else title)
    mp3_path = task_dir / "audio_track.mp3"

    cmd = [
        FFMPEG_BIN,
        "-y",
        "-i",
        str(src_path),
        "-vn",
        "-acodec",
        "libmp3lame",
        "-b:a",
        bitrate,
        "-metadata",
        f"title={title}",
        "-metadata",
        f"artist={artist}",
        str(mp3_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not mp3_path.is_file() or mp3_path.stat().st_size == 0:
        logger.error("FFmpeg MP3 xatosi: %s", res.stderr[-500:])
        raise DownloadError("FFmpeg yordamida MP3 ajratib olishda xatolik yuz berdi.")

    if src_path != mp3_path:
        src_path.unlink(missing_ok=True)

    cover_res = _download_thumbnail_jpg(thumb_candidates, task_dir, max_dim=600)
    cover_jpg = cover_res[0] if cover_res else None
    _write_mp3_id3_tags(mp3_path, title=title, artist=artist, cover_jpg=cover_jpg)

    if not duration:
        _, _, duration = probe_video_metadata(mp3_path)

    progress.percent = 100.0
    return AudioResult(
        path=mp3_path,
        title=title,
        performer=artist,
        display_filename=f"{safe_name}.mp3",
        duration=int(round(duration)) if duration else None,
        thumbnail_path=cover_jpg,
    )


async def extract_audio_mp3(
    probe: ProbeResult,
    task_dir: Path,
    progress: ProgressState,
) -> AudioResult:
    return await asyncio.to_thread(_extract_mp3_sync, probe, task_dir, progress)


def _normalize_image_for_telegram(img_path: Path, out_dir: Path, idx: int) -> Path:
    suffix = img_path.suffix.lower()
    needs_convert = suffix not in (".jpg", ".jpeg", ".png")
    file_size = img_path.stat().st_size

    try:
        with Image.open(img_path) as img:
            w, h = img.size
            if needs_convert or (w + h > 9500) or (file_size > 9_500_000):
                rgb = img.convert("RGB")
                if w + h > 9500:
                    scale = 9500.0 / float(w + h)
                    rgb = rgb.resize(
                        (max(1, int(w * scale)), max(1, int(h * scale))),
                        Image.Resampling.LANCZOS,
                    )
                out_jpg = out_dir / f"norm_{idx:04d}.jpg"
                rgb.save(out_jpg, format="JPEG", quality=92, optimize=True)
                return out_jpg
    except Exception as exc:
        logger.debug("Rasmni tekshirishda ogohlantirish (%s): %s", img_path, exc)

    return img_path


def _convert_gif_to_mp4(gif_path: Path, out_mp4: Path) -> Path | None:
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-i",
        str(gif_path),
        "-movflags",
        "+faststart",
        "-pix_fmt",
        "yuv420p",
        "-vf",
        "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "24",
        "-an",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, check=False)
    if res.returncode == 0 and out_mp4.is_file() and out_mp4.stat().st_size > 0:
        return out_mp4
    return None


def _collect_downloaded_files(folder: Path) -> list[Path]:
    if not folder.exists():
        return []
    allowed = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | ANIMATION_EXTENSIONS
    found = [
        p
        for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in allowed and p.stat().st_size > 0
    ]
    found.sort(key=lambda p: str(p.relative_to(folder)).lower())
    return found


def _run_ytdlp_collection(url: str, dest_dir: Path, progress: ProgressState) -> list[Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    opts = _base_ydl_opts(
        {
            "format": "bestvideo+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
            "outtmpl": str(dest_dir / "%(playlist_index|0001)04d_%(id).30s.%(ext)s"),
            "merge_output_format": "mp4",
            "playlistend": 40,
            "progress_hooks": [_make_ydl_progress_hook(progress, "📥 Media yuklanmoqda (yt-dlp)...")],
        }
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    return _collect_downloaded_files(dest_dir)


def _run_gallery_dl(url: str, dest_dir: Path, progress: ProgressState) -> list[Path]:
    progress.phase = "🖼 Rasm / Karusel yuklanmoqda (gallery-dl)..."
    progress.percent = 35.0
    dest_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable,
        "-m",
        "gallery_dl",
        "--dest",
        str(dest_dir),
        "--no-mtime",
        "--retries",
        "3",
        "-o",
        f"base-directory={dest_dir}",
        "-o",
        "filename={num:>04}.{extension}",
        "-o",
        f"headers.User-Agent={USER_AGENT}",
        "--range",
        "1-40",
    ]
    cookies = get_cookies_path()
    if cookies:
        cmd.extend(["--cookies", str(cookies)])
    cmd.append(url)

    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    files = _collect_downloaded_files(dest_dir)
    if not files and res.returncode != 0:
        logger.info("gallery-dl chiqishi (%s): %s", res.returncode, (res.stderr or res.stdout)[-400:])
    return files


def _fallback_tiktok_slideshow(url: str, dest_dir: Path) -> list[Path]:
    if "tiktok.com" not in url.lower():
        return []
    try:
        api_url = "https://www.tikwm.com/api/?" + urllib.parse.urlencode({"url": url, "hd": "1"})
        req = urllib.request.Request(api_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        data = payload.get("data") or {}
        images = data.get("images") or []
        if not images:
            return []
        dest_dir.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []
        for idx, img_url in enumerate(images[:35], start=1):
            img_req = urllib.request.Request(img_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(img_req, timeout=20) as img_resp:
                out_file = dest_dir / f"{idx:04d}_tiktok.jpg"
                out_file.write_bytes(img_resp.read())
                if out_file.stat().st_size > 0:
                    saved.append(out_file)
        return saved
    except Exception as exc:
        logger.debug("TikTok foto zaxira yuklash ishlamadi: %s", exc)
        return []


def _download_collection_sync(
    url: str,
    task_dir: Path,
    progress: ProgressState,
) -> list[CollectionItem]:
    files: list[Path] = []
    lower_url = url.lower()
    prefer_gallery_first = (
        ("instagram.com/p/" in lower_url)
        or ("/photo/" in lower_url and "tiktok.com" in lower_url)
        or ("pinterest." in lower_url or "pin.it/" in lower_url)
    )

    ytdlp_files: list[Path] = []
    if not prefer_gallery_first:
        try:
            ytdlp_files = _run_ytdlp_collection(url, task_dir / "ytdlp", progress)
        except Exception as exc:
            logger.info("yt-dlp collection xato berdi, gallery-dl ga o'tiladi: %s", exc)

    if not ytdlp_files or prefer_gallery_first:
        gdl_files = _run_gallery_dl(url, task_dir / "gdl", progress)
        files = gdl_files if len(gdl_files) >= len(ytdlp_files) else ytdlp_files
        if not files and prefer_gallery_first:
            try:
                files = _run_ytdlp_collection(url, task_dir / "ytdlp", progress)
            except Exception as exc:
                logger.info("Zaxira yt-dlp ham natija bermadi: %s", exc)
    else:
        files = ytdlp_files

    if not files and "tiktok.com" in lower_url:
        files = _fallback_tiktok_slideshow(url, task_dir / "tt_fallback")

    if not files:
        cookies_hint = (
            ""
            if get_cookies_path()
            else " (Yopiq/Story postlar uchun papkaga cookies.txt qo'shish tavsiya etiladi)."
        )
        raise DownloadError(f"Ushbu havoladan media topilmadi yoki yuklab bo'lmadi{cookies_hint}")

    progress.phase = "⚙️ Media fayllar Telegram uchun tayyorlanmoqda..."
    progress.percent = 90.0
    norm_dir = task_dir / "normalized"
    norm_dir.mkdir(parents=True, exist_ok=True)

    is_multi = len(files) > 1
    items: list[CollectionItem] = []

    for idx, fpath in enumerate(files, start=1):
        ext = fpath.suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            norm_img = _normalize_image_for_telegram(fpath, norm_dir, idx)
            items.append(CollectionItem(path=norm_img, media_type="photo"))
        elif ext in ANIMATION_EXTENSIONS:
            if is_multi:
                mp4_out = _convert_gif_to_mp4(fpath, norm_dir / f"anim_{idx:04d}.mp4")
                if mp4_out:
                    w, h, dur = probe_video_metadata(mp4_out)
                    items.append(
                        CollectionItem(
                            path=mp4_out,
                            media_type="video",
                            width=w,
                            height=h,
                            duration=int(round(dur)) if dur else None,
                        )
                    )
                else:
                    items.append(CollectionItem(path=fpath, media_type="animation"))
            else:
                items.append(CollectionItem(path=fpath, media_type="animation"))
        elif ext in VIDEO_EXTENSIONS:
            if fpath.stat().st_size > _cfg.EFFECTIVE_SPLIT_THRESHOLD_BYTES:
                split_parts = _split_large_video_sync(fpath, norm_dir, progress)
                for sp in split_parts:
                    items.append(
                        CollectionItem(
                            path=sp.path,
                            media_type="video",
                            width=sp.width,
                            height=sp.height,
                            duration=sp.duration,
                        )
                    )
            else:
                w, h, dur = probe_video_metadata(fpath)
                items.append(
                    CollectionItem(
                        path=fpath,
                        media_type="video",
                        width=w,
                        height=h,
                        duration=int(round(dur)) if dur else None,
                    )
                )

    progress.percent = 100.0
    return items


async def download_media_collection(
    url: str,
    task_dir: Path,
    progress: ProgressState,
) -> list[CollectionItem]:
    return await asyncio.to_thread(_download_collection_sync, url, task_dir, progress)


def cleanup_dir(path: Path) -> None:
    try:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    except Exception as exc:
        logger.warning("Vaqtinchalik papkani o'chirishda xato (%s): %s", path, exc)
