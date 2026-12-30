# 🚀 Universal Media Downloader Telegram Bot

**Python (`aiogram 3`, `yt-dlp`, `gallery-dl` va `FFmpeg`)** asosida qurilgan universal Telegram bot. Barcha asosiy ijtimoiy tarmoqlar va 1000+ saytlardan **video (4K gacha), rasm, foto-karusel, GIF, Story** yuklab beradi hamda videolardan **MP3 (ID3 teglari va muqovasi bilan)** ajratib oladi.

---

## 🌐 Qo'llab-quvvatlanadigan platformalar
- **Spotify** — Musiqa va **Phonk (Fonk)** treklari (`Slowed`, `Super Slowed`, `Sped Up`), Pleylistlar, Albomlar va Artist top treklari (`320kbps MP3` + asl Spotify `640x640` HD muqovasi bilan, API kalitisiz!)
- **YouTube** — Oddiy videolar (360p dan 4K / 2160p gacha, 1 soat+ uzun videolar) va Shorts
- **TikTok** — Suv belgisisiz (no-watermark) video, foto-karusel va Story
- **Instagram** — Reels, Post, Aralash Karusel (rasm+video), Story (`cookies.txt` bilan)
- **Pinterest** — HD rasm, GIF, video
- **Likee** — Suvsiz video
- **Snapchat** — Spotlight va Story
- **Facebook, X (Twitter), Threads, Reddit** va `yt-dlp` / `gallery-dl` qo'llab-quvvatlaydigan **1000+ saytlar**

---

## ✨ Asosiy imkoniyatlar
1. **Oldindan sifat tanlash**: Video havola yuborilganda darhol yuklamasdan, sarlavha, davomiylik va mavjud sifatlar (`360p`, `480p`, `720p`, `1080p`, `1440p (2K)`, `2160p (4K)`) hamda **taxminiy fayl hajmi (~MB/GB)** ni Inline tugmalarda chiqaradi.
2. **Yagona sifatli videolar uchun zaxira rejim**: Agar manbada faqat bitta sifat bo'lsa:
   - `🎬 Eng yuqori sifatda (Video)`
   - `📉 Pastroq sifatda (480p / Siqilgan)` — FFmpeg (`H.264`) orqali hajmini kichraytirish
   - `🎵 Faqat Audio (MP3)`
3. **MP3 + ID3 teglari**: Videodan audioni `320kbps` / `192kbps` sifatda ajratib, nom (`TIT2`), muallif (`TPE1`) va muqova rasmi (`APIC`) bilan yuboradi.
4. **Musiqa topish (Shazam) va Ijrochi / Qo'shiq qidiruvi (`music_service.py`)**:
   - Chatga qo'shiq yoki ijrochi nomini yozsangiz (masalan: `Konsta`, `Miyagi`), top 20 ta musiqani sahifalangan menyuda chiqarib, bir bosishda `320kbps` MP3 + ID3 muqovasi bilan yuklab beradi.
   - Instagram Reels, TikTok, Shorts yoki istalgan videoda **`🔍 Musiqani topish (Shazam)`** tugmasi orqali (hatto boshida nutq bo'lgan yoki `slowed+reverb` / `sped-up` qilingan videolarda ham!) fon musiqasini aniqlab, **to'liq original MP3** variantini hamda shu ijrochining boshqa musiqalarini chiqarib beradi.
   - To'g'ridan-to'g'ri ovozli xabar (`voice`), video yoki dumaloq video yuborilsa ham avtomatik Shazam qiladi.
5. **Rasm, Karusel va Story**: Avval `yt-dlp`, xato bersa yoki rasm/karusel bo'lsa avtomatik `gallery-dl` orqali yuklab, Telegram `MediaGroup` (albom, har bir guruhda max 10 tadan) ko'rinishida yuboradi.
5. **4K va 1.9 GB+ Splitter**:
   - `.env` faylida `LOCAL_API_URL` ko'rsatilsa, `is_local=True` rejimida `file://` URI orqali 2 GB gacha fayllarni to'g'ridan-to'g'ri uzatadi.
   - Agar video **1.9 GB** dan katta bo'lsa, FFmpeg (`-c copy`) orqali sifatini tushirmasdan **1.85 GB** lik qismlarga (`Part 1`, `Part 2`...) bo'lib ketma-ket yuboradi.
6. **Barqarorlik**:
   - `aiohttp` sessiya taymauti: **1800 soniya**
   - Asinxron navbat (`asyncio.Semaphore(2)` — bir vaqtda max 2 ta yuklash)
   - Jonli yuklash foizi (`%`), tezlik va qolgan vaqt ko'rsatkichi
   - Yuborilgach barcha vaqtinchalik fayllarni `finally` blokida avtomatik tozalash

---

## 📁 Loyiha tuzilmasi
- `main.py` — `aiogram 3` bot, handlerlar, navbat, jonli progress va Local API `file://` yuborish mantiqi
- `downloader.py` — `yt-dlp` + `gallery-dl` + `FFmpeg` (480p siqish, MP3 + ID3 ajratish, 1.85 GB lossless splitter)
- `keyboards.py` — Sifat tanlash va MP3 inline tugmalari
- `config.py` — `.env` konfiguratsiya va `FFmpeg`/`cookies.txt` avtomatik aniqlash
- `requirements.txt` — Python kutubxonalar ro'yxati
- `.env.example` — Muhit o'zgaruvchilari namunasi
- `Dockerfile` va `docker-compose.yml` — Bot + Local Telegram Bot API Server konteynerlari

---

## ⚙️ Ishga tushirish

### 1-usul: Lokal (Windows / Linux / macOS)
```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# .env ichiga BOT_TOKEN yozing
python main.py
```

### 2-usul: Docker Compose (Local Bot API Server bilan — 4K va 2 GB gacha videolar uchun tavsiya etiladi)
1. [my.telegram.org](https://my.telegram.org) saytidan `TELEGRAM_API_ID` va `TELEGRAM_API_HASH` oling.
2. `.env` faylida `BOT_TOKEN`, `TELEGRAM_API_ID` va `TELEGRAM_API_HASH` qiymatlarini to'ldiring.
3. Konteynerlarni ishga tushiring:
```bash
docker compose up -d --build
```

---

## 🍪 `cookies.txt` ulash (Instagram Story / Yopiq postlar uchun)
Brauzeringizdan **Netscape HTTP Cookie File** formatida eksport qilingan `cookies.txt` faylini loyiha asosiy papkasiga joylashtiring. Bot uni qayta ishga tushirmasdan ham avtomatik ravishda `yt-dlp` va `gallery-dl` ga ulaydi.
