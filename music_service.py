from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import shazamio_core
import yt_dlp
from aiohttp_retry import ExponentialRetry
from shazamio import HTTPClient, Shazam

from config import CAN_UPLOAD_2GB, FFMPEG_BIN, MP3_BITRATE
from downloader import (
    USER_AGENT,
    AudioResult,
    DownloadError,
    ProbeResult,
    ProgressState,
    _base_ydl_opts,
    _download_thumbnail_jpg,
    _make_ydl_progress_hook,
    _write_mp3_id3_tags,
    probe_video_metadata,
    sanitize_filename,
)

logger = logging.getLogger("music_service")

# YouTube sarlavhalaridagi ortiqcha shovqin so'zlarni tozalash (Remix/Slowed/Phonk/Live saqlanadi!)
_NOISE_PATTERNS = [
    r"\(\s*(?:official\s*)?(?:music\s*)?(?:hd\s*|4k\s*)?(?:video|audio|clip|visualizer|lyric[s]?\s*video|lyric[s]?|mv)\s*\)",
    r"\[\s*(?:official\s*)?(?:music\s*)?(?:hd\s*|4k\s*)?(?:video|audio|clip|visualizer|lyric[s]?\s*video|lyric[s]?|mv|premyera|премьера)\s*\]",
    r"\|\s*(?:premyera|премьера|official\s*video|klip|клип).*$",
    r"\b(?:official\s+music\s+video|official\s+video|official\s+audio|lyric\s+video)\b",
]
_GENERIC_SOUND_NAMES = (
    "original sound",
    "original audio",
    "оригинальный звук",
    "son original",
    "som original",
    "suono originale",
    "originalton",
    "audio original",
)

_LONG_QUERY_KEYWORDS = (
    "mix",
    "hour",
    "soat",
    "konsert",
    "concert",
    "full album",
    "albom",
    "set",
    "podcast",
    "playlist",
)

# Instagram / TikTok video-edit izohlaridan qo'shiq nomini tutib olish andozalari
_CAPTION_SONG_PATTERNS = [
    re.compile(
        r"(?:song|track|music|audio|sound|phonk|fonk|musiqa|qo'shiq|qoshiq|трек|музыка|песня)\s*(?:name)?\s*[:\-–—=]\s*([^\n\r#|]{3,75})",
        re.IGNORECASE,
    ),
    re.compile(r"🎵\s*[:\-–—]?\s*([A-Za-z0-9А-Яа-яЁёЎўҚқҒғҲҳ][^\n\r#|]{3,65})"),
]

# DSP filtrlari:
# 1) phonk_eq: CapCut +15dB bass-boost (<180Hz) shovqinini kesadi, 550Hz nutq bo'g'iqligini pasaytiradi va 2.4kHz Phonk cowbell/ohangini kuchaytiradi
_DSP_PHONK_EQ = (
    "highpass=f=180,lowpass=f=7200,"
    "equalizer=f=550:t=q:w=1.2:g=-5,"
    "equalizer=f=2400:t=q:w=1.0:g=5,"
    "dynaudnorm=f=120:g=9"
)
# 2) vocal_cancel: Stereo (L - R) markazdagi ovoz/nutqni (dialog, sharh, effekt) o'chirib, orqa fondagi stereo musiqani ajratadi
_DSP_VOCAL_CANCEL = (
    "pan=mono|c0=0.5*c0-0.5*c1,"
    "highpass=f=120,lowpass=f=7500,"
    "dynaudnorm=f=120:g=11"
)
# 3) vocal_cancel_phonk: Markazdagi nutqni o'chirish + 808 bass buzilishini kesish + Phonk cowbell kuchaytirish
_DSP_VOCAL_CANCEL_PHONK = (
    "pan=mono|c0=0.5*c0-0.5*c1,"
    "highpass=f=185,lowpass=f=7200,"
    "equalizer=f=2400:t=q:w=1.0:g=5,"
    "dynaudnorm=f=120:g=11"
)


@dataclass(slots=True)
class MusicTrack:
    video_id: str
    url: str
    title: str
    artist: str
    duration: int | None = None
    thumbnail_url: str | None = None
    is_spotify_lazy: bool = False  # Playlist/Albom ichidagi treklarni bosilganda tezkor yechish uchun

    @property
    def full_label(self) -> str:
        if self.artist:
            return f"{self.artist} — {self.title}"
        return self.title


@dataclass(slots=True)
class SpotifyEntity:
    kind: str  # "track", "playlist", "album", "artist"
    spotify_id: str
    canonical_url: str
    title: str
    subtitle: str = ""
    cover_url: str | None = None
    tracks: list[MusicTrack] = field(default_factory=list)


@dataclass
class ShazamMatch:
    title: str
    artist: str
    album: str = ""
    genre: str = ""
    release_year: str = ""
    cover_url: str | None = None
    shazam_url: str | None = None
    detected_mode: str = ""  # masalan: "Slowed / Edit", "Orqa fon (Nutq ortidan)"
    tracks: list[MusicTrack] = field(default_factory=list)


_SHAZAM_POOL: list[Shazam] = []
_SHAZAM_RR: int = 0


def get_shazam_client() -> Shazam:
    """
    20 daqiqalik cheksiz 429 kutishning oldini olish uchun qisqa retry_options (max 2 urinish)
    va bir nechta mintaqa (US, GB, DE, FR) bo'yicha navbatma-navbat ishlovchi Shazam klientlar puli.
    """
    global _SHAZAM_RR
    if not _SHAZAM_POOL:
        for country in ("US", "GB", "DE", "FR"):
            fast_http = HTTPClient(
                retry_options=ExponentialRetry(
                    attempts=2,
                    start_timeout=0.9,
                    max_timeout=2.5,
                    statuses={500, 502, 503, 504, 429},
                )
            )
            client = Shazam(endpoint_country=country, http_client=fast_http)
            client._owned_http_client = fast_http  # close() da yopilishi uchun
            _SHAZAM_POOL.append(client)

    chosen = _SHAZAM_POOL[_SHAZAM_RR % len(_SHAZAM_POOL)]
    _SHAZAM_RR += 1
    return chosen


async def close_shazam_client() -> None:
    while _SHAZAM_POOL:
        c = _SHAZAM_POOL.pop()
        try:
            await c.http_client.close()
        except Exception:
            pass
        try:
            await c.close()
        except Exception:
            pass


