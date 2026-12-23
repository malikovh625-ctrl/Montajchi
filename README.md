# 🎬 Montajchi — Telegram bot + Mini App

Videoni qirqish, videodan MP3 ajratish, videoga musiqa qo'shish, siqish va format (9:16, 1:1, 16:9) hamda audio montaj (ulash, balandlik, tezlik, asta kuchayish/so'nish).

Foydalanuvchi bot ichida **Montajchi** sahifasini ochadi, fayl tanlaydi, server ffmpeg bilan ishlaydi va tayyor faylni bot chatga yuboradi.

## Fayllar
- `server.py` — bot (webhook) va Mini App serveri
- `montaj.py` — ffmpeg amallari
- `index.html` — Mini App sahifasi
- `requirements.txt`

## Render (Web Service)
- Build Command: `pip install -r requirements.txt`
- Start Command: `python server.py`
- Environment: `BOT_TOKEN`, `PYTHON_VERSION=3.12.7`
- `GEMINI_API_KEY` (ixtiyoriy, tavsiya): AI ovozni tinglab 3 qismni so'z va ohang bo'yicha ajratadi. Kalit: https://aistudio.google.com/apikey
- `ADMIN_IDS` (tavsiya): bot egasining Telegram ID si (botga /id yozing). Bir nechta bo'lsa vergul bilan. Shu odam yuklagan fon musiqa va qo'shiqlar botning doimiy bazasiga tushadi va hamma ishlatadi; boshqalarniki faqat o'z profilida.
- `DATABASE_URL` (MUHIM — olmoslar uchun): foydalanuvchilar balansi va to'lovlar shu Postgres bazasida saqlanadi. Usiz har deployda balanslar o'chib ketadi!
- `KARTA_RAQAM`, `KARTA_EGASI` (ixtiyoriy): to'lov kartasi (standart: kodda yozilgani). Paket narxlari server.py dagi `PAKETLAR`, montaj narxi `NARX`.
- `TG_API_ID`, `TG_API_HASH` (ixtiyoriy, tavsiya): 50 MB dan katta video/audio siqilmasdan, to'liq sifatda (2000 MB gacha) yuboriladi. https://my.telegram.org → API development tools
- `DATABASE_URL` (tavsiya): Neon Postgres manzili — umumiy qo'shiqlar bazasi doimiy saqlanadi (jadval: `mj_qoshiqlar`).
- `JAMENDO_CLIENT_ID` (ixtiyoriy): «Qo'shiqlar» bo'sh bo'lsa, litsenziyali (Creative Commons) qo'shiq internetdan olinadi. https://devportal.jamendo.com

## AI tabrik montaji
1. «Mening profilim → Fon musiqalarim»: fon musiqalar va qo'shiqlar yuklanadi. Fayllar Telegram'da saqlanadi, server qayta ishga tushsa ham yo'qolmaydi.
2. «Audio montaj → Audio yuklash»: tabrik ovozi yuklanadi.
3. «Montaj qilish»: ovoz 3 qismga ajratiladi (tanishuv, tabrik, she'r yoki yakun), har biriga boshqa fon musiqa qo'yiladi, ovoz chiqqanda musiqa pasayadi, oxirida qo'shiq ulanadi.

Webhook, menyu tugmasi va bot tavsifi ishga tushganda o'zi o'rnatiladi.

## Cheklovlar
- Har bir fayl 50 MB gacha, tayyor fayl ham 50 MB gacha (Telegram bot cheklovi).
- Bepul serverda bir vaqtda bitta ish bajariladi, qolganlari navbatda turadi.
