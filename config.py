from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logger = logging.getLogger(__name__)


def resolve_ffmpeg_binaries() -> tuple[str, str]:
    """Locate ffmpeg and ffprobe from env, system PATH, or static-ffmpeg fallback."""
    env_ffmpeg = os.getenv("FFMPEG_PATH", "").strip()
    env_ffprobe = os.getenv("FFPROBE_PATH", "").strip()

    ffmpeg_bin = env_ffmpeg if (env_ffmpeg and Path(env_ffmpeg).exists()) else shutil.which("ffmpeg")
    ffprobe_bin = env_ffprobe if (env_ffprobe and Path(env_ffprobe).exists()) else shutil.which("ffprobe")

    if not ffmpeg_bin or not ffprobe_bin:
        try:
            import static_ffmpeg  # type: ignore

            static_ffmpeg.add_paths()
            ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg")
            ffprobe_bin = ffprobe_bin or shutil.which("ffprobe")
        except Exception as exc:
            logger.warning("static-ffmpeg orqali FFmpeg topilmadi: %s", exc)

    return ffmpeg_bin or "ffmpeg", ffprobe_bin or "ffprobe"


BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()

# 1-usul (2 GB gacha): Local Telegram Bot API Server (masalan: http://localhost:8081)
LOCAL_API_URL: str = os.getenv("LOCAL_API_URL", "").strip().rstrip("/")
IS_LOCAL_API: bool = bool(LOCAL_API_URL)

# 2-usul (Docker'siz Windows/Linux da 2 GB gacha bitta fayl yuborish): MTProto (my.telegram.org)
_raw_api_id = os.getenv("TELEGRAM_API_ID", "").strip()
TELEGRAM_API_ID: int | None = int(_raw_api_id) if _raw_api_id.isdigit() else None
TELEGRAM_API_HASH: str = os.getenv("TELEGRAM_API_HASH", "").strip()
HAS_MTPROTO_2GB: bool = bool(TELEGRAM_API_ID and TELEGRAM_API_HASH)

# Agar Local API yoki API_ID/API_HASH ulangan bo'lsa, bitta xabarda 2 GB gacha yubora oladi!
CAN_UPLOAD_2GB: bool = IS_LOCAL_API or HAS_MTPROTO_2GB

# Texnik barqarorlik sozlamalari
SESSION_TIMEOUT: int = int(os.getenv("SESSION_TIMEOUT", "1800"))  # 1800 soniya (30 daqiqa)
MAX_CONCURRENT_DOWNLOADS: int = max(1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2")))
CACHE_TTL_SECONDS: int = int(os.getenv("CACHE_TTL_SECONDS", "3600"))

# Fayl tizimi yo'llari
DOWNLOAD_DIR: Path = Path(os.getenv("DOWNLOAD_DIR", str(BASE_DIR / "downloads"))).resolve()
COOKIES_FILE: Path = Path(os.getenv("COOKIES_FILE", str(BASE_DIR / "cookies.txt"))).resolve()

# 2 GB rejimida bo'lish chegaralari (1.9 GB dan katta bo'lsa -> 1.85 GB qismlarga)
SPLIT_THRESHOLD_BYTES: int = int(float(os.getenv("SPLIT_THRESHOLD_GB", "1.9")) * 1_000_000_000)
SPLIT_PART_BYTES: int = int(float(os.getenv("SPLIT_PART_GB", "1.85")) * 1_000_000_000)

# Oddiy Bot API (50 MiB limit) rejimida xatolik chiqmasligi uchun avtomatik bo'lish chegaralari
STANDARD_API_LIMIT_BYTES: int = 49 * 1024 * 1024  # 49 MiB xavfsiz chegara (50 MiB limitdan past)
STANDARD_SPLIT_PART_BYTES: int = 44 * 1024 * 1024  # Keyframe oshishini hisobga olgan 44 MiB maqsad

EFFECTIVE_SPLIT_THRESHOLD_BYTES: int = (
    SPLIT_THRESHOLD_BYTES if CAN_UPLOAD_2GB else STANDARD_API_LIMIT_BYTES
)
EFFECTIVE_SPLIT_PART_BYTES: int = (
    SPLIT_PART_BYTES if CAN_UPLOAD_2GB else STANDARD_SPLIT_PART_BYTES
)

# Audio MP3 bitreyti (192k yoki 320k)
MP3_BITRATE: str = os.getenv("MP3_BITRATE", "320k").strip()

FFMPEG_BIN, FFPROBE_BIN = resolve_ffmpeg_binaries()


def get_cookies_path() -> Path | None:
    """Agar papkada bo'sh bo'lmagan cookies.txt mavjud bo'lsa, yo'lini qaytaradi."""
    try:
        if COOKIES_FILE.is_file() and COOKIES_FILE.stat().st_size > 0:
            return COOKIES_FILE
    except OSError:
        pass
    return None