def normalize_music_query(query: str) -> str:
    """O'zbek tilidagi 'fonk' / 'fonklar' kabi so'rovlarni global qidiruvga moslaydi."""
    q = re.sub(r"\s+", " ", query.strip())
    q = re.sub(r"\bfonklar\b", "phonk", q, flags=re.IGNORECASE)
    q = re.sub(r"\bfonk\b", "phonk", q, flags=re.IGNORECASE)
    return q


_SPOTIFY_URL_HOSTS = ("open.spotify.com", "play.spotify.com", "spotify.link", "spoti.fi")
_SPOTIFY_PATH_RX = re.compile(
    r"spotify\.com/(?:intl-[a-zA-Z-]+/)?(?:embed/)?(track|album|playlist|artist)/([A-Za-z0-9]{15,30})"
)
_SPOTIFY_URI_RX = re.compile(r"^spotify:(track|album|playlist|artist):([A-Za-z0-9]{15,30})$")
_SPOTIFY_NEXT_DATA_RX = re.compile(
    r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
    re.DOTALL,
)
_VERSION_MODIFIERS = (
    "ultra slowed",
    "super slowed",
    "slowed",
    "sped up",
    "speed up",
    "nightcore",
    "instrumental",
    "remix",
    "vip",
    "extended",
)
_UNWANTED_EXTRA_MODS = (
    "slowed",
    "sped up",
    "speed up",
    "nightcore",
    "8d",
    "karaoke",
    "cover",
    "live",
)


def is_spotify_url(url: str) -> bool:
    raw = (url or "").strip()
    if _SPOTIFY_URI_RX.match(raw):
        return True
    try:
        host = urllib.parse.urlparse(raw).netloc.lower()
        return any(host == h or host.endswith(f".{h}") for h in _SPOTIFY_URL_HOSTS)
    except Exception:
        return False


def _parse_spotify_kind_and_id(url: str) -> tuple[str, str]:
    raw = url.strip()
    m_uri = _SPOTIFY_URI_RX.match(raw)
    if m_uri:
        return m_uri.group(1).lower(), m_uri.group(2)

    # Agar spotify.link yoki spoti.fi qisqa havola bo'lsa, redirect orqali asl manzilni ochamiz
    parsed = urllib.parse.urlparse(raw)
    if parsed.netloc.lower().endswith(("spotify.link", "spoti.fi")):
        req = urllib.request.Request(raw, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.geturl()
            parsed = urllib.parse.urlparse(raw)

    # Agar albom havolasida ?highlight=spotify:track:XXX bo'lsa va foydalanuvchi aynan trekni ulashgan bo'lsa
    qs = urllib.parse.parse_qs(parsed.query)
    for hl in qs.get("highlight", []):
        m_hl = _SPOTIFY_URI_RX.match(hl.strip())
        if m_hl and m_hl.group(1) == "track":
            return "track", m_hl.group(2)

    m_path = _SPOTIFY_PATH_RX.search(raw)
    if not m_path:
        raise DownloadError("Spotify havolasi noto'g'ri yoki qo'llab-quvvatlanmaydigan turda (track/playlist/album/artist yuboring).")
    return m_path.group(1).lower(), m_path.group(2)


def _extract_spotify_cover(entity: dict[str, Any], canonical_url: str) -> str | None:
    vis_images = (entity.get("visualIdentity") or {}).get("image") or []
    if isinstance(vis_images, list) and vis_images:
        best_img = max(
            (im for im in vis_images if isinstance(im, dict) and im.get("url")),
            key=lambda im: int(im.get("maxWidth") or 0) * int(im.get("maxHeight") or 0),
            default=None,
        )
        if best_img:
            return str(best_img["url"])

    cover_sources = (entity.get("coverArt") or {}).get("sources") or []
    if isinstance(cover_sources, list) and cover_sources:
        best_src = max(
            (s for s in cover_sources if isinstance(s, dict) and s.get("url")),
            key=lambda s: int(s.get("width") or 0) * int(s.get("height") or 0),
            default=None,
        )
        if best_src:
            return str(best_src["url"])

    try:
        oemb_u = "https://open.spotify.com/oembed?url=" + urllib.parse.quote(canonical_url, safe="")
        req = urllib.request.Request(oemb_u, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if data.get("thumbnail_url"):
            return str(data["thumbnail_url"])
    except Exception:
        pass
    return None


def _fetch_spotify_entity_sync(url: str) -> SpotifyEntity:
    """
    Hech qanday Spotify API kalitisiz (embed + oEmbed orqali) Spotify track, Phonk,
    album, playlist va artist ma'lumotlarini (640x640 HD muqova + aniq millisekund davomiylik) oladi.
    """
    kind, sp_id = _parse_spotify_kind_and_id(url)
    canonical_url = f"https://open.spotify.com/{kind}/{sp_id}"
    embed_url = f"https://open.spotify.com/embed/{kind}/{sp_id}"

    req = urllib.request.Request(
        embed_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            page_html = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        raise DownloadError(f"Spotify sahifasini o'qib bo'lmadi: {exc}") from exc

    m = _SPOTIFY_NEXT_DATA_RX.search(page_html)
    if not m:
        raise DownloadError("Spotify ma'lumotlarini ajratib bo'lmadi (havola yopiq yoki o'chirilgan).")

    try:
        payload = json.loads(m.group(1))
        entity = payload["props"]["pageProps"]["state"]["data"]["entity"]
    except Exception as exc:
        raise DownloadError("Spotify JSON ma'lumotlarini tahlil qilib bo'lmadi.") from exc

    cover_url = _extract_spotify_cover(entity, canonical_url)
    title = str(entity.get("title") or entity.get("name") or "Spotify").replace("\xa0", " ").strip()
    subtitle = str(entity.get("subtitle") or "").replace("\xa0", " ").strip()

    if kind == "track":
        artists_raw = entity.get("artists") or []
        artists = [
            str(a.get("name")).replace("\xa0", " ").strip()
            for a in artists_raw
            if isinstance(a, dict) and a.get("name")
        ]
        artist_str = ", ".join(artists) if artists else (subtitle or "Spotify Artist")
        dur_ms = int(entity.get("duration") or 0)
        dur_sec = int(round(dur_ms / 1000.0)) if dur_ms > 0 else None

        single_track = MusicTrack(
            video_id=f"sp_{sp_id}",
            url=canonical_url,
            title=title,
            artist=artist_str,
            duration=dur_sec,
            thumbnail_url=cover_url,
            is_spotify_lazy=True,
        )
        return SpotifyEntity(
            kind="track",
            spotify_id=sp_id,
            canonical_url=canonical_url,
            title=title,
            subtitle=artist_str,
            cover_url=cover_url,
            tracks=[single_track],
        )

    # Playlist, Album yoki Artist top treklari
    raw_list = entity.get("trackList") or []
    tracks: list[MusicTrack] = []
    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            continue
        t_title = str(item.get("title") or "").replace("\xa0", " ").strip()
        if not t_title:
            continue
        t_artist = str(item.get("subtitle") or subtitle or "").replace("\xa0", " ").strip()
        t_dur_ms = int(item.get("duration") or 0)
        t_dur_sec = int(round(t_dur_ms / 1000.0)) if t_dur_ms > 0 else None

        uri = str(item.get("uri") or "")
        item_id = uri.split(":")[-1] if uri.startswith("spotify:track:") else f"{sp_id}_{idx}"
        item_url = (
            f"https://open.spotify.com/track/{item_id}"
            if uri.startswith("spotify:track:")
            else f"{canonical_url}#track_{idx}"
        )
        tracks.append(
            MusicTrack(
                video_id=f"sp_{item_id}",
                url=item_url,
                title=t_title,
                artist=t_artist,
                duration=t_dur_sec,
                thumbnail_url=cover_url,
                is_spotify_lazy=True,
            )
        )

    if not tracks:
        raise DownloadError("Ushbu Spotify to'plamida ochiq treklar topilmadi.")

    return SpotifyEntity(
        kind=kind,
        spotify_id=sp_id,
        canonical_url=canonical_url,
        title=title,
        subtitle=subtitle,
        cover_url=cover_url,
        tracks=tracks,
    )


async def fetch_spotify_entity(url: str) -> SpotifyEntity:
    return await asyncio.to_thread(_fetch_spotify_entity_sync, url)


def _match_spotify_track_to_youtube_sync(sp_track: MusicTrack) -> MusicTrack:
    """
    Spotify treki (jumladan 35–95 soniyalik qisqa Brazilian Funk, Drift Phonk, Slowed,
    Super Slowed, Ultra Slowed, Sped Up versiyalari!) uchun aniq davomiylik va versiya
    bo'yicha eng mos YouTube / Topic master audio oqimini topadi.
    """
    if not sp_track.is_spotify_lazy:
        return sp_track

    primary_artist = sp_track.artist.split(",")[0].strip() if sp_track.artist else ""
    sp_title_lower = sp_track.title.lower()
    sp_dur = sp_track.duration

    queries = []
    if primary_artist:
        queries.append(f"{primary_artist} - {sp_track.title}")
    if sp_track.artist and sp_track.artist != primary_artist:
        queries.append(f"{sp_track.artist} - {sp_track.title}")
    if not queries:
        queries.append(sp_track.title)

    opts = _base_ydl_opts(
        {
            "extract_flat": True,
            "skip_download": True,
            "check_formats": False,
        },
        use_aria2=False,
    )

    candidates: list[dict[str, Any]] = []
    seen_vids: set[str] = set()

    for q_idx, q in enumerate(queries):
        fetch_n = 12 if q_idx == 0 else 8
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch{fetch_n}:{q}", download=False)
            for e in (info or {}).get("entries") or []:
                if isinstance(e, dict) and e.get("id") and e["id"] not in seen_vids:
                    seen_vids.add(e["id"])
                    candidates.append(e)
        except Exception as exc:
            logger.debug("Spotify->YT qidiruv ogohlantirishi (%s): %s", q, exc)
        if len(candidates) >= 8:
            break

    best_score = -10_000
    best_vid: str | None = None
    best_dur: int | None = sp_dur

    max_allowed_dur = max(900, (sp_dur or 300) + 180)
    primary_lower = primary_artist.lower()
    title_words = [w for w in re.findall(r"\w+", sp_title_lower) if len(w) >= 3]

    for idx, entry in enumerate(candidates):
        if entry.get("live_status") in ("is_live", "is_upcoming"):
            continue
        dur_raw = entry.get("duration")
        if not isinstance(dur_raw, (int, float)) or dur_raw <= 0:
            continue
        yt_dur = int(round(float(dur_raw)))
        # Qisqa Spotify Phonk intro/cut'lar 20s dan boshlanishi mumkin!
        if yt_dur < 15 or yt_dur > max_allowed_dur:
            continue

        raw_title = str(entry.get("title") or "").strip()
        if not raw_title or raw_title in ("[Deleted video]", "[Private video]"):
            continue
        yt_title_lower = raw_title.lower()
        yt_channel_lower = str(entry.get("channel") or entry.get("uploader") or "").lower()

        score = 60 - idx * 3

        # 1) Millisekund-aniqlikdagi Spotify davomiyligi bilan solishtirish (eng kuchli mezon!)
        if sp_dur and sp_dur > 0:
            diff = abs(yt_dur - sp_dur)
            if diff <= 2:
                score += 80
            elif diff <= 5:
                score += 60
            elif diff <= 12:
                score += 35
            elif diff <= 25:
                score += 10
            elif diff > 45:
                score -= 65

        # 2) Phonk / Edit versiya modifikatorlari (Slowed, Super Slowed, Ultra Slowed, Sped Up, Remix)
        for mod in _VERSION_MODIFIERS:
            if mod in sp_title_lower:
                if mod in yt_title_lower:
                    score += 45
                elif "slowed" in mod and "slowed" not in yt_title_lower:
                    score -= 40
                elif ("sped" in mod or "speed" in mod) and not (
                    "sped" in yt_title_lower or "speed" in yt_title_lower
                ):
                    score -= 40

        for unwanted in _UNWANTED_EXTRA_MODS:
            if unwanted not in sp_title_lower and unwanted not in primary_lower:
                if re.search(rf"\b{re.escape(unwanted)}\b", yt_title_lower):
                    score -= 45

        # 3) Rasmiy distribyutor (Topic) kanali — Spotify bilan aynan bitta studiya master fayli!
        if "- topic" in yt_channel_lower:
            score += 40
        if "official audio" in yt_title_lower:
            score += 18
        if primary_lower and (primary_lower in yt_channel_lower or primary_lower in yt_title_lower):
            score += 25
        if title_words:
            matched_w = sum(1 for w in title_words if w in yt_title_lower)
            score += int((matched_w / len(title_words)) * 25)

        if score > best_score:
            best_score = score
            best_vid = str(entry["id"])
            best_dur = yt_dur

    if not best_vid:
        raise DownloadError(
            f"Spotify treki uchun to'liq audio manba topilmadi: {sp_track.full_label}"
        )

    # Agar trekning o'zida alohida Spotify muqovasi bo'lmasa (masalan albom/playlist ichida), oEmbed'dan trekning shaxsiy muqovasini olamiz
    cover = sp_track.thumbnail_url
    if not cover and sp_track.url.startswith("https://open.spotify.com/track/"):
        cover = _extract_spotify_cover({}, sp_track.url)

    return MusicTrack(
        video_id=best_vid,
        url=f"https://www.youtube.com/watch?v={best_vid}",
        title=sp_track.title,
        artist=sp_track.artist,
        duration=sp_dur or best_dur,
        thumbnail_url=cover or f"https://i.ytimg.com/vi/{best_vid}/hqdefault.jpg",
        is_spotify_lazy=False,
    )


async def resolve_spotify_track_for_download(sp_track: MusicTrack) -> MusicTrack:
    return await asyncio.to_thread(_match_spotify_track_to_youtube_sync, sp_track)


def clean_music_title_and_artist(raw_title: str, raw_uploader: str = "") -> tuple[str, str]:
    """
    YouTube sarlavhasidan toza (artist, title) juftligini ajratib oladi.
    Masalan: 'Kordhell - Murder In My Mind (Official Audio)' -> ('Kordhell', 'Murder In My Mind').
    """
    cleaned = (raw_title or "Audio").strip()
    for pat in _NOISE_PATTERNS:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -–—|")

    uploader = (raw_uploader or "").strip()
    uploader = re.sub(r"\s*-\s*Topic$", "", uploader, flags=re.IGNORECASE).strip()
    uploader = re.sub(r"VEVO$", "", uploader, flags=re.IGNORECASE).strip()

    for sep in (" - ", " – ", " — ", " ~ "):
        if sep in cleaned:
            left, right = cleaned.split(sep, 1)
            left = left.strip(" \"'«»")
            right = right.strip(" \"'«»")
            if len(left) >= 2 and len(right) >= 2:
                return left, right

    return uploader or "Music", cleaned or (raw_title or "Audio").strip()


def _upgrade_apple_cover_url(url: str | None) -> str | None:
    if not url:
        return None
    return re.sub(r"/\d{2,4}x\d{2,4}(bb|cc)?\.(jpg|png|webp)", r"/1000x1000bb.jpg", url)


def _extract_song_hint_from_caption(description: str | None) -> str | None:
    if not description:
        return None
    for rx in _CAPTION_SONG_PATTERNS:
        m = rx.search(description)
        if m:
            candidate = m.group(1).strip(" .,-–—!?'\"«»")
            if len(candidate) >= 4 and not any(g in candidate.lower() for g in _GENERIC_SOUND_NAMES):
                return candidate
    return None


def _search_music_sync(query: str, max_results: int = 20) -> list[MusicTrack]:
    q_clean = normalize_music_query(query)
    if not q_clean:
        return []

    allow_long = any(kw in q_clean.lower() for kw in _LONG_QUERY_KEYWORDS)
    fetch_count = min(40, max(20, max_results + 15))

    opts = _base_ydl_opts(
        {
            "extract_flat": True,
            "skip_download": True,
            "check_formats": False,
        },
        use_aria2=False,
    )

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{fetch_count}:{q_clean}", download=False)
    except Exception as exc:
        logger.warning("Musiqa qidiruvida yt-dlp xatosi (%s): %s", q_clean, exc)
        return []

    entries = [e for e in ((info or {}).get("entries") or []) if isinstance(e, dict)]
    scored_tracks: list[tuple[int, MusicTrack]] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(entries):
        vid_id = str(entry.get("id") or "").strip()
        raw_url = str(entry.get("url") or "").strip()
        if not vid_id and not raw_url:
            continue
        if vid_id in seen_ids:
            continue

        if entry.get("live_status") in ("is_live", "is_upcoming"):
            continue

        dur_raw = entry.get("duration")
        dur = int(round(float(dur_raw))) if isinstance(dur_raw, (int, float)) and dur_raw > 0 else None
        if dur is None:
            continue

        # Brazilian Funk / Phonk treklar ko'pincha 45–95 soniya bo'ladi -> 25s dan boshlab ruxsat beramiz!
        if dur < 25:
            continue
        if not allow_long and dur > 900:
            continue

        raw_title = str(entry.get("title") or "").strip()
        if not raw_title or raw_title in ("[Deleted video]", "[Private video]"):
            continue

        raw_channel = str(entry.get("channel") or entry.get("uploader") or "").strip()
        artist, title = clean_music_title_and_artist(raw_title, raw_channel)

        url = (
            f"https://www.youtube.com/watch?v={vid_id}"
            if (vid_id and len(vid_id) == 11 and not raw_url.startswith("http"))
            else (raw_url if raw_url.startswith("http") else f"https://www.youtube.com/watch?v={vid_id}")
        )
        thumb = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg" if len(vid_id) == 11 else None

        score = 100 - idx
        if "- topic" in raw_channel.lower():
            score += 25
        if "official audio" in raw_title.lower():
            score += 15
        if 55 <= dur <= 420:
            score += 15

        seen_ids.add(vid_id or url)
        scored_tracks.append(
            (
                score,
                MusicTrack(
                    video_id=vid_id or str(idx),
                    url=url,
                    title=title,
                    artist=artist,
                    duration=dur,
                    thumbnail_url=thumb,
                ),
            )
        )

    scored_tracks.sort(key=lambda pair: pair[0], reverse=True)
    return [pair[1] for pair in scored_tracks[:max_results]]


async def search_music_tracks(query: str, max_results: int = 20) -> list[MusicTrack]:
    return await asyncio.to_thread(_search_music_sync, query, max_results)


def _has_usable_stereo_side(input_source: str, start_sec: float = 0.0) -> bool:
    """
    Faylda haqiqiy stereo ajralish (L != R) borligini 0.05 soniyada tekshiradi.
    Agar video mono (L == R) bo'lsa, L - R nolga aylanib qolmasligi uchun False qaytaradi.
    """
    cmd = [
        FFMPEG_BIN,
        "-v",
        "error",
        "-ss",
        f"{max(0.0, start_sec):.2f}",
        "-t",
        "6.0",
        "-i",
        input_source,
        "-vn",
        "-af",
        "pan=mono|c0=0.5*c0-0.5*c1",
        "-ar",
        "8000",
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=10, check=False)
        pcm = res.stdout
        if res.returncode != 0 or len(pcm) < 400:
            return False
        usable_len = len(pcm) - (len(pcm) % 2)
        samples = memoryview(pcm[:usable_len]).cast("h")
        step = max(1, len(samples) // 2000)
        sampled = samples[::step]
        mean_abs = sum(abs(s) for s in sampled) / max(1, len(sampled))
        return mean_abs > 95.0
    except Exception:
        return False


def _slice_wav_segment(
    input_source: str,
    out_wav: Path,
    start_sec: float,
    length_sec: float = 12.0,
    rate_multiplier: float = 1.0,
    dsp_filter: str | None = None,
) -> Path | None:
    """
    FFmpeg yordamida audio kesmani tayyorlaydi:
    - dsp_filter berilsa (masalan L-R nutqni o'chirish yoki Phonk cowbell EQ), avval stereo ustida qo'llaydi!
    - rate_multiplier != 1.0 bo'lsa, Slowed / Super-Slowed / Ultra-Slowed / Sped-Up effektini asl tezlikka qaytaradi!
    """
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-ss",
        f"{max(0.0, start_sec):.2f}",
        "-t",
        f"{max(2.5, length_sec):.2f}",
    ]
    if input_source.startswith(("http://", "https://")):
        cmd.extend(["-user_agent", USER_AGENT])
    cmd.extend(["-i", input_source, "-vn"])

    af_chain: list[str] = []
    if dsp_filter:
        af_chain.append(dsp_filter)
    if abs(rate_multiplier - 1.0) > 0.01:
        af_chain.append(
            f"aresample=16000,asetrate=16000*{rate_multiplier:.4f},aresample=16000"
        )

    if af_chain:
        cmd.extend(["-af", ",".join(af_chain)])

    cmd.extend(["-ac", "1", "-ar", "16000", "-f", "wav", str(out_wav)])

    try:
        res = subprocess.run(cmd, capture_output=True, timeout=25, check=False)
        if res.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 3500:
            return out_wav
    except Exception as exc:
        logger.debug("WAV kesishda ogohlantirish (%s): %s", out_wav.name, exc)
    return None


def _parse_shazam_response(payload: dict[str, Any]) -> ShazamMatch | None:
    track = payload.get("track")
    if not isinstance(track, dict):
        return None

    title = str(track.get("title") or "").strip()
    artist = str(track.get("subtitle") or "").strip()
    if not title:
        return None

    images = track.get("images") or {}
    cover = _upgrade_apple_cover_url(
        images.get("coverarthq") or images.get("coverart") or images.get("background")
    )
    genre = str((track.get("genres") or {}).get("primary") or "").strip()
    shazam_url = str(track.get("url") or "").strip() or None

    album = ""
    release_year = ""
    for section in track.get("sections") or []:
        if isinstance(section, dict) and section.get("type") == "SONG":
            for meta in section.get("metadata") or []:
                if not isinstance(meta, dict):
                    continue
                m_title = str(meta.get("title") or "").lower()
                m_text = str(meta.get("text") or "").strip()
                if m_title == "album" and m_text:
                    album = m_text
                elif m_title in ("released", "release date") and m_text:
                    release_year = m_text

    return ShazamMatch(
        title=title,
        artist=artist or "Unknown Artist",
        album=album,
        genre=genre,
        release_year=release_year,
        cover_url=cover,
        shazam_url=shazam_url,
    )


async def _recognize_wav_path(
    wav_path: Path,
    max_skew: float | None = 0.055,
) -> ShazamMatch | None:
    shazam = get_shazam_client()
    try:
        raw = await shazam.recognize(str(wav_path), max_skew=max_skew)
        return _parse_shazam_response(raw)
    except Exception as exc:
        logger.debug("Shazam recognize xatosi (%s): %s", wav_path.name, exc)
        return None


def _compute_edit_windows(duration: float | None) -> list[tuple[float, float, int]]:
    """
    Video-edit va Phonk'lar uchun maxsus mikro-oynalar (start_sec, length_sec, shazam_seg_sec).
    Qisqa (7–16s) Instagram editlarda boshidagi iqtibos/gapni tashlab, beat-drop qismini ham alohida tekshiradi!
    """
    if not duration or duration <= 6.5:
        return [(0.0, 6.5, 5)]

    if duration <= 16.0:
        # Masalan 11s Instagram edit: 1) To'liq, 2) Ikkinchi yarmi (beat drop!), 3) Birinchi yarmi, 4) Oxirgi 5.5s
        half_st = max(1.5, duration * 0.42)
        tail_st = max(2.0, duration - 5.5)
        raw = [
            (0.0, duration, min(10, max(4, int(duration) - 1))),
            (half_st, duration - half_st, 5),
            (0.0, min(6.5, duration * 0.58), 5),
            (tail_st, duration - tail_st, 4),
        ]
    elif duration <= 45.0:
        raw = [
            (min(2.5, duration * 0.12), 11.0, 8),
            (duration * 0.45, 9.0, 6),
            (duration * 0.70, min(9.0, duration * 0.30), 5),
            (0.0, 7.5, 5),
        ]
    elif duration <= 120.0:
        raw = [
            (4.0, 12.0, 9),
            (duration * 0.40, 11.0, 8),
            (duration * 0.72, 11.0, 8),
            (0.0, 8.0, 6),
        ]
    else:
        raw = [
            (min(20.0, duration * 0.18), 12.0, 10),
            (duration * 0.48, 12.0, 10),
            (duration * 0.75, 12.0, 10),
            (4.0, 10.0, 8),
        ]

    deduped: list[tuple[float, float, int]] = []
    for st, ln, seg in raw:
        if ln < 3.2:
            continue
        if all(not (abs(st - pst) < 1.2 and abs(ln - pln) < 1.5) for pst, pln, _ in deduped):
            deduped.append((st, ln, seg))
    return deduped


async def _run_batch_recognitions(
    specs: list[tuple[str, str, float, float, float, str | None, int, str]],
    work_dir: Path,
) -> ShazamMatch | None:
    """
    WAV kesmalarni parallel ravishda tayyorlab (0.08s), Shazam serveriga 429 rate-limitga
    tushmaslik uchun max 2 tadan navbat bilan yuboradi va birinchi aniq natija chiqishi bilan
    qolganlarini darhol to'xtatadi (early-exit)!
    """
    if not specs:
        return None

    # 1. Lokal FFmpeg kesishlarni parallel bajaramiz
    async def _prepare_one(
        sp: tuple[str, str, float, float, float, str | None, int, str]
    ) -> tuple[Path | None, str]:
        tag, src, st, ln, mult, dsp, _seg, mode_note = sp
        wav_p = work_dir / f"shz_{tag}.wav"
        sliced = await asyncio.to_thread(_slice_wav_segment, src, wav_p, st, ln, mult, dsp)
        return sliced, mode_note

    prepared = await asyncio.gather(*(_prepare_one(sp) for sp in specs))
    valid_wavs = [(p, note) for p, note in prepared if p is not None]
    if not valid_wavs:
        return None

    try:
        for idx, (wp, note) in enumerate(valid_wavs):
            if idx > 0:
                await asyncio.sleep(0.35)
            res = await _recognize_wav_path(wp, max_skew=0.055)
            if res is not None:
                if note:
                    res.detected_mode = note
                return res
    finally:
        for wp, _ in valid_wavs:
            wp.unlink(missing_ok=True)

    return None


async def recognize_music_from_source(
    source: str | Path,
    work_dir: Path,
    duration_hint: float | None = None,
    fallback_meta: tuple[str, str] | None = None,
    caption_hint: str | None = None,
) -> ShazamMatch | None:
    """
    5-qavatli "Video Edit & Phonk" chuqur Shazam tizimi:
    - 1-to'lqin: Standart + qisqa Beat-Drop mikro-oynalar (parallel, ~1.5s)
    - 2-to'lqin: L-R nutqni o'chirish (orqa fon ajratish) + Phonk Cowbell/808 De-Bass DSP (parallel, ~1.8s)
    - 3-to'lqin: 8 xil Phonk tezlik/ton setkasi — Slowed (0.85x), Heavy Slowed (0.78x),
                 Super Slowed (0.72x), Ultra Slowed (0.67x) va Sped-Up (1.09x..1.30x) + Phonk EQ!
    - 4-to'lqin: Stereo L-R nutq o'chirish + Slowed/Super-Slowed kombinatsiyasi (ham ustida gap bor, ham sekinlashtirilgan editlar uchun!)
    - 5-to'lqin: Platforma audio tegi va video izohidagi (Song: ... / Phonk: ...) yozuvlar tahlili.
    """
    src_str = str(source)
    dur = duration_hint
    if isinstance(source, Path) and source.is_file():
        _, _, probed_dur = await asyncio.to_thread(probe_video_metadata, source)
        if probed_dur:
            dur = probed_dur

    windows = _compute_edit_windows(dur)
    primary_win = windows[1] if len(windows) > 1 else windows[0]
    alt_win = windows[0]
    full_dur = dur or 15.0

    # 1-TO'LQIN (max 2 so'rov): Standart tezlik va Beat-Drop oynasi
    wave1_wins = [alt_win] if primary_win == alt_win else [alt_win, primary_win]
    wave1 = [
        (f"w1_{i}", src_str, st, ln, 1.0, None, seg, "")
        for i, (st, ln, seg) in enumerate(wave1_wins)
    ]
    match = await _run_batch_recognitions(wave1, work_dir)

    # 2-TO'LQIN (max 4 so'rov): Toza miksda Phonk / Edit tezlik setkasi (Slowed, Super-Slowed, Ultra-Slowed, Sped-Up)
    # Eslatma: mult > 1.0 tezlashtirganda WAV qisqarib qolmasligi uchun uzunroq kesma (12 * mult) olamiz!
    if match is None:
        base_st = 0.0 if full_dur <= 22.0 else primary_win[0]
        golden_speeds = [
            ("slw16", 1.16, "Slowed (~0.86x) edit"),
            ("slw31", 1.31, "Super Slowed (~0.76x) fonk/edit"),
            ("slw46", 1.46, "Ultra Slowed (~0.68x) fonk/edit"),
            ("spd84", 0.84, "Sped-Up (~1.19x) edit"),
        ]
        wave2 = [
            (f"w2_{tag}", src_str, base_st, min(full_dur, max(12.0, 12.5 * mult)), mult, None, 10, label)
            for tag, mult, label in golden_speeds
        ]
        match = await _run_batch_recognitions(wave2, work_dir)

    # 3-TO'LQIN (max 3 so'rov): Video-Edit nutq/shovqin o'chirgichi (L-R Vocal Cancel) + Phonk 808 De-Bass!
    # Ustida kino dialogi / sharh / baland ovoz gapirayotgan video-editlarning ORQA FONIDAGI fonkni ajratib topadi!
    if match is None:
        has_stereo_side = await asyncio.to_thread(_has_usable_stereo_side, src_str, primary_win[0])
        base_st = 0.0 if full_dur <= 20.0 else primary_win[0]
        if has_stereo_side:
            wave3 = [
                ("w3_vc1", src_str, base_st, min(full_dur, 14.0), 1.0, _DSP_VOCAL_CANCEL, 10, "Orqa fon (nutq ortidan ajratildi)"),
                ("w3_vcp", src_str, base_st, min(full_dur, 14.0), 1.0, _DSP_VOCAL_CANCEL_PHONK, 10, "Orqa fon Phonk (nutq ortidan)"),
                ("w3_vcs", src_str, base_st, min(full_dur, 16.0), 1.18, _DSP_VOCAL_CANCEL, 10, "Orqa fon + Slowed edit"),
            ]
        else:
            wave3 = [
                ("w3_peq1", src_str, primary_win[0], min(full_dur, 13.0), 1.0, _DSP_PHONK_EQ, 10, "Phonk / Bass-Edit filtri"),
                ("w3_peq2", src_str, base_st, min(full_dur, 15.0), 1.18, _DSP_PHONK_EQ, 10, "Phonk + Slowed filtri"),
            ]
        match = await _run_batch_recognitions(wave3, work_dir)

    # 5-TO'LQIN: Platforma audio tegi yoki video-edit izohidagi (Song: ... / Phonk: ...) ma'lumot
    if match is None and fallback_meta:
        fb_artist, fb_track = fallback_meta
        if fb_track and not any(g in fb_track.lower() for g in _GENERIC_SOUND_NAMES):
            match = ShazamMatch(
                title=fb_track.strip(),
                artist=fb_artist.strip() or "Music",
                detected_mode="Video audio tegi orqali",
            )

    if match is None:
        hint = _extract_song_hint_from_caption(caption_hint)
        if hint:
            h_artist, h_title = clean_music_title_and_artist(hint)
            match = ShazamMatch(
                title=h_title,
                artist=h_artist if h_artist != "Music" else "",
                detected_mode="Video izohidan topildi",
            )

    if match is None:
        return None

    search_q = f"{match.artist} - {match.title}" if match.artist else match.title
    match.tracks = await search_music_tracks(search_q, max_results=5)
    return match


def _prepare_url_audio_for_shazam_sync(
    url: str,
    duration_hint: float | None,
    work_dir: Path,
) -> tuple[str | Path, float | None, tuple[str, str] | None, str | None]:
    """
    URL dan Shazam uchun YUQORI SIFATLI STEREO audio oqimni (`bestaudio/best`) oladi —
    stereo kanallar saqlanishi L-R nutqni o'chirib orqa fondagi Phonk'ni ajratish uchun juda muhim!
    """
    out_tmpl = str(work_dir / "shz_src.%(ext)s")
    extra: dict[str, Any] = {
        "format": "bestaudio/best",
        "outtmpl": out_tmpl,
        "noplaylist": True,
        "playlist_items": "1",
        "check_formats": False,
    }
    if duration_hint and duration_hint > 480:
        start_cut = min(30.0, duration_hint * 0.15)
        extra["download_ranges"] = yt_dlp.utils.download_range_func(
            None, [(start_cut, start_cut + 65.0)]
        )

    dl_opts = _base_ydl_opts(extra, use_aria2=False)
    try:
        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise DownloadError("Musiqani aniqlash uchun audio oqimni olib bo'lmadi.")
            if "entries" in info and info["entries"]:
                entries = [e for e in info["entries"] if e]
                if entries:
                    info = entries[0]
            src_path = Path(ydl.prepare_filename(info))
    except Exception as exc:
        if "tiktok.com" in url.lower():
            try:
                api_u = "https://www.tikwm.com/api/?" + urllib.parse.urlencode({"url": url})
                req = urllib.request.Request(api_u, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = (
                        json.loads(resp.read().decode("utf-8", errors="replace")).get("data") or {}
                    )
                music_url = data.get("music") or (data.get("music_info") or {}).get("play")
                if music_url:
                    m_info = data.get("music_info") or {}
                    fb = (str(m_info.get("author") or ""), str(m_info.get("title") or ""))
                    return (
                        str(music_url),
                        float(m_info.get("duration") or 30.0),
                        fb,
                        str(data.get("title") or ""),
                    )
            except Exception:
                pass
        raise DownloadError(f"Videodan audio ajratib bo'lmadi: {exc}") from exc

    if not src_path.is_file():
        candidates = [p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("shz_src.")]
        if not candidates:
            raise DownloadError("Audio manba fayli topilmadi.")
        src_path = candidates[0]

    _, _, actual_dur = probe_video_metadata(src_path)
    dur = actual_dur or (float(info["duration"]) if info.get("duration") else duration_hint)
    fb_meta = (
        str(info.get("artist") or info.get("creator") or ""),
        str(info.get("track") or ""),
    )
    caption = str(info.get("description") or info.get("title") or "")
    return src_path, dur, fb_meta, caption


async def recognize_music_from_url(
    url: str,
    work_dir: Path,
    duration_hint: float | None = None,
) -> ShazamMatch | None:
    src, dur, fb_meta, caption = await asyncio.to_thread(
        _prepare_url_audio_for_shazam_sync, url, duration_hint, work_dir
    )
    return await recognize_music_from_source(
        src,
        work_dir=work_dir,
        duration_hint=dur,
        fallback_meta=fb_meta,
        caption_hint=caption,
    )


def _extract_background_instrumental_sync(
    probe: ProbeResult,
    work_dir: Path,
    progress: ProgressState,
) -> AudioResult:
    """
    Videoning o'zidan markazdagi nutq/gapni pasaytirib, ORQA FONDAGI musiqa / Phonk bitni
    (<135 Hz kuchli 808 bassni saqlagan holda!) alohida MP3 qilib ajratib beradi.
    Shazam bazasida yo'q bo'lgan eksklyuziv/underground edit fonklarini ham olish imkonini beradi!
    """
    out_tmpl = str(work_dir / "bg_src.%(ext)s")
    opts = _base_ydl_opts(
        {
            "format": "bestaudio/best",
            "outtmpl": out_tmpl,
            "noplaylist": True,
            "progress_hooks": [
                _make_ydl_progress_hook(progress, "🎼 Orqa fon audio oqimi yuklanmoqda...")
            ],
        }
    )

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(probe.url, download=True)
            if not info:
                raise DownloadError("Orqa fon audiosini yuklab bo'lmadi.")
            if "entries" in info and info["entries"]:
                entries = [e for e in info["entries"] if e]
                if entries:
                    info = entries[0]
            src_path = Path(ydl.prepare_filename(info))
    except Exception as exc:
        raise DownloadError(f"Audioni yuklab bo'lmadi: {exc}") from exc

    if not src_path.is_file():
        files = [p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("bg_src.")]
        if not files:
            raise DownloadError("Yuklangan audio manbasi topilmadi.")
        src_path = files[0]

    _, _, actual_dur = probe_video_metadata(src_path)
    duration = actual_dur or probe.duration or (
        float(info["duration"]) if info.get("duration") else None
    )

    has_stereo = _has_usable_stereo_side(str(src_path), 0.0)
    progress.phase = "🎛 Orqa fon musiqasi nutqdan tozalanmoqda (FFmpeg DSP)..."
    progress.percent = 92.0

    mp3_path = work_dir / "background_beat.mp3"
    base_title = (probe.title or str(info.get("title") or "Edit")).strip()
    clean_title = f"{base_title[:70]} (Orqa fon / Instrumental)"
    artist = (probe.uploader or str(info.get("uploader") or "Edit Audio")).strip()

    if has_stereo:
        # <135 Hz kuchli 808 Phonk bassni saqlab qoladi + >135 Hz markazdagi nutqni (L-R) kesib tashlaydi!
        filter_complex = (
            "[0:a]asplit=2[bass][high];"
            "[bass]lowpass=f=135,pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1[b];"
            "[high]highpass=f=135,pan=stereo|c0=c0-c1|c1=c1-c0[h];"
            "[b][h]amix=inputs=2:weights=1.15 1.45,dynaudnorm=f=150:g=9[out]"
        )
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-i",
            str(src_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "[out]",
            "-acodec",
            "libmp3lame",
            "-b:a",
            "320k",
            "-metadata",
            f"title={clean_title}",
            "-metadata",
            f"artist={artist}",
            str(mp3_path),
        ]
    else:
        # Mono manba bo'lsa: inson nutqi chastotalarini (600–1600 Hz) pasaytirib, bass va yuqori ohangni kuchaytiradi
        mono_af = (
            "equalizer=f=700:t=q:w=1.0:g=-8,"
            "equalizer=f=1450:t=q:w=1.0:g=-7,"
            "equalizer=f=85:t=q:w=0.9:g=4,"
            "equalizer=f=3200:t=q:w=1.0:g=3,"
            "dynaudnorm=f=150:g=9"
        )
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-i",
            str(src_path),
            "-vn",
            "-af",
            mono_af,
            "-acodec",
            "libmp3lame",
            "-b:a",
            "320k",
            "-metadata",
            f"title={clean_title}",
            "-metadata",
            f"artist={artist}",
            str(mp3_path),
        ]

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not mp3_path.is_file() or mp3_path.stat().st_size == 0:
        logger.error("Orqa fon DSP xatosi: %s", res.stderr[-400:])
        raise DownloadError("Orqa fon musiqasini ajratishda FFmpeg xatosi yuz berdi.")

    src_path.unlink(missing_ok=True)

    thumb_candidates = probe.thumbnail_urls or (
        [info["thumbnail"]] if info.get("thumbnail") else []
    )
    cover_res = _download_thumbnail_jpg(thumb_candidates, work_dir, max_dim=600, filename="bg_cover.jpg")
    cover_jpg = cover_res[0] if cover_res else None
    _write_mp3_id3_tags(mp3_path, title=clean_title, artist=artist, cover_jpg=cover_jpg)

    safe_disp = sanitize_filename(f"{base_title[:50]} - Orqa fon")
    progress.percent = 100.0
    return AudioResult(
        path=mp3_path,
        title=clean_title,
        performer=artist,
        display_filename=f"{safe_disp}.mp3",
        duration=int(round(duration)) if duration else None,
        thumbnail_path=cover_jpg,
    )


async def extract_background_instrumental_mp3(
    probe: ProbeResult,
    work_dir: Path,
    progress: ProgressState,
) -> AudioResult:
    return await asyncio.to_thread(_extract_background_instrumental_sync, probe, work_dir, progress)


def _download_track_mp3_sync(
    track: MusicTrack,
    work_dir: Path,
    progress: ProgressState,
    override_cover_url: str | None = None,
) -> AudioResult:
    """Tanlangan qo'shiqni to'liq studiya MP3 (320k/192k) + HD muqova + ID3v2.3 teglar bilan yuklaydi."""
    out_tmpl = str(work_dir / "music_raw.%(ext)s")
    opts = _base_ydl_opts(
        {
            "format": "bestaudio/best",
            "outtmpl": out_tmpl,
            "noplaylist": True,
            "progress_hooks": [_make_ydl_progress_hook(progress, "🎵 Musiqa yuklanmoqda...")],
        }
    )

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(track.url, download=True)
            if not info:
                raise DownloadError("Musiqani yuklab bo'lmadi.")
            if "entries" in info and info["entries"]:
                entries = [e for e in info["entries"] if e]
                if entries:
                    info = entries[0]
            src_path = Path(ydl.prepare_filename(info))
    except Exception as exc:
        raise DownloadError(f"Musiqa yuklashda xatolik: {exc}") from exc

    if not src_path.is_file():
        files = [p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("music_raw.")]
        if not files:
            raise DownloadError("Yuklangan musiqa manbasi topilmadi.")
        src_path = files[0]

    duration = (
        float(track.duration)
        if track.duration
        else (float(info["duration"]) if info.get("duration") else None)
    )

    if not CAN_UPLOAD_2GB and duration and duration > 0:
        max_audio_bits = 45 * 1024 * 1024 * 8
        safe_kbps = int(max_audio_bits / float(duration) / 1000)
        bitrate = (
            "320k"
            if (safe_kbps >= 320 and MP3_BITRATE.startswith("320"))
            else ("192k" if safe_kbps >= 192 else ("128k" if safe_kbps >= 128 else "96k"))
        )
    else:
        bitrate = "192k" if (duration and duration > 2700) else MP3_BITRATE

    progress.phase = f"🎼 MP3 ({bitrate}) tayyorlanmoqda..."
    progress.percent = 95.0

    mp3_path = work_dir / "song_full.mp3"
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
        f"title={track.title}",
        "-metadata",
        f"artist={track.artist}",
        str(mp3_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not mp3_path.is_file() or mp3_path.stat().st_size == 0:
        logger.error("FFmpeg musiqa MP3 xatosi: %s", res.stderr[-400:])
        raise DownloadError("MP3 formatga o'tkazishda FFmpeg xatosi yuz berdi.")

    if src_path != mp3_path:
        src_path.unlink(missing_ok=True)

    thumb_candidates = [
        u
        for u in (override_cover_url, track.thumbnail_url, info.get("thumbnail"))
        if isinstance(u, str) and u.startswith("http")
    ]
    cover_res = _download_thumbnail_jpg(
        thumb_candidates, work_dir, max_dim=640, filename="song_cover.jpg"
    )
    cover_jpg = cover_res[0] if cover_res else None
    _write_mp3_id3_tags(mp3_path, title=track.title, artist=track.artist, cover_jpg=cover_jpg)

    if not duration:
        _, _, duration = probe_video_metadata(mp3_path)

    safe_disp = sanitize_filename(
        f"{track.artist} - {track.title}" if track.artist else track.title
    )
    progress.percent = 100.0

    return AudioResult(
        path=mp3_path,
        title=track.title,
        performer=track.artist,
        display_filename=f"{safe_disp}.mp3",
        duration=int(round(duration)) if duration else None,
        thumbnail_path=cover_jpg,
    )


async def download_music_track_mp3(
    track: MusicTrack,
    work_dir: Path,
    progress: ProgressState,
    override_cover_url: str | None = None,
) -> AudioResult:
    return await asyncio.to_thread(
        _download_track_mp3_sync,
        track,
        work_dir,
        progress,
        override_cover_url,
    )
