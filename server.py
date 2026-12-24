"""
Montajchi — Telegram bot + Mini App server (Render uchun).

Environment:
  BOT_TOKEN   — @BotFather bergan token (majburiy)
  PUBLIC_URL  — ixtiyoriy; Render'da RENDER_EXTERNAL_URL o'zi qo'yiladi
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import base64
import re
import shutil
import tempfile
import time
from urllib.parse import parse_qsl

from aiohttp import web, ClientSession, FormData, ClientTimeout

import montaj as M
import baza as B

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
# 50 MB dan katta fayllarni to'liq sifatda yuborish uchun (MTProto, 2000 MB gacha) — my.telegram.org dan olinadi
# Bot egasi(lar)ining Telegram ID si: ular yuklagan fon musiqa va qo'shiqlar botning umumiy bazasiga tushadi
ADMIN_IDS = {int(x) for x in re.findall(r"\d+", os.environ.get("ADMIN_IDS", "") or os.environ.get("ADMIN_ID", ""))}
B.ADMINLAR = ADMIN_IDS


def admin(uid):
    return bool(uid) and int(uid) in ADMIN_IDS


TG_API_ID = os.environ.get("TG_API_ID", "").strip()
TG_API_HASH = os.environ.get("TG_API_HASH", "").strip()
URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
PORT = int(os.environ.get("PORT", 10000))
API = f"https://api.telegram.org/bot{TOKEN}"
MAX_MB = 50                      # bitta faylning eng katta hajmi
TG_MAX = 49 * 1024 * 1024        # Telegram bot 50 MB gacha yubora oladi
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
JAMENDO_ID = os.environ.get("JAMENDO_CLIENT_ID", "").strip()
TG_YUKLASH_MAX = 20 * 1024 * 1024
# 50 MB dan katta tayyor fayllar shu yerda saqlanadi (Render Disk ulansa — SAQLASH_PAPKA=/var/data)
KATTA_PAPKA = os.environ.get("SAQLASH_PAPKA", "/tmp/montajchi_katta")
KATTA_KUN = 3  # bot Telegram'dan 20 MB gacha fayl yuklab oladi
MAXFIY = hashlib.sha256((TOKEN + "wh").encode()).hexdigest()[:32]
HERE = os.path.dirname(os.path.abspath(__file__))

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("montajchi")
NAVBAT = asyncio.Semaphore(1)    # bepul serverda bir vaqtda bitta ish
kutayotganlar = 0

SALOM = ("🎬 <b>Montajchi botga xush kelibsiz!</b>\n\n"
         "Audio va videolaringizni tez, oson va sifatli montaj qiling! 🚀 Sizga qulay xizmat va ajoyib natijalar tilaymiz. "
         "Botimizdan mamnuniyat bilan foydalaning! 🎧✨\n\n"
         "Boshlash uchun pastdagi tugmalardan foydalaning 👇")

VIDEO_MAX_MB = 512          # tayyor video shundan katta bo'lsa yuborilmaydi

# 💎 Olmoslar: montaj narxi va sotib olish paketlari (olmos, narx so'mda, bonus)
NARX = {"audio": 2, "video": 3}
PAKETLAR = [(20, 25000, 0), (40, 50000, 3), (80, 100000, 10), (160, 200000, 20),
            (320, 400000, 50), (640, 800000, 100), (1300, 1600000, 250)]
KARTA_RAQAM = re.sub(r"\D", "", os.environ.get("KARTA_RAQAM", "6262910042299313"))
KARTA_EGASI = os.environ.get("KARTA_EGASI", "Malikov Husan").strip()
BOT_TOLOV = {}              # uid -> {"paket": i, "vaqt": t} — botda chek kutilmoqda


def som(n):
    return (f"{n / 1e6:g} mln" if n >= 1_000_000 else f"{n // 1000} ming") + " so'm"


def karta_chiroyli():
    return " ".join(KARTA_RAQAM[i:i + 4] for i in range(0, len(KARTA_RAQAM), 4))


def paket_matn(i):
    o, n, b = PAKETLAR[i]
    return f"💎 {o} olmos" + (f" + {b} bonus" if b else "") + f" — {som(n)}"


def tolov_matni(i):
    return (f"<b>{paket_matn(i)}</b>\n\nTo'lovni shu kartaga o'tkazing:\n<code>{karta_chiroyli()}</code>\n"
            f"{KARTA_EGASI} ✅\n(Chekni ham yuboring)")


KUTISH_MATN = "⏳ Chekingiz yuborildi va tekshirilmoqda, tez orada xabar keladi!"


def qabul_matn(olmos, b):
    return (f"To'lov muvaffaqiyatli ✅\n\nSizga {olmos} ta olmos berildi — ulardan foydalanishingiz mumkin.\n"
            f"Olmoslar hisobi profilingizda ko'rinadi!\n\n💎 Hisobingizda: {b} olmos")


RAD_MATN = ("❌ To'lovingiz tasdiqlanmadi.\n\nChek noto'g'ri yoki to'lov topilmadi. "
            "Xato bo'lsa, chekni qaytadan yuboring yoki bot egasiga yozing.")


async def olmos_yech(uid, tur):
    """Montaj uchun to'lov: avval bepul bonus (2 audio, 1 video), keyin olmos.
    -> (yechildi, qoldi): yechildi = olmos soni yoki "bepul"; yetmasa (None, balans). Bot egasi uchun bepul."""
    if admin(uid):
        return 0, await B.balans(uid)
    if await B.bepul_ishlat(uid, tur, 1):
        return "bepul", await B.balans(uid)
    narx = NARX[tur]
    qoldi = await B.balans_yech(uid, narx)
    if qoldi is None:
        return None, await B.balans(uid)
    return narx, qoldi


def olmos_yetmadi(tur, balans):
    return web.json_response({"ok": False, "kod": "olmos", "kerak": NARX[tur], "balans": balans,
                              "xato": f"💎 Olmos yetarli emas: {'audio montaj' if tur == 'audio' else 'video'} uchun "
                                      f"{NARX[tur]} ta kerak, hisobingizda {balans} ta."})
VIDEO_MAX_DAQ = 40          # video uchun audio uzunligi chegarasi (daqiqa) — undan uzunini server ulgurmaydi

# 🎞 Bot orqali video montaj uchun rasm yig'ish: uid -> {"faol": bool, "rasmlar": [file_id], "vaqt": t}
BOT_RASM = {}
RASM_MAX = 150


# ---------------- Telegram ----------------
async def tg(session, method, **params):
    async with session.post(f"{API}/{method}", json=params) as r:
        d = await r.json()
        if not d.get("ok"):
            log.warning("%s: %s", method, d)
        return d


def fayl_nomi(nom, zaxira="montaj"):
    """Fayl nomi uchun xavfsiz qism: harf/raqam/bo'sh joy/-_ qoladi."""
    nom = os.path.splitext(str(nom or ""))[0] if re.search(r"\.[A-Za-z0-9]{2,4}$", str(nom or "")) else str(nom or "")
    nom = re.sub(r"[^\w\s\-ʻʼ'’]+", " ", nom).replace("_", " ")
    nom = re.sub(r"\s+", " ", nom).strip()[:60]
    return nom or zaxira


# ---------- 📦 Katta fayllar: Telethon (MTProto) orqali 2000 MB gacha ----------
_MT = {"c": None, "qulf": None, "xato": False}


async def mt_mijoz():
    """Bot nomidan MTProto ulanishi (bir marta ochiladi). TG_API_ID/HASH bo'lmasa yoki telethon yo'q bo'lsa — None."""
    if not (TG_API_ID and TG_API_HASH) or _MT["xato"]:
        return None
    if _MT["qulf"] is None:
        _MT["qulf"] = asyncio.Lock()
    async with _MT["qulf"]:
        c = _MT["c"]
        if c is not None and c.is_connected():
            return c
        try:
            from telethon import TelegramClient
            from telethon.sessions import StringSession
            c = TelegramClient(StringSession(), int(TG_API_ID), TG_API_HASH)
            await c.start(bot_token=TOKEN)
            _MT["c"] = c
            log.info("MTProto ulandi: katta fayllar to'liq sifatda yuboriladi")
            return c
        except ImportError:
            log.warning("telethon o'rnatilmagan — katta fayllar havola bilan yuboriladi")
            _MT["xato"] = True
        except Exception:
            log.exception("MTProto ulanmadi")
        return None


async def mt_yubor(user_id, path, turi, caption, nom, bz=None):
    """50 MB dan katta faylni to'liq sifatda yuboradi. Muvaffaqiyatli bo'lsa True."""
    c = await mt_mijoz()
    if not c:
        return False
    try:
        from telethon import types
        ma = await M.malumot(path)
        dur = int(ma.get("dur") or 0)
        ext = os.path.splitext(path)[1] or (".mp4" if turi == "video" else ".mp3")
        attr = [types.DocumentAttributeFilename(fayl_nomi(nom) + ext)]
        thumb = (bz or {}).get("thumb")
        if turi == "video":
            attr.append(types.DocumentAttributeVideo(duration=dur, w=ma.get("w") or 720, h=ma.get("h") or 1280,
                                                     supports_streaming=True))
        else:
            attr.append(types.DocumentAttributeAudio(duration=dur, title=fayl_nomi(nom)[:60],
                                                     performer=((bz or {}).get("ijrochi") or "Montajchi")[:60]))
        await c.send_file(types.InputPeerUser(int(user_id), 0), path, caption=caption[:1024], attributes=attr,
                          supports_streaming=(turi == "video"), thumb=thumb if thumb and os.path.exists(thumb) else None,
                          force_document=False)
        return True
    except Exception:
        log.exception("MTProto orqali yuborilmadi")
        return False


def izoh_bol(matn, chek=1024):
    """Telegram izohi 1024 belgigacha: uzun matnni (avto matn + she'r) xatboshi joyidan ikkiga bo'ladi -> (izoh, qoldiq)."""
    uz = lambda m: len(m.encode("utf-16-le")) // 2
    matn = matn or ""
    if uz(matn) <= chek:
        return matn, ""
    n = chek
    while uz(matn[:n]) > chek:
        n -= 1
    for belgi in ("\n\n", "\n", " "):
        k = matn.rfind(belgi, 0, n + 1)
        if k > n // 4:
            return matn[:k].rstrip(), matn[k:].strip()
    return matn[:n], matn[n:]


async def qoldiq_yubor(s, uid, qoldiq):
    """-> yuborilgan xabar raqami ro'yxati (bo'sh bo'lishi mumkin)"""
    if not qoldiq:
        return []
    r = await tg(s, "sendMessage", chat_id=uid, text=qoldiq[:4096])
    m = (r.get("result") or {}).get("message_id") if r.get("ok") else None
    return [m] if m else []


async def eski_ochir(s, uid, eski):
    """She'r qo'yilganda chatdagi eski (she'rsiz) nusxani o'chiradi — bitta tayyor audio qoladi."""
    for m in (eski if isinstance(eski, list) else [])[:8]:
        if isinstance(m, int):
            await tg(s, "deleteMessage", chat_id=uid, message_id=m)


def bezak_sozlama(soz):
    """Mini App sozlamasidan: matn (izoh), ijrochi, muqova {f, s} — tekshirilgan holda."""
    soz = soz if isinstance(soz, dict) else {}
    mq = soz.get("muqova")
    return {"matn": str(soz.get("matn") or "").strip()[:5000],
            "ijrochi": re.sub(r"\s+", " ", str(soz.get("ijrochi") or "")).strip()[:60],
            "muqova": mq if imzo_togri(mq) else None}


async def bezak_qoll(s, path, papka, nom, bz):
    """Audio faylga nom, ijrochi va muqova rasmini yozadi -> (yangi yo'l, {"ijrochi", "thumb"})."""
    import cv2
    rasm = thumb = None
    if bz.get("muqova"):
        try:
            rasm = await tg_yukla(s, bz["muqova"]["f"], papka, "muqova")
            im = cv2.imread(rasm)
            if im is not None:
                thumb = os.path.join(papka, "thumb.jpg")
                cv2.imwrite(thumb, cv2.resize(im, (320, 320), interpolation=cv2.INTER_AREA), [cv2.IMWRITE_JPEG_QUALITY, 85])
                rasm640 = os.path.join(papka, "muqova640.jpg")
                cv2.imwrite(rasm640, cv2.resize(im, (640, 640), interpolation=cv2.INTER_AREA), [cv2.IMWRITE_JPEG_QUALITY, 90])
                rasm = rasm640
            else:
                rasm = None
        except Exception:
            log.exception("Muqova")
            rasm = thumb = None
    ext = os.path.splitext(path)[1] or ".mp3"
    yangi = os.path.join(papka, "bz_" + fayl_nomi(nom) + ext)
    args = ["-i", path] + (["-i", rasm] if rasm else []) + ["-map", "0:a"] + (["-map", "1:v"] if rasm else [])
    args += ["-c", "copy", "-map_metadata", "-1", "-metadata", f"title={fayl_nomi(nom)}",
             "-metadata", f"artist={bz.get('ijrochi') or 'Montajchi'}", "-metadata", f"comment={time.time():.0f}"]
    if rasm:
        args += ["-disposition:v", "attached_pic", "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
    args += (["-id3v2_version", "3"] if ext == ".mp3" else []) + [yangi]
    kod, _ = await M.ishga(args, timeout=120)
    if kod == 0 and os.path.exists(yangi) and os.path.getsize(yangi) > 1000:
        oxir = os.path.join(papka, fayl_nomi(nom) + ext)
        os.replace(yangi, oxir)
        path = oxir
    else:
        path = nomli_nusxa(path, nom)
    return path, {"ijrochi": bz.get("ijrochi"), "thumb": thumb}


def nomli_nusxa(path, nom):
    """Faylni chiroyli nom bilan qayta nomlaydi (shu papkada) -> yangi yo'l."""
    yangi = os.path.join(os.path.dirname(path), fayl_nomi(nom) + os.path.splitext(path)[1])
    if yangi != path:
        os.replace(path, yangi)
    return yangi


async def tg_fayl(session, chat_id, path, turi, caption, bezak=None, mid=None):
    """bezak — {"ijrochi": str, "thumb": jpeg yo'li} (audio uchun: nom ostidagi yozuv va dumaloq rasm)."""
    bezak = bezak or {}
    method, field = ("sendVideo", "video") if turi == "video" else ("sendAudio", "audio")
    form = FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("caption", caption)
    if turi == "video":
        form.add_field("supports_streaming", "true")
    else:
        form.add_field("title", os.path.splitext(os.path.basename(path))[0][:60])
        form.add_field("performer", (bezak.get("ijrochi") or "Montajchi")[:60])
    thumb = bezak.get("thumb")
    tf = open(thumb, "rb") if thumb and os.path.exists(thumb) else None
    try:
        if tf:
            form.add_field("thumbnail", tf, filename="thumb.jpg", content_type="image/jpeg")
        with open(path, "rb") as f:
            form.add_field(field, f, filename=os.path.basename(path))
            async with session.post(f"{API}/{method}", data=form,
                                    timeout=ClientTimeout(total=600)) as r:
                d = await r.json()
    finally:
        if tf:
            tf.close()
    if not d.get("ok"):  # video bo'lib ketmasa, hujjat qilib yuboramiz
        form = FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("caption", caption)
        with open(path, "rb") as f:
            form.add_field("document", f, filename=os.path.basename(path))
            async with session.post(f"{API}/sendDocument", data=form,
                                    timeout=ClientTimeout(total=600)) as r:
                d = await r.json()
    if not d.get("ok"):
        return None
    m = d["result"]
    if mid is not None and m.get("message_id"):
        mid.append(m["message_id"])
    obj = m.get("audio") or m.get("video") or m.get("document") or {}
    return obj.get("file_id") or "ok"


def tekshir_initdata(init_data):
    """Telegram Mini App ma'lumotini tekshiradi -> user dict yoki None."""
    try:
        d = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None
    h = d.pop("hash", None)
    if not h:
        return None
    satr = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, satr.encode(), hashlib.sha256).hexdigest(), h):
        return None
    if time.time() - int(d.get("auth_date", 0)) > 86400:
        return None
    return json.loads(d.get("user", "{}")) or None


async def webhook(request):
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != MAXFIY:
        return web.Response(status=403)
    upd = await request.json()
    msg = upd.get("message") or {}
    chat = (msg.get("chat") or {}).get("id")
    matn = (msg.get("text") or "").strip()
    uid = (msg.get("from") or {}).get("id")
    shaxsiy = (msg.get("chat") or {}).get("type") == "private"
    if chat and matn.startswith(("/start", "/yordam", "/help")):
        if shaxsiy:
            tugma = {"text": "🎬 Montajchini ochish", "web_app": {"url": URL + "/"}}
        else:
            tugma = {"text": "🎬 Montajchini ochish", "url": URL + "/"}
        await tg(request.app["s"], "sendMessage", chat_id=chat, text=SALOM, parse_mode="HTML",
                 reply_markup={"inline_keyboard": [[tugma], [{"text": "🎞 Video montaj", "callback_data": "vm"}],
                                                   [{"text": "💎 Olmos sotib olish", "callback_data": "ol"},
                                                    {"text": "💎 Hisobim", "callback_data": "hisob"}]]})
    elif chat and shaxsiy and (matn.split("@")[0].lower() in ("/olmos", "/sotib") or matn == "💎 Olmos sotib olish"):
        await olmos_menyu(request.app["s"], chat, uid)
    elif chat and shaxsiy and (matn.split("@")[0].lower() in ("/hisob", "/balans") or matn == "💎 Hisobim"):
        await hisob_xabar(request.app["s"], chat, uid)
    elif chat and shaxsiy and uid in BOT_TOLOV and (
            msg.get("photo") or str((msg.get("document") or {}).get("mime_type", "")).startswith("image/")):
        await chek_keldi(request.app["s"], chat, msg)
    elif chat and shaxsiy and matn.split("@")[0].lower() in ("/id", "/myid"):
        await tg(request.app["s"], "sendMessage", chat_id=chat, parse_mode="HTML",
                 text=f"🆔 Sizning Telegram ID: <code>{uid}</code>" + ("\n👑 Siz bot egasisiz." if admin(uid) else ""))
    elif chat and shaxsiy and (matn.startswith(("/video", "/rasm")) or matn == "🎞 Video montaj"):
        await rasm_boshla(request.app["s"], chat, uid)
    elif chat and shaxsiy and matn.split("@")[0].lower() in ("/yuborildi", "/yoborildi", "/tayyor", "/tugadi"):
        await rasm_tugadi(request.app["s"], chat, uid)
    elif chat and shaxsiy and BOT_RASM.get(uid, {}).get("faol") and (
            msg.get("photo") or str((msg.get("document") or {}).get("mime_type", "")).startswith("image/")):
        await rasm_keldi(request.app["s"], chat, uid, msg)
    elif chat and any(msg.get(k) for k in ("voice", "audio", "video", "video_note", "document")):
        await fayl_keldi(request.app["s"], msg)
    elif chat and shaxsiy and msg.get("photo"):
        await tg(request.app["s"], "sendMessage", chat_id=chat,
                 text="🖼 Rasmlardan video qilish uchun avval «🎞 Video montaj» tugmasini bosing yoki /video buyrug'ini yuboring.")
    elif upd.get("callback_query"):
        cq = upd["callback_query"]
        dt, ss = cq.get("data") or "", request.app["s"]
        cchat = (cq.get("message") or {}).get("chat", {}).get("id")
        if dt == "vm":
            await tg(ss, "answerCallbackQuery", callback_query_id=cq["id"])
            await rasm_boshla(ss, cchat, cq["from"]["id"])
        elif dt == "ol":
            await tg(ss, "answerCallbackQuery", callback_query_id=cq["id"])
            await olmos_menyu(ss, cchat, cq["from"]["id"])
        elif dt == "hisob":
            await tg(ss, "answerCallbackQuery", callback_query_id=cq["id"])
            await hisob_xabar(ss, cchat, cq["from"]["id"])
        elif dt.startswith("pk:"):
            await paket_tanlandi(ss, cq)
        elif dt == "pkx":
            BOT_TOLOV.pop(cq["from"]["id"], None)
            await tg(ss, "answerCallbackQuery", callback_query_id=cq["id"], text="Bekor qilindi")
            await tg(ss, "editMessageReplyMarkup", chat_id=cchat, message_id=cq["message"]["message_id"],
                     reply_markup={"inline_keyboard": []})
        elif dt.startswith(("tq:", "tr:")):
            await tolov_tugma(ss, cq)
        else:
            await tugma_bosildi(request.app["s"], cq)
    return web.Response(text="ok")


async def rasm_boshla(s, chat, uid):
    eski = BOT_RASM.get(uid, {}).get("rasmlar") or []
    BOT_RASM[uid] = {"faol": True, "rasmlar": eski, "vaqt": time.time()}
    await tg(s, "sendMessage", chat_id=chat, parse_mode="HTML",
             text="🖼 <b>Rasmlarni yuboring</b>\n\nXohlagancha rasm yuborishingiz mumkin (bir nechtasini birdan ham).\n"
                  "Hammasini yuborib bo'lgach /yuborildi buyrug'ini bosing — rasmlar «Video yasash» bo'limiga qo'shiladi."
                  + (f"\n\nℹ️ Oldin yuborilgan {len(eski)} ta rasm ham saqlanib turibdi." if eski else ""),
             reply_markup={"keyboard": [[{"text": "/yuborildi"}]], "resize_keyboard": True, "one_time_keyboard": True})


async def rasm_keldi(s, chat, uid, msg):
    r = BOT_RASM[uid]
    if msg.get("photo"):
        fid = max(msg["photo"], key=lambda p: p.get("file_size") or p.get("width", 0) * p.get("height", 0))["file_id"]
    else:
        fid = msg["document"]["file_id"]
    if len(r["rasmlar"]) >= RASM_MAX:
        if len(r["rasmlar"]) == RASM_MAX:
            r["rasmlar"].append(None)   # ogohlantirish bir marta
            await tg(s, "sendMessage", chat_id=chat, text=f"⚠️ Ko'pi bilan {RASM_MAX} ta rasm. /yuborildi ni bosing.")
        return
    r["rasmlar"].append(fid)
    r["vaqt"] = time.time()


async def rasm_tugadi(s, chat, uid):
    r = BOT_RASM.get(uid) or {}
    rasmlar = [x for x in (r.get("rasmlar") or []) if x]
    if not rasmlar:
        await tg(s, "sendMessage", chat_id=chat, text="Hali rasm yuborilmadi. Avval «🎞 Video montaj» tugmasini bosib, rasmlarni yuboring.",
                 reply_markup={"remove_keyboard": True})
        return
    BOT_RASM[uid] = {"faol": False, "rasmlar": rasmlar, "vaqt": time.time()}
    await tg(s, "sendMessage", chat_id=chat, text=f"✅ {len(rasmlar)} ta rasm qabul qilindi!", reply_markup={"remove_keyboard": True})
    await tg(s, "sendMessage", chat_id=chat, parse_mode="HTML",
             text="🎞 Endi «Video yasash» bo'limini oching — rasmlar o'sha yerda turibdi. Audio tanlab, «Video tayyorlash»ni bosing.",
             reply_markup={"inline_keyboard": [[{"text": "🎬 Video yasashni ochish", "web_app": {"url": URL + "/?ekran=slaydshou"}}]]})


async def api_bot_rasmlar(request):
    """Mini App: botga yuborilgan rasmlarni oladi (olgach serverdan o'chiriladi, ilovada saqlanadi)."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    if not user:
        return web.json_response({"ok": False})
    r = BOT_RASM.get(user["id"]) or {}
    if r.get("faol"):
        return web.json_response({"ok": True, "rasmlar": [], "kutilmoqda": True})
    rasmlar = [x for x in (r.get("rasmlar") or []) if x]
    BOT_RASM.pop(user["id"], None)
    return web.json_response({"ok": True, "rasmlar": [{"f": f, "s": imzo(f)} for f in rasmlar]})


TOIFA_TUGMALAR = [("Tug'ilgan kun", "tugilgan"), ("Ona", "ona"), ("Dada", "dada"), ("Do'st", "dost"),
                  ("Amma, xola", "amma"), ("Amaki, tog'a", "amaki"), ("Turmush o'rtoq (ayol)", "ayol"),
                  ("Turmush o'rtoq (erkak)", "erkak"), ("O'g'il", "ogil"), ("Qiz", "qiz"),
                  ("Aka", "aka"), ("Uka", "uka"), ("Opa", "opa"), ("Singil", "singil")]


async def tugma_bosildi(s, cq):
    """Chatdagi qo'shiq ostidagi tugmalar: bazaga qo'shish va toifa tanlash.
    Qo'shiq ma'lumoti bot javob bergan asl xabardan (reply_to_message) olinadi."""
    data, msg = cq.get("data", ""), cq.get("message") or {}
    asl = msg.get("reply_to_message") or {}
    obj = asl.get("audio") or asl.get("document") or asl.get("voice") or {}
    if not obj.get("file_id"):
        await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="Qo'shiq topilmadi, uni qayta yuboring.")
        return
    nom = obj.get("title") or os.path.splitext(obj.get("file_name") or "Qo'shiq")[0]
    ijrochi = obj.get("performer") or ""
    if not ijrochi:
        for ajr in (" - ", " – ", " — "):
            if ajr in nom:
                ijrochi, nom = [y.strip() for y in nom.split(ajr, 1)]
                break
    if not admin((cq.get("from") or {}).get("id")):
        await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="Umumiy bazaga faqat bot egasi qo'sha oladi.")
        return
    try:
        if data == "fon" or data.startswith("fk:"):
            if data == "fon":
                await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="⏳ Saqlanmoqda, kayfiyati aniqlanmoqda…")
            papka = tempfile.mkdtemp(prefix="fon_")
            try:
                if data == "fon":
                    yol = await tg_yukla(s, obj["file_id"], papka, "fon")
                    kayf = await kayfiyat_aniqla(s, yol)
                else:
                    kayf = "kayfiyatli" if data == "fk:kayfiyatli" else "tasirli"
                await B.fon_qosh(obj["file_id"], nom[:120], kayf, int(obj.get("duration") or 0), cq["from"]["id"])
            finally:
                shutil.rmtree(papka, ignore_errors=True)
            kn = "😊 Kayfiyatli" if kayf == "kayfiyatli" else "🥺 Ta'sirli"
            boshqa = "tasirli" if kayf == "kayfiyatli" else "kayfiyatli"
            await tg(s, "editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], parse_mode="HTML",
                     text=f"✅ <b>{nom}</b> fon musiqalarga qo'shildi!\nKayfiyati: {kn}\n\n"
                          "Endi hamma foydalanuvchilarning montajida ishlatiladi.",
                     reply_markup={"inline_keyboard": [[{"text": ("Kayfiyatli 😊" if boshqa == "kayfiyatli" else "Ta'sirli 🥺")
                                                         + " deb o'zgartirish", "callback_data": "fk:" + boshqa}]]})
            if data != "fon":
                await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="✅ Saqlandi")
        elif data == "qosh":
            await B.qosh(obj["file_id"], nom[:120], ijrochi[:120], "boshqa", int(obj.get("duration") or 0), cq["from"]["id"])
            klav = [[{"text": t, "callback_data": "t:" + k} for t, k in TOIFA_TUGMALAR[i:i + 2]] for i in range(0, len(TOIFA_TUGMALAR), 2)]
            await tg(s, "editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], parse_mode="HTML",
                     text=f"✅ <b>{(ijrochi + ' — ' if ijrochi else '') + nom}</b> qo'shiqlar bazasiga qo'shildi!\n\n"
                          "Bu qo'shiq kimga mos? Toifasini tanlang — «Avto qo'shiq» uni shu tabriklarga qo'yadi 👇",
                     reply_markup={"inline_keyboard": klav})
            await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="✅ Bazaga qo'shildi")
        elif data.startswith("t:"):
            toifa = data[2:]
            await B.qosh(obj["file_id"], nom[:120], ijrochi[:120], toifa, int(obj.get("duration") or 0), cq["from"]["id"])
            await B.toifa_qoy(obj["file_id"], toifa)
            tnom = dict((k, t) for t, k in TOIFA_TUGMALAR).get(toifa, toifa)
            await tg(s, "editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], parse_mode="HTML",
                     text=f"✅ <b>{(ijrochi + ' — ' if ijrochi else '') + nom}</b>\nToifa: {tnom}\n\n"
                          "Endi bu qo'shiq «Qo'shiq tanlash» qidiruvida ham chiqadi.")
            await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text=f"Toifa: {tnom}")
    except Exception:
        log.exception("Tugma")
        await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="Xato yuz berdi, qayta urinib ko'ring.")


# ---------------- Ishlar ro'yxati (Tayyor montajlar uchun) ----------------
ISHLAR = {}   # ish_id -> {"uid", "holat": navbat|ishlanmoqda|tayyor|xato, "f", "turi", "izoh", "xato", "vaqt"}


def yangi_ish(uid):
    ish = os.urandom(6).hex()
    ISHLAR[ish] = {"uid": uid, "holat": "navbat", "vaqt": time.time()}
    eski = [k for k, v in ISHLAR.items() if time.time() - v["vaqt"] > 3 * 86400]
    for k in eski:
        ISHLAR.pop(k, None)
    return ish


TAKROR = {}   # bir xil so'rov ikki marta kelsa (WebView qayta yuborsa) — ikkinchi ish ochilmaydi


def takror_kalit(uid, params, yollar=()):
    h = hashlib.sha1(f"{uid}|{params}".encode())
    for y in yollar:
        try:
            with open(y, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
        except OSError:
            pass
    return h.hexdigest()


def takror_bormi(kalit):
    for k in [k for k, (_, t) in TAKROR.items() if time.time() - t > 900]:
        TAKROR.pop(k, None)
    x = TAKROR.get(kalit)
    if x and ISHLAR.get(x[0], {}).get("holat") not in (None, "xato"):
        return x[0]
    return None


def imzo(file_id):
    return hmac.new(TOKEN.encode(), file_id.encode(), hashlib.sha256).hexdigest()[:20]


# ---------------- Navbat ----------------
async def olmos_qaytar(s, user_id, rec):
    """Montaj bajarilmasa — yechilgan olmoslar qaytariladi."""
    n = rec.pop("olmos", 0) or 0
    if n == "bepul":
        await B.bepul_ishlat(user_id, rec.get("tur_ol", "audio"), -1)
        await tg(s, "sendMessage", chat_id=user_id, text="🎁 Bepul montajingiz qaytarildi — yana foydalanishingiz mumkin.")
        return
    if n:
        try:
            b = await B.balans_qosh(user_id, n)
            rec["qoldi"] = b
            await tg(s, "sendMessage", chat_id=user_id, text=f"💎 {n} ta olmos hisobingizga qaytarildi. Hisobingizda: {b} olmos")
        except Exception:
            log.exception("Olmos qaytarilmadi")


async def navbatda(app, user_id, ish_fn, papka, ish=None):
    """ish_fn() -> (fayl, turi, izoh). Bitta-bitta bajariladi, natija chatga yuboriladi."""
    global kutayotganlar
    s = app["s"]
    rec = ISHLAR.get(ish, {})
    try:
        async with NAVBAT:
            kutayotganlar -= 1
            rec["holat"] = "ishlanmoqda"
            rec.setdefault("foiz", 2)
            natija = await ish_fn()
            out, turi, toliq = natija[:3]
            caption, qoldiq = izoh_bol(toliq)          # sig'magan qismi audio ortidan alohida xabar bo'lib boradi
            bz = natija[3] if len(natija) > 3 else None
            rec["mb"] = round(os.path.getsize(out) / 1048576, 1)
            if turi == "video" and rec["mb"] > VIDEO_MAX_MB:
                raise M.MontajXato(f"Video hajmi {rec['mb']:.0f} MB chiqdi — {VIDEO_MAX_MB} MB dan oshgani uchun yuborilmadi. "
                                   "Qisqaroq audio tanlang.")
            katta = None
            if os.path.getsize(out) > TG_MAX:
                # to'liq sifatli faylni saqlab, havola beramiz; chatga 50 MB ga sig'adigan nusxa
                rec["bosqich"] = "Katta fayl saqlanmoqda"
                os.makedirs(KATTA_PAPKA, exist_ok=True)
                katta = os.urandom(12).hex() + os.path.splitext(out)[1]
                shutil.move(out, os.path.join(KATTA_PAPKA, katta))
                hajm = os.path.getsize(os.path.join(KATTA_PAPKA, katta)) / 1048576
                havola = f"{URL}/yukla/{katta}"
                rec.update(katta=katta, katta_mb=round(hajm, 1), katta_nom=os.path.splitext(os.path.basename(out))[0])
                # 1) Imkon bo'lsa — to'liq sifatda, siqmasdan (MTProto, 2000 MB gacha)
                rec["bosqich"] = "Katta fayl Telegram'ga yuklanmoqda"
                if await mt_yubor(user_id, os.path.join(KATTA_PAPKA, katta), turi, caption, rec["katta_nom"], bz):
                    await qoldiq_yubor(s, user_id, qoldiq)
                    rec.update(holat="tayyor", f="", turi=turi, izoh=toliq, foiz=100)
                    return
                # 2) Bo'lmasa — havola + 50 MB lik nusxa
                ilova = f"\n\n📥 To'liq sifat ({hajm:.0f} MB): {havola}\n(havola {KATTA_KUN} kun ishlaydi)"
                caption, qoldiq = izoh_bol(toliq, 1024 - len(ilova) - 4)
                caption += ilova
                kichik = None
                if turi == "video":
                    dur = (await M.malumot(os.path.join(KATTA_PAPKA, katta)))["dur"]
                    kichik = await M.hajmga_moslash(os.path.join(KATTA_PAPKA, katta), papka, dur)
                if kichik:
                    out = kichik
                else:
                    await tg(s, "sendMessage", chat_id=user_id, text=caption,
                             reply_markup={"inline_keyboard": [[{"text": "📥 To'liq faylni yuklab olish", "url": havola}]]})
                    await qoldiq_yubor(s, user_id, qoldiq)
                    rec.update(holat="tayyor", f="", turi=turi, izoh=toliq, foiz=100)
                    return
            mid = []
            fid = await tg_fayl(s, user_id, out, turi, caption, bz, mid)
            if not fid:
                raise M.MontajXato("Faylni yuborib bo'lmadi.")
            rec["mid"] = mid + await qoldiq_yubor(s, user_id, qoldiq)
            rec.update(holat="tayyor", f=fid if fid != "ok" else "", turi=turi, izoh=toliq, foiz=100)
    except M.MontajXato as e:
        rec.update(holat="xato", xato=str(e))
        await olmos_qaytar(s, user_id, rec)
        await tg(s, "sendMessage", chat_id=user_id, text=f"❌ {e}")
    except Exception:
        log.exception("Ishda xato")
        rec.update(holat="xato", xato="Kutilmagan xato")
        await tg(s, "sendMessage", chat_id=user_id, text="❌ Kutilmagan xato. Qaytadan urinib ko'ring.")
        await olmos_qaytar(s, user_id, rec)
    finally:
        shutil.rmtree(papka, ignore_errors=True)
        if rec.get("holat") == "tayyor" and rec.get("olmos") == "bepul":
            q = await B.bepul(user_id)
            await tg(s, "sendMessage", chat_id=user_id,
                     text=f"🎁 Bepul montajdan foydalanildi. Qolgan bepul: {q['audio']} ta audio · {q['video']} ta video\n"
                          f"💎 Hisobingizda: {rec.get('qoldi', 0)} olmos")
        elif rec.get("holat") == "tayyor" and rec.get("olmos"):
            await tg(s, "sendMessage", chat_id=user_id,
                     text=f"💎 Montaj uchun {rec['olmos']} ta olmos yechildi. Hisobingizda: {rec.get('qoldi', 0)} olmos")


# ---------------- Chatga yuborilgan fayl -> "Montaj qilish" tugmasi ----------------
async def fayl_keldi(s, msg):
    chat = msg["chat"]["id"]
    obj, nom = None, "Ovoz"
    for k, n in (("voice", "Ovozli xabar"), ("audio", None), ("video", None), ("video_note", "Dumaloq video"),
                 ("document", None)):
        if msg.get(k):
            obj, nom = msg[k], n or msg[k].get("file_name") or msg[k].get("title") or "Fayl"
            break
    if obj is None:
        return
    if msg.get("document") and not str(obj.get("mime_type", "")).startswith(("audio/", "video/")):
        await tg(s, "sendMessage", chat_id=chat, text="Montaj uchun audio, ovozli xabar yoki video yuboring 🎙")
        return
    if (obj.get("file_size") or 0) > TG_YUKLASH_MAX:
        await tg(s, "sendMessage", chat_id=chat, parse_mode="HTML",
                 text="Bu fayl 20 MB dan katta — Telegram bot uni o'qiy olmaydi.\n"
                      "Uni <b>Montajchi → Audio montaj → Audio yuklash</b> orqali yuboring (50 MB gacha).")
        return
    f = obj["file_id"]
    from urllib.parse import quote
    url = f"{URL}/?ovoz={quote(f)}&s={imzo(f)}&n={quote(nom[:40])}"
    tugma = ({"text": "🤖 Montaj qilish", "web_app": {"url": url}} if msg["chat"].get("type") == "private"
             else {"text": "🤖 Montaj qilish", "url": url})
    klaviatura = [[tugma]]
    qoshiqmi = bool(msg.get("audio")) or str(obj.get("mime_type", "")).startswith("audio/")
    egasi = admin((msg.get("from") or {}).get("id"))
    qoshiqmi = qoshiqmi and egasi and not msg.get("voice")   # musiqani faqat bot egasi qo'sha oladi
    if qoshiqmi:
        klaviatura = [[tugma], [{"text": "🎼 Fon musiqa sifatida saqlash", "callback_data": "fon"}],
                      [{"text": "🎤 Qo'shiq sifatida saqlash", "callback_data": "qosh"}]]
    await tg(s, "sendMessage", chat_id=chat, reply_to_message_id=msg["message_id"], parse_mode="HTML",
             text=(f"🎵 <b>{nom[:40]}</b> qabul qilindi!\n\n🤖 <b>Montaj qilish</b> — tabrik sifatida montaj qilinadi\n\n"
                   "Yoki botga saqlang (hamma foydalanuvchilar uchun):\n"
                   "🎼 <b>Fon musiqa</b> — tabrik ostida chaladi\n🎤 <b>Qo'shiq</b> — tabrik oxiriga qo'yiladi"
                   if qoshiqmi else
                   f"🎙 <b>{nom[:40]}</b> qabul qilindi!\n\n🤖 <b>Montaj qilish</b> — tabrik sifatida montaj qilinadi.\n"
                   "Boshlash uchun tugmani bosing 👇"),
             reply_markup={"inline_keyboard": klaviatura})


# ---------------- Montaj ishi ----------------
NOMLAR = {"qirqish": "✂️ Qirqildi", "mp3": "🎵 MP3 tayyor", "musiqa": "🎶 Musiqa qo'shildi",
          "format": "📐 Format tayyor", "audio": "🎧 Audio montaj tayyor"}


async def oddiy_ish(amal, p, fayllar, papka):
    if amal == "qirqish":
        out, turi = await M.qirqish(fayllar[0], papka, p.get("boshi"), p.get("oxiri"))
    elif amal == "mp3":
        out, turi = await M.mp3(fayllar[0], papka, p.get("sifat", "192"))
    elif amal == "musiqa":
        if len(fayllar) < 2:
            raise M.MontajXato("Video va musiqa faylini tanlang.")
        out, turi = await M.musiqa(fayllar[0], fayllar[1], papka, p.get("rejim", "aralash"),
                                   int(p.get("musiqa", 60)), int(p.get("asl", 100)))
    elif amal == "format":
        out, turi = await M.format_siqish(fayllar[0], papka, p.get("nisbat", "asl"),
                                          p.get("joylash", "kesish"), p.get("sifat", "orta"))
    elif amal == "audio":
        out, turi = await M.audio_montaj(fayllar, papka, int(p.get("baland", 100)),
                                         float(p.get("fade_in", 0)), float(p.get("fade_out", 0)),
                                         int(p.get("tezlik", 100)))
    else:
        raise M.MontajXato("Noma'lum amal.")
    return out, turi, f"{NOMLAR[amal]} · Montajchi 🎬"


async def formani_oqi(request, papka, max_fayl=6, max_mb=MAX_MB):
    """multipart: fayllar papkaga yoziladi -> (fayllar[(path, asl_nom)], maydonlar, user)"""
    fayllar, maydon = [], {}
    reader = await request.multipart()
    async for part in reader:
        if part.filename:
            if len(fayllar) >= max_fayl:
                raise web.HTTPBadRequest(text=f"Ko'pi bilan {max_fayl} ta fayl.")
            ext = os.path.splitext(part.filename)[1][:6] or ".bin"
            path = os.path.join(papka, f"in{len(fayllar)}{ext}")
            hajm = 0
            with open(path, "wb") as f:
                while chunk := await part.read_chunk(1 << 16):
                    hajm += len(chunk)
                    if hajm > max_mb * 1048576:
                        raise web.HTTPBadRequest(text=f"«{part.filename}» {max_mb} MB dan katta.")
                    f.write(chunk)
            fayllar.append((path, part.filename))
        else:
            maydon[part.name] = (await part.text())[:200000]
    user = tekshir_initdata(maydon.get("initData", ""))
    if not user:
        raise web.HTTPUnauthorized(text="Ilovani Telegram bot ichidan oching.")
    return fayllar, maydon, user


def xato_javob(e):
    if isinstance(e, web.HTTPException):
        return web.json_response({"ok": False, "xato": e.text})
    log.exception("So'rovda xato")
    return web.json_response({"ok": False, "xato": "Yuklashda xato."})


# ---------------- Fon musiqalarim (fayllar Telegram'da saqlanadi) ----------------
async def api_musiqa(request):
    papka = tempfile.mkdtemp(prefix="mm_")
    try:
        fayllar, maydon, user = await formani_oqi(request, papka, max_fayl=20, max_mb=20)
        if not fayllar:
            raise web.HTTPBadRequest(text="Musiqa tanlanmadi.")
        s, natija = request.app["s"], []
        for path, nom in fayllar:
            m = await M.malumot(path)
            if not m["audio"]:
                natija.append({"xato": f"«{nom}» audio emas"})
                continue
            d = await tg_saqla(s, user["id"], path, nom)
            if d:
                d["d"] = round(m["dur"])
                egasi = admin(user["id"]) and maydon.get("tur") != "bosh"      # boshlang'ich musiqa — faqat o'z sozlamasida
                if maydon.get("tur", "fon") == "fon":
                    d["k"] = await kayfiyat_aniqla(s, path)
                    if egasi:      # bot egasi yuklagan fon — hamma uchun, doimiy bazada
                        await B.fon_qosh(d["f"], d["n"], d["k"], d["d"], user["id"])
                elif egasi:
                    try:
                        q_nom, q_ijr = await meta(path)
                        await B.qosh(d["f"], q_nom or d["n"], q_ijr, "boshqa", round(m["dur"]), user["id"])
                    except Exception:
                        log.exception("Bazaga qo'shiq")
                d["umumiy"] = egasi
                d["s"] = imzo(d["f"])
                natija.append(d)
            else:
                natija.append({"xato": f"«{nom}» saqlanmadi"})
        return web.json_response({"ok": True, "musiqalar": natija})
    except Exception as e:
        return xato_javob(e)
    finally:
        shutil.rmtree(papka, ignore_errors=True)


async def tg_saqla(s, chat_id, path, nom, hujjat=False):
    """Faylni foydalanuvchi chatiga yuborib file_id oladi, xabarni o'chiradi (chat toza qoladi)."""
    usullar = (("sendDocument", "document"),) if hujjat else (("sendAudio", "audio"), ("sendDocument", "document"))
    for method, field in usullar:
        form = FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("disable_notification", "true")
        if field == "audio":
            form.add_field("title", os.path.splitext(nom)[0][:60])
        with open(path, "rb") as f:
            form.add_field(field, f, filename=nom)
            async with s.post(f"{API}/{method}", data=form, timeout=ClientTimeout(total=300)) as r:
                d = await r.json()
        if d.get("ok"):
            msg = d["result"]
            obj = msg.get("audio") or msg.get("document") or msg.get("voice") or msg.get("video") or {}
            # yuborilgan nusxa chatda qolmasin — har doim o'chiramiz (bo'lmasa bir marta qayta urinamiz)
            for _ in range(2):
                r = await tg(s, "deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
                if r.get("ok"):
                    break
                await asyncio.sleep(1)
            if obj.get("file_id"):
                return {"f": obj["file_id"], "n": os.path.splitext(nom)[0][:60]}
            return None
    return None


async def manba_saqla(s, uid, path, nom, hujjat=False):
    """Asl faylni qayta montaj uchun Telegram'da saqlaydi -> {"f", "s"} yoki None (20 MB dan katta bo'lsa)."""
    try:
        if os.path.getsize(path) > TG_YUKLASH_MAX:
            return None
        d = await tg_saqla(s, uid, path, nom, hujjat)
        return {"f": d["f"], "s": imzo(d["f"])} if d else None
    except Exception:
        log.exception("Manbani saqlash")
        return None


def imzo_togri(x):
    return isinstance(x, dict) and x.get("f") and hmac.compare_digest(imzo(x["f"]), str(x.get("s", "")))


async def tg_yukla(s, file_id, papka, nom):
    d = await tg(s, "getFile", file_id=file_id)
    if not d.get("ok"):
        raise M.MontajXato("Faylni Telegram'dan olib bo'lmadi. Uni qayta yuboring.")
    fp = d["result"]["file_path"]
    path = os.path.join(papka, nom + (os.path.splitext(fp)[1] or ".mp3"))
    async with s.get(f"https://api.telegram.org/file/bot{TOKEN}/{fp}",
                     timeout=ClientTimeout(total=300)) as r:
        if r.status != 200:
            raise M.MontajXato("Faylni yuklab bo'lmadi.")
        with open(path, "wb") as f:
            async for chunk in r.content.iter_chunked(1 << 16):
                f.write(chunk)
    return path


# ---------------- AI: nutqni tushunib 3 qismga ajratish ----------------
PROMPT = """You are a professional audio editor for spoken greetings (usually in Uzbek).
Listen carefully to the WORDS and the INTONATION of the whole recording and split it into its real parts,
so that a different background music can start at the beginning of each part.
Part types (use these ids):
 - tanishuv : salom-alik and introduction (who is speaking, the occasion). Usually at the very beginning.
 - tabrik   : the congratulation words themselves. Very often it STARTS with "Assalomu alaykum" (again) after the
              introduction, e.g. "Assalomu alaykum, aziz onajonim...".
 - sher     : a POEM (she'r) — rhymed lines, rhythmic recitation, often a different tone. EVERY separate poem is its own part.
 - tilak    : wishes / prayers ("tilayman", "Alloh...", "omin") that are not a poem.
 - xulosa   : closing words at the very end ("yana bir bor tabriklayman...").
Rules:
 - Give the time (MM:SS) where the FIRST WORD of each part starts. The first part starts at 00:00.
 - The "tabrik" part that comes after the introduction MUST start exactly at its "Assalomu alaykum".
 - A part must be at least 12 seconds long; do not split in the middle of a sentence.
 - Prefer starting a part right after one of the detected pauses:
{pauzalar}
 - Total duration: {dur:.1f} s.
Also list EVERY moment where "Assalomu alaykum" ("Assalomu aleykum", "Ассалому алайкум", "Assalom") is spoken (start second).
Also decide WHOM the greeting is addressed to. Pick exactly one id:
 tugilgan (general birthday), ona (mother), dada (father), dost (friend), amma (aunt), amaki (uncle),
 ayol (wife, said by husband), erkak (husband, said by wife), ogil (son), qiz (daughter), farzand (child, only if son/daughter is unclear),
 aka (elder brother), uka (younger brother), opa (elder sister), singil (younger sister).
Answer with JSON only:
{{"qismlar": [{{"tur": "<id>", "bosh": "<start time MM:SS>", "boshi": "<the first 4-6 words of this part, exactly as spoken>",
                "izoh": "<2-5 Uzbek words about this part>"}}, ...],
  "salomlar": ["<MM:SS of each "Assalomu alaykum">", ...],
  "kimga": "<id>", "matn": "<what the speaker says, transcribed, max 500 characters>",
  "izoh": "<very short Uzbek description of the whole greeting>"}}"""


KIMGA_SOZLAR = {   # (lotin/kirill, normallashtirilgan) murojaat so'zlari -> toifa
    "ona": ["onajon", "onaxon", "onamga", "onam", "onaginam", "oyijon", "oyi", "ayajon", "aya", "mamajon", "mama",
            "volidam", "volida", "onajonim", "onagina"],
    "dada": ["dadajon", "dadam", "dadamga", "otajon", "otam", "otamga", "padarim", "papajon", "papa", "dadagina"],
    "ogil": ["o g lim", "o'g'lim", "o'g'limga", "o'g'limni", "o'g'limning", "o'g'iljon", "o'g'lonim"],
    "qiz": ["qizim", "qizimga", "qizimni", "qizimning", "qizalog'im", "qizginam"],
    "farzand": ["bolam", "bolajonim", "farzandim", "jigarim"],
    "aka": ["akajon", "akam", "akamga", "akaxon", "akajonim"],
    "uka": ["ukajon", "ukam", "ukamga", "ukaxon", "ukajonim"],
    "opa": ["opajon", "opam", "opamga", "opaxon", "opajonim", "opaginam"],
    "singil": ["singlim", "singlimga", "singiljon", "singiljonim", "singlijonim"],
    "dost": ["do stim", "dostim", "do'stim", "jo ram", "joram", "dugonam", "dugonajon", "o rtog im", "ortogim"],
    "amma": ["ammajon", "ammam", "xolajon", "xolam", "xolaginam"],
    "amaki": ["amakijon", "amakim", "tog ajon", "togajon", "tog am", "togam"],
    "ayol": ["xotinim", "rafiqam", "umr yo ldoshim", "umr yoldoshim", "jonim xotin", "malikam", "sevgilim"],
    "erkak": ["turmush o rtog im", "eri m", "erim", "erimga", "umr yo ldoshim erim", "kuyovim"],
    "tugilgan": ["tug ilgan kun", "tugilgan kun", "tavallud"],
}


def kimga_sozdan(matn):
    """Matndagi murojaat so'zlarini sanab, eng ko'p uchragan toifani qaytaradi (bo'lmasa '')."""
    m = " " + B.normal(matn) + " "
    hisob = {}
    for toifa, sozlar in KIMGA_SOZLAR.items():
        for sz in sozlar:
            n = m.count(" " + B.normal(sz) + " ")
            if n:
                hisob[toifa] = hisob.get(toifa, 0) + n * (1 if toifa == "tugilgan" else 2)
    return max(hisob, key=hisob.get) if hisob else ""


QISM_NOMI = {"tanishuv": "👋 Tanishuv", "tabrik": "💐 Tabrik", "sher": "📜 She'r", "tilak": "🤲 Tilaklar", "xulosa": "🎀 Yakun"}


def vaqt_oqi(x):
    """Gemini vaqti: 75.3 | "1:15" | "01:15.5" | "0:01:15" -> soniya (yoki None)."""
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    t = str(x).strip().replace(",", ".")
    try:
        if ":" in t:
            q = [float(p) for p in t.split(":")]
            return q[-1] + q[-2] * 60 + (q[-3] * 3600 if len(q) > 2 else 0)
        return float(t)
    except ValueError:
        return None


ANIQ_PROMPT = """This is a {uz:.0f}-second fragment of a spoken greeting (usually Uzbek).
Find the exact moment where the speaker STARTS saying: "{ibora}"
(it may sound slightly different, e.g. "Assalomu aleykum", "Ассалому алайкум").
Answer JSON only: {{"topildi": true|false, "t": <seconds from the START OF THIS FRAGMENT, with decimals>}}"""


async def gemini_sor(s, b64, matn, timeout=180):
    body = {"contents": [{"parts": [{"inline_data": {"mime_type": "audio/mp3", "data": b64}}, {"text": matn}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_KEY}"
    async with s.post(url, json=body, timeout=ClientTimeout(total=timeout)) as r:
        d = await r.json()
    if "candidates" not in d:
        log.warning("Gemini javobi: %s", str(d)[:300])
        return None
    m = d["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(m[m.find("{"):m.rfind("}") + 1])


def gemini_chegara_fn(s):
    if not GEMINI_KEY:
        return None

    async def aniqla(path, t, ibora, dur, oyna=30.0):
        """Uzun yozuvda Gemini vaqti 10-20 s adashadi. Shuning uchun t atrofidagi 60 s bo'lakni qayta
        tinglatib, iboraning aniq boshlanishini topamiz."""
        bosh = max(0.0, t - oyna)
        uz = min(dur - bosh, oyna * 2)
        if uz < 4:
            return None
        bolak = f"{path}.{int(t * 10)}.aniq.mp3"
        await M.ishga(["-ss", f"{bosh:.2f}", "-t", f"{uz:.2f}", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                       "-b:a", "48k", bolak], timeout=120)
        with open(bolak, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        try:
            j = await gemini_sor(s, b64, ANIQ_PROMPT.format(uz=uz, ibora=ibora.replace('"', "'")[:120]), timeout=90)
        except Exception:
            log.exception("Aniqlash")
            return None
        if not j or not j.get("topildi"):
            return None
        x = vaqt_oqi(j.get("t"))
        if x is None or not (0 <= x <= uz):
            return None
        return bosh + x

    async def fn(path, dur, pz):
        kichik = path + ".ai.mp3"
        await M.ishga(["-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", kichik], timeout=300)
        with open(kichik, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        royxat = "\n".join(f" - {a:.2f}-{b:.2f}" for a, b in pz[:150]) or " (no clear pauses)"
        j = await gemini_sor(s, b64, PROMPT.format(pauzalar=royxat, dur=dur))
        if not j:
            return None
        kimga = str(j.get("kimga", "")).strip().lower()
        kimga = kimga if kimga in B.TOIFALAR else ""
        salomlar = sorted(x for x in (vaqt_oqi(y) for y in (j.get("salomlar") or [])) if x is not None)
        qismlar = []
        for q in (j.get("qismlar") or [])[:12]:
            if not isinstance(q, dict):
                continue
            t = vaqt_oqi(q.get("bosh"))
            if t is None:
                continue
            tur = str(q.get("tur", "")).strip().lower()
            qismlar.append({"tur": tur if tur in QISM_NOMI else "tabrik", "bosh": max(0.0, min(t, dur)),
                            "boshi": str(q.get("boshi", ""))[:120], "izoh": str(q.get("izoh", ""))[:60]})
        qismlar.sort(key=lambda q: q["bosh"])
        # nutq boshlanishi (yozuv boshidagi jimlikdan keyin): undan 6 s keyingi birinchi salom — tabrikning boshi
        nutq = pz[0][1] if pz and pz[0][0] < 0.3 else 0.0
        chegara = max(4.0, nutq + 6.0)
        tabrik_q = next((q for q in qismlar if q["tur"] == "tabrik" and q["bosh"] >= chegara), None)
        salom = next((x for x in salomlar if x >= chegara), None)
        if salom is None and tabrik_q and "assalom" in tabrik_q["boshi"].lower().replace("ʻ", "").replace("'", ""):
            salom = tabrik_q["bosh"]
        # aniqlashtirish: salom va boshqa chegaralar — har biri o'z 60 s bo'lagida, parallel
        vazifa = []
        if salom is not None:
            vazifa.append(("salom", salom, "Assalomu alaykum"))
        for k, q in enumerate(qismlar):
            if q["bosh"] >= chegara and q is not tabrik_q and q["boshi"]:
                vazifa.append((k, q["bosh"], q["boshi"]))
        vazifa = vazifa[:7]
        natija = await asyncio.gather(*(aniqla(kichik, t, ib, dur) for _, t, ib in vazifa), return_exceptions=True)
        for (kim, t0, _), t1 in zip(vazifa, natija):
            if isinstance(t1, float) and abs(t1 - t0) <= 35:
                if kim == "salom":
                    salom = t1
                else:
                    qismlar[kim]["bosh"] = t1
        if salom is not None:
            # salomgacha bo'lgan hamma narsa — tanishuv (1-musiqa); salomdan — tabrik (2-musiqa)
            qolgan = [q for q in qismlar if q["bosh"] >= salom + 12 and q is not tabrik_q]
            qismlar = [{"tur": "tanishuv", "bosh": 0.0}, {"tur": "tabrik", "bosh": salom}] + qolgan
        qismlar.sort(key=lambda q: q["bosh"])
        log.info("AI qismlar=%s salom=%s (birinchi javob: %s)", [(q["tur"], round(q["bosh"], 1)) for q in qismlar],
                 salom, j.get("salomlar"))
        soz = kimga_sozdan(str(j.get("matn", "")) + " " + str(j.get("izoh", "")))
        if soz and soz != kimga:
            log.info("Kimga: AI=%s, so'zlar=%s -> %s", kimga, soz, soz)
            kimga = soz
        return {"qismlar": [{"tur": q["tur"], "bosh": q["bosh"]} for q in qismlar],
                "izoh": str(j.get("izoh", ""))[:300], "toifa": kimga, "salom": salom}
    return fn


KAYFIYAT_PROMPT = """Listen to this music fragment and classify its MOOD for a spoken greeting video.
Answer "kayfiyatli" if it is upbeat, joyful, cheerful, festive, energetic — music that lifts the mood.
Answer "tasirli" if it is touching, emotional, sentimental, calm, slow, melancholic or sad.
JSON only: {"kayfiyat": "kayfiyatli" | "tasirli"}"""


async def kayfiyat_aniqla(s, path):
    """AI (Gemini) bo'lsa — tinglab aniqlaydi, aks holda ohang tahlili (temp, ritm, yorqinlik)."""
    if GEMINI_KEY:
        try:
            m = await M.malumot(path)
            bosh = max(0.0, (m["dur"] or 0) * 0.25 - 5)
            kichik = path + ".k.mp3"
            await M.ishga(["-ss", f"{bosh:.1f}", "-t", "40", "-i", path, "-vn", "-ac", "1",
                           "-ar", "16000", "-b:a", "48k", kichik], timeout=120)
            with open(kichik, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            body = {"contents": [{"parts": [{"inline_data": {"mime_type": "audio/mp3", "data": b64}},
                                            {"text": KAYFIYAT_PROMPT}]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{GEMINI_MODEL}:generateContent?key={GEMINI_KEY}")
            async with s.post(url, json=body, timeout=ClientTimeout(total=90)) as r:
                d = await r.json()
            matn = d["candidates"][0]["content"]["parts"][0]["text"]
            k = json.loads(matn[matn.find("{"):matn.rfind("}") + 1]).get("kayfiyat", "")
            if k in ("kayfiyatli", "tasirli"):
                return k
        except Exception:
            log.exception("Gemini kayfiyat")
    try:
        return (await M.kayfiyat_tahlil(path))[0]
    except Exception:
        log.exception("Kayfiyat tahlili")
        return "tasirli"


# ---------------- Qo'shiqlar: qidirish, havola, yuklash, toifa ----------------
async def json_user(request):
    try:
        d = await request.json()
    except Exception:
        return None, None
    return d, tekshir_initdata(d.get("initData", ""))


async def api_qoshiq_izla(request):
    d, user = await json_user(request)
    if not user:
        return web.json_response({"ok": False, "xato": "Ilovani Telegram bot ichidan oching."})
    q = str(d.get("q", ""))[:100]
    natija = []
    try:
        natija = [dict(x, manba="baza", s=imzo(x["f"])) for x in await B.izla(q, 15)]
    except Exception:
        log.exception("Baza qidiruv")
    natija += await jamendo_izla(request.app["s"], q)
    try:
        jami = await B.soni()
    except Exception:
        jami = 0
    return web.json_response({"ok": True, "natija": natija[:25], "jami": jami})


async def api_qoshiq_royxat(request):
    """Foydalanuvchining oldin yuklagan qo'shiqlarini umumiy bazaga qo'shish (bir marta)."""
    d, user = await json_user(request)
    if not user:
        return web.json_response({"ok": False})
    n = 0
    if not admin(user["id"]):        # oddiy foydalanuvchi qo'shiqlari faqat o'z profilida qoladi
        return web.json_response({"ok": True, "qoshildi": 0})
    for x in (d.get("qoshiqlar") or [])[:300]:
        if not isinstance(x, dict) or not x.get("f"):
            continue
        nom = str(x.get("n", ""))[:120]
        ijrochi = ""
        for ajr in (" - ", " – ", " — ", "_-_"):
            if ajr in nom:
                ijrochi, nom = [y.strip() for y in nom.split(ajr, 1)]
                break
        try:
            await B.qosh(str(x["f"]), nom or "Qo'shiq", ijrochi, str(x.get("c") or "boshqa"), int(x.get("d") or 0), user["id"])
            n += 1
        except Exception:
            log.exception("Ro'yxat")
    return web.json_response({"ok": True, "qoshildi": n})


def xavfsiz_url(url):
    """Faqat ochiq internetdagi http(s) manzillar (ichki tarmoq manzillari bloklanadi)."""
    import ipaddress, socket
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        for info in socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
    except Exception:
        return False
    return True


async def meta(path):
    _, err = await M.ishga(["-i", path], timeout=60)
    t = re.search(r"\n\s*title\s*:\s*(.+)", err, re.I)
    a = re.search(r"\n\s*artist\s*:\s*(.+)", err, re.I)
    return (t[1].strip()[:100] if t else ""), (a[1].strip()[:100] if a else "")


async def qoshiq_saqla(s, uid, path, asl_nom):
    m = await M.malumot(path)
    if not m["audio"]:
        raise web.HTTPBadRequest(text="Bu havolada audio topilmadi. Qo'shiqning mp3/m4a fayliga to'g'ridan-to'g'ri havola kerak.")
    nom, ijrochi = await meta(path)
    if not nom:
        nom = os.path.splitext(asl_nom)[0][:100] or "Qo'shiq"
    d = await tg_saqla(s, uid, path, (f"{ijrochi} - {nom}" if ijrochi else nom)[:80] + os.path.splitext(path)[1])
    if not d:
        raise web.HTTPBadRequest(text="Qo'shiqni saqlab bo'lmadi.")
    if admin(uid):
        try:
            await B.qosh(d["f"], nom, ijrochi, "boshqa", round(m["dur"]), uid)
        except Exception:
            log.exception("Bazaga yozish")
    return {"f": d["f"], "s": imzo(d["f"]), "nom": nom, "ijrochi": ijrochi, "d": round(m["dur"])}


async def api_qoshiq_havola(request):
    d, user = await json_user(request)
    if not user:
        return web.json_response({"ok": False, "xato": "Ilovani Telegram bot ichidan oching."})
    url = str(d.get("url", "")).strip()[:1000]
    if not xavfsiz_url(url):
        return web.json_response({"ok": False, "xato": "Havola noto'g'ri. http:// yoki https:// bilan boshlanadigan havola yuboring."})
    papka = tempfile.mkdtemp(prefix="qh_")
    try:
        s = request.app["s"]
        async with s.get(url, timeout=ClientTimeout(total=180), max_redirects=5) as r:
            tur = r.headers.get("Content-Type", "")
            if r.status != 200:
                raise web.HTTPBadRequest(text=f"Havola ochilmadi (javob {r.status}).")
            if "text/html" in tur:
                raise web.HTTPBadRequest(text="Bu havola sahifa (masalan YouTube), audio fayl emas. YouTube'dan qo'shiq yuklab "
                                              "bo'lmaydi. Qo'shiqni Telegram'da botga yuboring yoki forward qiling — "
                                              "«Qo'shiqlar bazasiga qo'shish» tugmasi chiqadi.")
            ext = os.path.splitext(r.url.path)[1][:5] or ".mp3"
            path, hajm = os.path.join(papka, "havola" + ext), 0
            with open(path, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 16):
                    hajm += len(chunk)
                    if hajm > TG_YUKLASH_MAX:
                        raise web.HTTPBadRequest(text="Qo'shiq 20 MB dan katta.")
                    f.write(chunk)
        natija = await qoshiq_saqla(s, user["id"], path, os.path.basename(r.url.path) or "qoshiq.mp3")
        return web.json_response({"ok": True, "qoshiq": natija})
    except web.HTTPException as e:
        return web.json_response({"ok": False, "xato": e.text})
    except Exception:
        log.exception("Havola")
        return web.json_response({"ok": False, "xato": "Qo'shiqni yuklab bo'lmadi. Havolani tekshiring."})
    finally:
        shutil.rmtree(papka, ignore_errors=True)


async def api_qoshiq_fayl(request):
    papka = tempfile.mkdtemp(prefix="qf_")
    try:
        fayllar, maydon, user = await formani_oqi(request, papka, max_fayl=1, max_mb=20)
        if not fayllar:
            raise web.HTTPBadRequest(text="Qo'shiq tanlanmadi.")
        natija = await qoshiq_saqla(request.app["s"], user["id"], fayllar[0][0], fayllar[0][1])
        if maydon.get("toifa") and admin(user["id"]):
            await B.toifa_qoy(natija["f"], maydon["toifa"])
        return web.json_response({"ok": True, "qoshiq": natija})
    except Exception as e:
        return xato_javob(e)
    finally:
        shutil.rmtree(papka, ignore_errors=True)


async def api_qoshiq_toifa(request):
    d, user = await json_user(request)
    if not user or not d.get("f"):
        return web.json_response({"ok": False})
    if not admin(user["id"]):
        return web.json_response({"ok": True})     # foydalanuvchi toifasi faqat o'z profilida
    try:
        await B.toifa_qoy(str(d["f"]), str(d.get("toifa", "boshqa")))
    except Exception:
        log.exception("Toifa")
    return web.json_response({"ok": True})


async def api_kayfiyat(request):
    """Eski yuklangan fon musiqalarning kayfiyatini aniqlash (har safar 8 tagacha)."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    if not user:
        return web.json_response({"ok": False})
    s, natija = request.app["s"], {}
    papka = tempfile.mkdtemp(prefix="kf_")
    try:
        for i, f in enumerate((d.get("fayllar") or [])[:8]):
            try:
                natija[f] = await kayfiyat_aniqla(s, await tg_yukla(s, f, papka, f"k{i}"))
            except Exception:
                natija[f] = "tasirli"
    finally:
        shutil.rmtree(papka, ignore_errors=True)
    return web.json_response({"ok": True, "kayfiyat": natija})


def jamendo_token(url, nom):
    t = base64.urlsafe_b64encode(json.dumps({"u": url, "n": nom}).encode()).decode()
    return t + "." + hmac.new(TOKEN.encode(), t.encode(), hashlib.sha256).hexdigest()[:16]


def jamendo_ochir(token):
    try:
        t, sig = str(token).rsplit(".", 1)
        if not hmac.compare_digest(hmac.new(TOKEN.encode(), t.encode(), hashlib.sha256).hexdigest()[:16], sig):
            return None
        return json.loads(base64.urlsafe_b64decode(t.encode()))
    except Exception:
        return None


async def jamendo_yukla(s, d, papka):
    path = os.path.join(papka, "qoshiq_j.mp3")
    async with s.get(d["u"], timeout=ClientTimeout(total=300)) as r:
        with open(path, "wb") as f:
            async for chunk in r.content.iter_chunked(1 << 16):
                f.write(chunk)
    return path, d.get("n", "Qo'shiq") + " (Jamendo, CC)"


async def jamendo_izla(s, q):
    if not JAMENDO_ID or not q:
        return []
    from urllib.parse import quote
    url = (f"https://api.jamendo.com/v3.0/tracks/?format=json&limit=10&audiodownload_allowed=true"
           f"&search={quote(q)}&client_id={JAMENDO_ID}")
    try:
        async with s.get(url) as r:
            d = await r.json()
        return [{"manba": "jamendo", "j": jamendo_token(t.get("audiodownload") or t["audio"], f"{t['artist_name']} — {t['name']}"),
                 "nom": t["name"], "ijrochi": t["artist_name"], "d": int(t.get("duration") or 0)}
                for t in d.get("results", [])]
    except Exception:
        log.exception("Jamendo qidiruv")
        return []


async def jamendo_qoshiq(s, papka):
    """Litsenziyali (Creative Commons) bayram qo'shig'i — JAMENDO_CLIENT_ID bo'lsa."""
    if not JAMENDO_ID:
        return None, None
    url = ("https://api.jamendo.com/v3.0/tracks/?format=json&limit=30&audiodownload_allowed=true"
           f"&tags=happy+celebration&order=popularity_total&client_id={JAMENDO_ID}")
    try:
        async with s.get(url) as r:
            d = await r.json()
        t = random.choice(d.get("results") or [None])
        if not t:
            return None, None
        path = os.path.join(papka, "qoshiq_jamendo.mp3")
        async with s.get(t.get("audiodownload") or t["audio"], timeout=ClientTimeout(total=300)) as r:
            with open(path, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 16):
                    f.write(chunk)
        return path, f"{t['name']} — {t['artist_name']} (Jamendo, CC)"
    except Exception:
        log.exception("Jamendo")
        return None, None


async def api_ai_montaj(request):
    global kutayotganlar
    papka = tempfile.mkdtemp(prefix="ai_")
    try:
        fayllar, maydon, user = await formani_oqi(request, papka, max_fayl=1)
        p = json.loads(maydon.get("params") or "{}")
        ovoz_tg = p.get("ovoz_f") if p.get("ovoz_f") and hmac.compare_digest(imzo(p["ovoz_f"]), p.get("ovoz_s", "")) else None
        if not fayllar and not ovoz_tg:
            raise web.HTTPBadRequest(text="Avval «Audio yuklash» orqali ovozni yuklang.")
        fonlar = [x for x in p.get("fonlar", []) if isinstance(x, dict) and x.get("f")][:500]
        qoshiqlar = [x for x in p.get("qoshiqlar", []) if isinstance(x, dict) and x.get("f")][:500]
        # bot egasining umumiy fon musiqalari — hamma uchun (foydalanuvchinikiga qo'shiladi)
        try:
            bor = {x["f"] for x in fonlar}
            fonlar += [{"f": x["f"], "n": x["n"], "k": x.get("k") or ""} for x in await B.fon_royxat() if x["f"] not in bor]
        except Exception:
            log.exception("Umumiy fonlar")
        if not fonlar:
            raise web.HTTPBadRequest(text="Hali fon musiqa yo'q. «Sozlamalar → Fon musiqalar» bo'limiga kamida 1 ta fon musiqa yuklang.")
    except Exception as e:
        shutil.rmtree(papka, ignore_errors=True)
        return xato_javob(e)

    # 1-qism (tanishuv) — kayfiyat ulashadigan musiqa; 2- va 3-qism — ta'sirli musiqalar
    kayf = [x for x in fonlar if x.get("k") == "kayfiyatli"]
    tasir = [x for x in fonlar if x.get("k") != "kayfiyatli"]
    birinchi = random.choice(kayf or fonlar)
    qolgan = [x for x in tasir if x is not birinchi] or [x for x in fonlar if x is not birinchi] or [birinchi]
    random.shuffle(qolgan)
    tanlov = [birinchi] + qolgan[:6]          # 1-qism + har bir keyingi qism uchun alohida musiqa (6 tagacha)
    rejim = p.get("qoshiq_rejim") or ("avto" if p.get("qoshiq", True) else "yoq")
    tanlangan = p.get("tanlangan") if isinstance(p.get("tanlangan"), dict) else None
    # o'z kutubxonasidagi qo'shiq imzosiz keladi — file_id faqat shu botniki bo'lishi mumkin, xavfsiz
    if rejim in ("tanlash", "yuklash") and not (tanlangan and (tanlangan.get("f") or jamendo_ochir(tanlangan.get("j")))):
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": False, "xato": "Qo'shiq tanlanmagan. Qo'shiqni tanlang yoki «Avto qo'shiq»ni belgilang."})
    sozlama = p.get("sozlama") if isinstance(p.get("sozlama"), dict) else {}
    bosh_m = sozlama.get("bosh") if isinstance(sozlama.get("bosh"), dict) else None
    if bosh_m and not imzo_togri(bosh_m):
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": False, "xato": "Boshlang'ich musiqa topilmadi. Sozlamalarda uni o'chirib, qaytadan yuklang."})
    s, ovoz0 = request.app["s"], (fayllar[0][0] if fayllar else None)
    kalit = takror_kalit(user["id"], "ai" + (maydon.get("params") or ""), [f[0] for f in fayllar])
    eski_ish = takror_bormi(kalit)
    if eski_ish:
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": True, "navbat": 0, "ish": eski_ish})

    async def qoshiq_fn(toifa):
        """AI aniqlagan toifaga mos qo'shiq: umumiy baza -> «Tug'ilgan kun» -> foydalanuvchi qo'shiqlari -> Jamendo."""
        if rejim == "yoq":
            return None, ""
        if rejim in ("tanlash", "yuklash"):
            if tanlangan.get("j"):
                return await jamendo_yukla(s, jamendo_ochir(tanlangan["j"]), papka)
            return await tg_yukla(s, tanlangan["f"], papka, "qoshiq"), tanlangan.get("nom") or "Tanlangan qo'shiq"
        # Tartib: har bir toifa uchun avval foydalanuvchining o'z qo'shiqlari, keyin umumiy baza.
        # Toifa: AI aniqlagani -> topilmasa «Tug'ilgan kun» -> oxirida istalgan qo'shiq.
        royxat = []
        for t in ([toifa] if toifa else []) + (["farzand"] if toifa in ("ogil", "qiz") else []) + ([] if toifa == "tugilgan" else ["tugilgan"]):
            ozim = [{"f": x["f"], "nom": x.get("n", "")} for x in qoshiqlar if x.get("c") == t]
            if ozim:
                random.shuffle(ozim)
                royxat = ozim
                break
            try:
                royxat = await B.toifadan(t, 1)
            except Exception:
                log.exception("Baza")
            if royxat:
                break
        if not royxat and qoshiqlar:
            royxat = [{"f": x["f"], "nom": x.get("n", "")} for x in qoshiqlar]
            random.shuffle(royxat)
        log.info("Avto qo'shiq: toifa=%s, tanlandi=%s", toifa or "-", (royxat[0].get("nom") if royxat else "yo'q"))
        if royxat:
            x = royxat[0]
            nom = " — ".join(y for y in (x.get("ijrochi"), x.get("nom")) if y) or "Qo'shiq"
            return await tg_yukla(s, x["f"], papka, "qoshiq"), nom
        return await jamendo_qoshiq(s, papka)

    def jarayon(foiz, matn):
        if ish in ISHLAR:
            ISHLAR[ish].update(foiz=int(foiz), bosqich=matn)

    async def ish_fn():
        ovoz = ovoz0 or await tg_yukla(s, ovoz_tg, papka, "ovoz")
        # «O'zgartirish» uchun asl ovozni saqlab qo'yamiz
        mb = {"f": ovoz_tg, "s": imzo(ovoz_tg)} if ovoz_tg else await manba_saqla(s, user["id"], ovoz, (fayllar[0][1] if fayllar else "ovoz.m4a"))
        if mb and ish in ISHLAR:
            ISHLAR[ish]["manba"] = {"ovoz": mb}
        jarayon(4, "Fon musiqalar yuklanmoqda")
        paths = [await tg_yukla(s, x["f"], papka, f"fon{i}") for i, x in enumerate(tanlov)]
        bosh_yol = None
        if bosh_m:
            try:
                bosh_yol = await tg_yukla(s, bosh_m["f"], papka, "boshlangich")
            except M.MontajXato:
                raise M.MontajXato("Boshlang'ich musiqani olib bo'lmadi. Sozlamalarda uni o'chirib, qaytadan yuklang.")
        jarayon(10, "Ovoz tayyorlanmoqda")
        out, info = await M.ai_tabrik(ovoz, paths, qoshiq_fn, papka, gemini_chegara_fn(s), jarayon=jarayon,
                                      sozlama={"fon": sozlama.get("fon"), "qoshiq_max": int(sozlama.get("qoshiq_max") or 240),
                                               "tozala": bool(sozlama.get("tozala"))}, boshlangich=bosh_yol)
        if ish in ISHLAR:
            ISHLAR[ish]["dur"] = M.vaqt_yoz((await M.malumot(out))["dur"])
        q_path, q_nom = info["qoshiq"], info.get("q_nom")
        v = M.vaqt_yoz
        kim = {"tugilgan": "🎂 Tug'ilgan kun", "ona": "🌷 Onaga", "dada": "👨 Dadaga", "dost": "🤝 Do'stga", "amma": "👩 Amma/xolaga",
               "amaki": "🧔 Amaki/tog'aga", "ayol": "💐 Turmush o'rtog'iga", "erkak": "🤵 Turmush o'rtog'iga", "farzand": "👶 Farzandga",
               "ogil": "O'g'ilga", "qiz": "Qizga", "opa": "Opaga", "singil": "Singilga",
               "aka": "🧑 Akaga", "uka": "👦 Ukaga"}.get(info.get("toifa"), "")
        caption = "🤖 Tabrik montaji tayyor!" + (f" · {kim}" if kim else "") + "\n\n"
        if bosh_yol:
            caption += f"🎬 Boshida: {str(bosh_m.get('n') or 'musiqa')[:60]}\n"
        for k, q in enumerate(info["qismlar"]):
            mus = tanlov[q["mus"]].get("n", "Musiqa") if q["mus"] < len(tanlov) else "Musiqa"
            caption += f"{k + 1}. {QISM_NOMI.get(q['tur'], q['tur'])}  {v(q['bosh'])}–{v(q['oxir'])} · 🎵 {mus}\n"
        caption += f"🎤 Oxirida qo'shiq: {q_nom}\n" if q_path else ""
        caption += ("\n🧠 " + info["izoh"]) if info["usul"] == "ai" and info["izoh"] else \
                   ("\n🧠 Qismlar nutqdagi pauzalar bo'yicha ajratildi" if info["usul"] != "ai" else "")
        nom = p.get("nom") or (fayllar[0][1] if fayllar else "") or "Tabrik montaj"
        bz = bezak_sozlama(sozlama)
        out, bz_tg = await bezak_qoll(s, out, papka, nom, bz)
        if bz["matn"]:
            caption = bz["matn"]          # avto matn va/yoki tanlangan she'r fayl bilan birga boradi
        return out, "audio", caption, bz_tg

    yechildi, qoldi = await olmos_yech(user["id"], "audio")
    if yechildi is None:
        shutil.rmtree(papka, ignore_errors=True)
        return olmos_yetmadi("audio", qoldi)
    navbat = kutayotganlar
    kutayotganlar += 1
    ish = yangi_ish(user["id"])
    ISHLAR[ish].update(olmos=yechildi, qoldi=qoldi, tur_ol="audio")
    TAKROR[kalit] = (ish, time.time())
    asyncio.get_running_loop().create_task(navbatda(request.app, user["id"], ish_fn, papka, ish))
    return web.json_response({"ok": True, "navbat": navbat, "ish": ish, "balans": qoldi})


# ---------------- Rasmlardan video (slaydshou) ----------------
async def api_slaydshou(request):
    global kutayotganlar
    papka = tempfile.mkdtemp(prefix="ss_")
    rasmlar, audio, maydon = [], None, {}
    try:
        reader = await request.multipart()
        async for part in reader:
            if part.filename:
                if part.name == "audio":
                    path, limit = os.path.join(papka, "audio" + (os.path.splitext(part.filename)[1][:6] or ".mp3")), MAX_MB
                else:
                    if len(rasmlar) >= 60:
                        raise web.HTTPBadRequest(text="Ko'pi bilan 60 ta rasm.")
                    path, limit = os.path.join(papka, f"rasm{len(rasmlar):02d}.jpg"), 15
                hajm = 0
                with open(path, "wb") as f:
                    while chunk := await part.read_chunk(1 << 16):
                        hajm += len(chunk)
                        if hajm > limit * 1048576:
                            raise web.HTTPBadRequest(text=f"«{part.filename}» juda katta.")
                        f.write(chunk)
                if part.name == "audio":
                    audio = path
                else:
                    rasmlar.append(path)
            else:
                maydon[part.name] = (await part.text())[:20000]
        user = tekshir_initdata(maydon.get("initData", ""))
        if not user:
            raise web.HTTPUnauthorized(text="Ilovani Telegram bot ichidan oching.")
        p = json.loads(maydon.get("params") or "{}")
        audio_tg = p.get("audio_f") if p.get("audio_f") and hmac.compare_digest(imzo(p["audio_f"]), p.get("audio_s", "")) else None
        # rasm tartibi: {"y": i} — yangi yuklangan, {"f","s"} — oldingi montajdan (Telegram'da saqlangan)
        tartib = [x for x in (p.get("rasm_tartib") or []) if isinstance(x, dict)][:RASM_MAX]
        if not tartib:
            tartib = [{"y": i} for i in range(len(rasmlar))]
        tartib = [x for x in tartib if ("y" in x and 0 <= int(x["y"]) < len(rasmlar)) or imzo_togri(x)]
        if not tartib:
            raise web.HTTPBadRequest(text="Kamida 1 ta rasm yuklang.")
        if not audio and not audio_tg:
            raise web.HTTPBadRequest(text="Audio tanlang yoki yuklang.")
    except Exception as e:
        shutil.rmtree(papka, ignore_errors=True)
        return xato_javob(e)

    s, nisbat = request.app["s"], p.get("nisbat", "9:16")
    # ✅ Tayyorlashdan OLDIN tekshiruv: audio, uzunlik, video hajmi (512 MB). Muammo bo'lsa — ish ochilmaydi.
    siqish = bool(p.get("siqish"))
    v_kbps = None
    try:
        a0 = audio or await tg_yukla(s, audio_tg, papka, "audio_tg")
        ma = await M.malumot(a0)
    except Exception:
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": False, "xato": "Audioni ochib bo'lmadi. Boshqa audio tanlang."})
    A = ma.get("dur") or 0
    rad = None
    if not ma.get("audio"):
        rad = "Tanlangan faylda ovoz yo'q. Boshqa audio tanlang."
    elif A < 3:
        rad = "Audio juda qisqa (kamida 3 soniya bo'lsin)."
    elif A > VIDEO_MAX_DAQ * 60:
        rad = f"Audio {M.vaqt_yoz(A)} — juda uzun. Video uchun audio {VIDEO_MAX_DAQ} daqiqadan oshmasligi kerak."
    if rad:
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": False, "xato": rad})
    tx = M.video_taxmin(len(tartib), A)
    if siqish:
        v_kbps = M.siqish_bitreyt(A, VIDEO_MAX_MB - 12)
        if not v_kbps:
            shutil.rmtree(papka, ignore_errors=True)
            return web.json_response({"ok": False, "xato": "Audio juda uzun — siqilgan holatda ham video 512 MB ga sig'maydi."})
    elif tx["yuqori"] > VIDEO_MAX_MB:
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": False, "kod": "katta", "taxmin": round(tx["yuqori"]),
                                  "xato": f"Video ~{round(tx['yuqori'])} MB bo'ladi — {VIDEO_MAX_MB} MB dan katta bo'lmasligi kerak."})
    elif tx["eng_katta"] > VIDEO_MAX_MB:
        v_kbps = M.siqish_bitreyt(A, VIDEO_MAX_MB - 12)   # kafolat: hech qachon 512 MB dan oshmaydi
    uslub, mavzu = p.get("uslub", "kartochka"), p.get("mavzu", "tasodifiy")

    def jarayon(foiz, matn=""):
        if ish in ISHLAR:
            ISHLAR[ish].update(foiz=int(foiz), bosqich=matn)

    async def ish_fn():
        jarayon(3)
        a = a0
        yollar, mb_rasm = [], []
        for i, x in enumerate(tartib):
            if "y" in x:
                path = rasmlar[int(x["y"])]
                yollar.append(path)
                mb_rasm.append(await manba_saqla(s, user["id"], path, f"rasm{i + 1}.jpg", hujjat=True))
            else:
                yollar.append(await tg_yukla(s, x["f"], papka, f"eski{i:02d}"))
                mb_rasm.append({"f": x["f"], "s": x["s"]})
            jarayon(3 + 9 * (i + 1) / len(tartib))
        mb_audio = {"f": audio_tg, "s": imzo(audio_tg)} if audio_tg else await manba_saqla(s, user["id"], a, "audio.mp3")
        if ish in ISHLAR:
            ISHLAR[ish]["manba"] = {"audio": mb_audio, "rasmlar": [r for r in mb_rasm if r],
                                    "nisbat": nisbat, "uslub": uslub, "mavzu": mavzu}
        rasmlar_ = yollar
        if uslub == "klassik":
            out, info = await M.slaydshou(rasmlar_, a, papka, nisbat)
            qosh = "🎞 Klassik"
        else:
            if mavzu not in ("oltin", "pushti", "tun", "moviy", "qizil", "yashil", "aralash"):
                mavzu_ = random.choice(["oltin", "pushti", "tun", "moviy", "qizil", "yashil"])
            else:
                mavzu_ = mavzu
            out, info = await M.kartochkali_slaydshou(rasmlar_, a, papka, nisbat, mavzu_,
                                                      jarayon=lambda p: jarayon(12 + p * 86), v_kbps=v_kbps)
            qosh = info.get("mavzu", "")
        out = nomli_nusxa(out, p.get("nom") or "Tabrik video")
        return out, "video", (f"🎬 Slaydshou video tayyor!\n🖼 {len(rasmlar_)} ta rasm · {info['slayd']} ta slayd · "
                              f"⏱ {M.vaqt_yoz(info['dur'])} · {nisbat} · {qosh}" + ("\n🗜 Siqilgan holatda (512 MB gacha)" if siqish else ""))

    kalit = takror_kalit(user["id"], "ss" + (maydon.get("params") or ""), ([audio] if audio else []) + rasmlar)
    eski_ish = takror_bormi(kalit)
    if eski_ish:
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": True, "navbat": 0, "ish": eski_ish})
    yechildi, qoldi = await olmos_yech(user["id"], "video")
    if yechildi is None:
        shutil.rmtree(papka, ignore_errors=True)
        return olmos_yetmadi("video", qoldi)
    navbat = kutayotganlar
    kutayotganlar += 1
    ish = yangi_ish(user["id"])
    ISHLAR[ish].update(olmos=yechildi, qoldi=qoldi, tur_ol="video")
    TAKROR[kalit] = (ish, time.time())
    asyncio.get_running_loop().create_task(navbatda(request.app, user["id"], ish_fn, papka, ish))
    return web.json_response({"ok": True, "navbat": navbat, "ish": ish, "balans": qoldi})


async def api_montaj(request):
    global kutayotganlar
    papka = tempfile.mkdtemp(prefix="mj_")
    fayllar, maydon = [], {}
    try:
        reader = await request.multipart()
        async for part in reader:
            if part.filename:
                if len(fayllar) >= 6:
                    raise web.HTTPBadRequest(text="Ko'pi bilan 6 ta fayl.")
                ext = os.path.splitext(part.filename)[1][:6] or ".bin"
                path = os.path.join(papka, f"in{len(fayllar)}{ext}")
                hajm = 0
                with open(path, "wb") as f:
                    while chunk := await part.read_chunk(1 << 16):
                        hajm += len(chunk)
                        if hajm > MAX_MB * 1048576:
                            raise web.HTTPRequestEntityTooLarge(max_size=MAX_MB * 1048576,
                                                                actual_size=hajm)
                        f.write(chunk)
                fayllar.append(path)
            else:
                maydon[part.name] = (await part.text())[:5000]
        user = tekshir_initdata(maydon.get("initData", ""))
        if not user:
            raise web.HTTPUnauthorized(text="Ilovani Telegram bot ichidan oching.")
        if not fayllar:
            raise web.HTTPBadRequest(text="Fayl tanlanmadi.")
        p = json.loads(maydon.get("params") or "{}")
    except Exception as e:
        shutil.rmtree(papka, ignore_errors=True)
        if isinstance(e, web.HTTPRequestEntityTooLarge):
            return web.json_response({"ok": False, "xato": f"Fayl {MAX_MB} MB dan katta."})
        if isinstance(e, web.HTTPException):
            return web.json_response({"ok": False, "xato": e.text})
        log.exception("Yuklashda xato")
        return web.json_response({"ok": False, "xato": "Yuklashda xato."})
    navbat = kutayotganlar
    kutayotganlar += 1
    ish = yangi_ish(user["id"])
    amal = maydon.get("amal")
    asyncio.get_running_loop().create_task(navbatda(
        request.app, user["id"], lambda: oddiy_ish(amal, p, fayllar, papka), papka, ish))
    return web.json_response({"ok": True, "navbat": navbat, "ish": ish})


async def api_holat(request):
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    if not user:
        return web.json_response({"ok": False, "xato": "Ilovani Telegram bot ichidan oching."})
    javob = {}
    for ish in (d.get("ishlar") or [])[:100]:
        r = ISHLAR.get(ish)
        if not r or r["uid"] != user["id"]:
            javob[ish] = {"holat": "nomalum"}
            continue
        x = {"holat": r["holat"], "foiz": r.get("foiz", 0), "bosqich": r.get("bosqich", "")}
        if r["holat"] == "tayyor":
            x.update(f=r.get("f", ""), turi=r.get("turi"), izoh=r.get("izoh", ""),
                     s=imzo(r["f"]) if r.get("f") else "", manba=r.get("manba"), mb=r.get("mb"), dur=r.get("dur", ""), mid=r.get("mid", []))
            if r.get("katta"):
                x.update(katta=f"/yukla/{r['katta']}", katta_mb=r.get("katta_mb"))
        if r["holat"] == "xato":
            x["xato"] = r.get("xato", "")
        javob[ish] = x
    return web.json_response({"ok": True, "ishlar": javob})


async def api_eshit(request):
    """Tayyor montajni Mini App ichida tinglash/ko'rish (Telegram'dan oqim)."""
    f, sig = request.query.get("f", ""), request.query.get("s", "")
    if not f or not hmac.compare_digest(imzo(f), sig):
        return web.Response(status=403)
    s = request.app["s"]
    d = await tg(s, "getFile", file_id=f)
    if not d.get("ok"):
        return web.Response(status=404, text="Fayl juda katta yoki topilmadi — chatdan tinglang.")
    fp = d["result"]["file_path"]
    kichik = fp.lower()
    tur = ("video/mp4" if kichik.endswith((".mp4", ".mov")) else
           "image/jpeg" if kichik.endswith((".jpg", ".jpeg", ".png", ".webp")) else
           "audio/mp4" if kichik.endswith((".m4a", ".aac")) else
           "audio/wav" if kichik.endswith(".wav") else
           "audio/ogg" if kichik.endswith((".ogg", ".oga", ".opus")) else "audio/mpeg")
    sarlavha = {"Content-Type": tur, "Cache-Control": "private, max-age=86400"}
    if request.query.get("yukla"):
        from urllib.parse import quote
        nom = (request.query.get("nom") or "montajchi") + (os.path.splitext(fp)[1] or ".mp3")
        sarlavha["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(nom)}"
    if d["result"].get("file_size"):
        sarlavha["Content-Length"] = str(d["result"]["file_size"])
    javob = web.StreamResponse(headers=sarlavha)
    await javob.prepare(request)
    async with s.get(f"https://api.telegram.org/file/bot{TOKEN}/{fp}", timeout=ClientTimeout(total=600)) as r:
        async for chunk in r.content.iter_chunked(1 << 16):
            await javob.write(chunk)
    await javob.write_eof()
    return javob


# ---------------- 💎 Olmos sotib olish (Mini App va bot) ----------------
def paketlar_json():
    return [{"olmos": o, "narx": n, "bonus": b, "jami": o + b, "som": som(n)} for o, n, b in PAKETLAR]


async def tolov_adminga(s, tid, user, i, rasm_yol=None, rasm_fid=None, uzat=None):
    """Chekni bot egasi(lar)iga yuboradi: «Qabul qilish» / «Qabul qilmaslik» tugmalari bilan."""
    o, n, b = PAKETLAR[i]
    ism = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "Foydalanuvchi"
    caption = (f"💎 Yangi to'lov #{tid}\n👤 {ism}" + (f" (@{user['username']})" if user.get("username") else "")
               + f" · ID {user['id']}\n📦 {o} olmos" + (f" + {b} bonus = {o + b} 💎" if b else " 💎")
               + f"\n💰 {n:,} so'm".replace(",", " ") + "\n\nChekni tekshirib, tugmani bosing 👇")
    tugmalar = {"inline_keyboard": [[{"text": "✅ Qabul qilish", "callback_data": f"tq:{tid}"},
                                     {"text": "❌ Qabul qilmaslik", "callback_data": f"tr:{tid}"}]]}
    xabarlar, fid = {}, rasm_fid
    for a in sorted(ADMIN_IDS):
        try:
            if uzat:       # botga yuborilgan chek — «Quyidagidan uzatilgan» bo'lib boradi, ostida tugmalar
                fm = await tg(s, "forwardMessage", chat_id=a, from_chat_id=uzat[0], message_id=uzat[1])
                if fm.get("ok"):
                    r = await tg(s, "sendMessage", chat_id=a, text=caption, reply_markup=tugmalar,
                                 reply_to_message_id=fm["result"]["message_id"])
                    if r.get("ok"):
                        xabarlar[str(a)] = [r["result"]["message_id"], "t"]
                    continue
            if not fid and not rasm_yol:
                continue
            if fid:
                r = await tg(s, "sendPhoto", chat_id=a, photo=fid, caption=caption, reply_markup=tugmalar)
            else:
                form = FormData()
                form.add_field("chat_id", str(a))
                form.add_field("caption", caption)
                form.add_field("reply_markup", json.dumps(tugmalar))
                with open(rasm_yol, "rb") as f:
                    form.add_field("photo", f, filename="chek.jpg", content_type="image/jpeg")
                    async with s.post(f"{API}/sendPhoto", data=form, timeout=ClientTimeout(total=120)) as rr:
                        r = await rr.json()
            if r.get("ok"):
                xabarlar[str(a)] = [r["result"]["message_id"], "p"]
                fid = fid or max(r["result"]["photo"], key=lambda p: p.get("file_size", 0))["file_id"]
        except Exception:
            log.exception("Chek adminga yuborilmadi")
    return xabarlar, fid


async def tolov_yarat(s, user, i, rasm_yol=None, rasm_fid=None, uzat=None):
    o, n, b = PAKETLAR[i]
    tid = await B.tolov_qosh(user["id"], i, o + b, n, rasm_fid or "")
    xabarlar, fid = await tolov_adminga(s, tid, user, i, rasm_yol, rasm_fid, uzat)
    if not xabarlar:
        await B.tolov_hal(tid, "rad")
        return None
    await B.tolov_xabar(tid, {"admin": xabarlar})
    return tid


async def api_olmos(request):
    """Balans, paketlar, karta va oxirgi to'lovlar holati."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    if not user:
        return web.json_response({"ok": False})
    tl = await B.tolovlar(user["id"], 5)
    return web.json_response({"ok": True, "balans": await B.balans(user["id"]), "admin": admin(user["id"]),
                              "bepul": await B.bepul(user["id"]),
                              "narx": NARX, "paketlar": paketlar_json(), "karta": karta_chiroyli(), "egasi": KARTA_EGASI,
                              "tolovlar": [{"id": t["id"], "olmos": t["olmos"], "narx": t.get("narx"), "holat": t["holat"]} for t in tl]})


async def api_tolov(request):
    """Mini App: tanlangan paket + chek rasmi -> bot egasiga tekshirishga yuboriladi."""
    papka = tempfile.mkdtemp(prefix="tl_")
    try:
        reader = await request.multipart()
        maydon, rasm = {}, None
        async for part in reader:
            if part.filename:
                rasm = await part.read(decode=False)
                if len(rasm) > 15 * 1048576:
                    return web.json_response({"ok": False, "xato": "Chek rasmi 15 MB dan katta."})
            else:
                maydon[part.name] = (await part.text())[:20000]
        user = tekshir_initdata(maydon.get("initData", ""))
        if not user:
            return web.json_response({"ok": False, "xato": "Ilovani Telegram bot ichidan oching."})
        try:
            i = int(maydon.get("paket", -1))
            assert 0 <= i < len(PAKETLAR)
        except Exception:
            return web.json_response({"ok": False, "xato": "Paketni tanlang."})
        if maydon.get("narx") and maydon["narx"] != str(PAKETLAR[i][1]):     # ilova eski narx bilan ochiq qolgan
            return web.json_response({"ok": False, "xato": "Narxlar yangilangan. Ilovani yopib qayta oching va paketni qaytadan tanlang."})
        if not ADMIN_IDS:
            return web.json_response({"ok": False, "xato": "To'lov qabul qilish hali sozlanmagan. Keyinroq urinib ko'ring."})
        import cv2
        import numpy as np
        im = cv2.imdecode(np.frombuffer(rasm or b"", np.uint8), cv2.IMREAD_COLOR) if rasm else None
        if im is None:
            return web.json_response({"ok": False, "xato": "Chek rasmini yuklang (JPG yoki PNG)."})
        h, w = im.shape[:2]
        k = min(1.0, 2000 / max(h, w))
        if k < 1:
            im = cv2.resize(im, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA)
        yol = os.path.join(papka, "chek.jpg")
        cv2.imwrite(yol, im, [cv2.IMWRITE_JPEG_QUALITY, 90])
        tid = await tolov_yarat(request.app["s"], user, i, rasm_yol=yol)
        if not tid:
            return web.json_response({"ok": False, "xato": "Chekni yuborib bo'lmadi. Qaytadan urinib ko'ring."})
        return web.json_response({"ok": True, "id": tid})
    except Exception:
        log.exception("To'lov")
        return web.json_response({"ok": False, "xato": "Chek yuborilmadi. Qaytadan urinib ko'ring."})
    finally:
        shutil.rmtree(papka, ignore_errors=True)


async def tolov_tugma(s, cq):
    """Bot egasi: «Qabul qilish» / «Qabul qilmaslik»."""
    data, msg = cq.get("data", ""), cq.get("message") or {}
    if not admin((cq.get("from") or {}).get("id")):
        return await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="Faqat bot egasi uchun.")
    tid = int(data[3:])
    holat = "qabul" if data.startswith("tq:") else "rad"
    t, b = await B.tolov_hal(tid, holat)
    if not t:
        t = await B.tolov_ol(tid)
        return await tg(s, "answerCallbackQuery", callback_query_id=cq["id"],
                        text=f"Bu to'lov allaqachon hal qilingan: {(t or {}).get('holat', '?')}")
    await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="✅ Qabul qilindi" if holat == "qabul" else "❌ Rad etildi")
    belgi = (f"\n\n✅ QABUL QILINDI — {t['olmos']} olmos berildi" if holat == "qabul" else "\n\n❌ QABUL QILINMADI")
    asl = (msg.get("caption") or msg.get("text") or f"💎 To'lov #{tid}").split("\n\nChekni")[0] + belgi
    for a, x in ((t.get("xabarlar") or {}).get("admin") or {}).items():
        mid, tur = (x if isinstance(x, list) else [x, "p"])
        if tur == "t":
            await tg(s, "editMessageText", chat_id=int(a), message_id=int(mid), text=asl[:4096])
        else:
            await tg(s, "editMessageCaption", chat_id=int(a), message_id=int(mid), caption=asl[:1024])
    matn = qabul_matn(t["olmos"], b) if holat == "qabul" else RAD_MATN
    u = (t.get("xabarlar") or {}).get("user")
    tugma = {"inline_keyboard": [[{"text": "🎬 Montajchini ochish", "web_app": {"url": URL + "/"}}]]} if holat == "qabul" else \
        {"inline_keyboard": [[{"text": "💎 Qaytadan sotib olish", "callback_data": "ol"}]]}
    if u:      # botda yuborilgan bo'lsa — «tekshirilmoqda» xabarining o'zi o'zgaradi
        r = await tg(s, "editMessageText", chat_id=u[0], message_id=u[1], text=matn, reply_markup=tugma)
        if r.get("ok"):
            return
    await tg(s, "sendMessage", chat_id=t["uid"], text=matn, reply_markup=tugma)


async def olmos_menyu(s, chat, uid):
    b = await B.balans(uid)
    await tg(s, "sendMessage", chat_id=chat, parse_mode="HTML",
             text=f"💎 <b>Olmos sotib olish</b>\n\nHisobingizda: <b>{b} olmos</b>\n🎙 Audio montaj — {NARX['audio']} olmos\n"
                  f"🎬 Video montaj — {NARX['video']} olmos\n\nPaketni tanlang 👇",
             reply_markup={"inline_keyboard": [[{"text": paket_matn(i), "callback_data": f"pk:{i}"}] for i in range(len(PAKETLAR))]})


async def hisob_xabar(s, chat, uid):
    b = await B.balans(uid)
    await tg(s, "sendMessage", chat_id=chat, parse_mode="HTML",
             text=f"💎 Hisobingizda: <b>{b} olmos</b>\n🎁 Bepul: {(q := await B.bepul(uid))['audio']} ta audio · {q['video']} ta video montaj\n\n"
                  f"🎙 Audio montaj — {NARX['audio']} olmos\n🎬 Video montaj — {NARX['video']} olmos",
             reply_markup={"inline_keyboard": [[{"text": "💎 Olmos sotib olish", "callback_data": "ol"}]]})


async def paket_tanlandi(s, cq):
    i = int(cq["data"][3:])
    uid, chat = cq["from"]["id"], cq["message"]["chat"]["id"]
    await tg(s, "answerCallbackQuery", callback_query_id=cq["id"])
    if not (0 <= i < len(PAKETLAR)):
        return
    BOT_TOLOV[uid] = {"paket": i, "vaqt": time.time()}
    BOT_RASM.get(uid, {}).update(faol=False)          # rasm yig'ish rejimi bo'lsa — chek ustun turadi
    await tg(s, "sendMessage", chat_id=chat, parse_mode="HTML",
             text=tolov_matni(i) + "\n\n📸 To'lov chekini (skrinshot) shu yerga rasm qilib yuboring 👇",
             reply_markup={"inline_keyboard": [[{"text": "❌ Bekor qilish", "callback_data": "pkx"}]]})


async def chek_keldi(s, chat, msg):
    uid = msg["from"]["id"]
    i = BOT_TOLOV.pop(uid)["paket"]
    if not ADMIN_IDS:
        return await tg(s, "sendMessage", chat_id=chat, text="To'lov qabul qilish hali sozlanmagan. Keyinroq urinib ko'ring.")
    fid = (max(msg["photo"], key=lambda p: p.get("file_size", 0))["file_id"] if msg.get("photo")
           else msg["document"]["file_id"])
    kut = await tg(s, "sendMessage", chat_id=chat, text=KUTISH_MATN, reply_to_message_id=msg["message_id"])
    tid = await tolov_yarat(s, msg["from"], i, rasm_fid=fid if msg.get("photo") else None,
                            uzat=(chat, msg["message_id"]))
    if not tid:
        await tg(s, "editMessageText", chat_id=chat, message_id=kut["result"]["message_id"],
                 text="❌ Chekni yuborib bo'lmadi. Qaytadan urinib ko'ring.")
        return
    if kut.get("ok"):
        await B.tolov_xabar(tid, {"user": [chat, kut["result"]["message_id"]]})


async def api_umumiy(request):
    """Botning umumiy musiqalari (bot egasi yuklagan) + foydalanuvchi bot egasimi."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    if not user:
        return web.json_response({"ok": False})
    try:
        fonlar = [dict(x, s=imzo(x["f"])) for x in await B.fon_royxat()]
        qoshiqlar = [dict(x, s=imzo(x["f"])) for x in await B.qoshiq_royxat(500)]
    except Exception:
        log.exception("Umumiy ro'yxat")
        fonlar, qoshiqlar = [], []
    try:
        sherlar_y = await B.sher_yashirin()
    except Exception:
        log.exception("Yashirin she'rlar")
        sherlar_y = []
    return web.json_response({"ok": True, "admin": admin(user["id"]), "admin_bor": bool(ADMIN_IDS), "sherlar_y": sherlar_y,
                              "fonlar": fonlar, "qoshiqlar": qoshiqlar})


async def api_umumiy_ozgartir(request):
    """Faqat bot egasi: umumiy musiqani o'chirish, kayfiyati yoki toifasini o'zgartirish."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    f = str(d.get("f") or "")
    if not user or not admin(user["id"]) or not f:
        return web.json_response({"ok": False, "xato": "Faqat bot egasi o'zgartira oladi."})
    amal, tur = d.get("amal"), d.get("tur")
    try:
        if amal == "ochir":
            await (B.fon_ochir(f) if tur == "fon" else B.qoshiq_ochir(f))
        elif amal == "kayfiyat" and tur == "fon":
            await B.fon_kayfiyat(f, "kayfiyatli" if d.get("qiymat") == "kayfiyatli" else "tasirli")
        elif amal == "toifa" and tur == "qoshiq":
            await B.toifa_qoy(f, str(d.get("qiymat") or "boshqa"))
    except Exception:
        log.exception("Umumiy o'zgartirish")
        return web.json_response({"ok": False})
    return web.json_response({"ok": True})


async def api_sher_ochir(request):
    """Faqat bot egasi: tayyor she'rni hamma uchun o'chirish yoki qaytarish."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    if not user or not admin(user["id"]):
        return web.json_response({"ok": False})
    kalitlar = [str(k)[:120] for k in (d.get("kalitlar") or [])][:100]
    try:
        await B.sher_yashir(kalitlar, d.get("amal") == "ochir")
        return web.json_response({"ok": True, "sherlar_y": await B.sher_yashirin()})
    except Exception:
        log.exception("She'r o'chirish")
        return web.json_response({"ok": False})


async def api_imzola(request):
    """Foydalanuvchining o'z profilidagi musiqalarini tinglashi uchun imzo."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    if not tekshir_initdata(d.get("initData", "")):
        return web.json_response({"ok": False})
    return web.json_response({"ok": True, "imzo": {f: imzo(f) for f in (d.get("fayllar") or [])[:100] if isinstance(f, str) and f}})


async def api_sher_yubor(request):
    """She'rni bot chatiga matn qilib yuborish."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    matn = str(d.get("matn") or "").strip()[:4000]
    if not user or not matn:
        return web.json_response({"ok": False})
    r = await tg(request.app["s"], "sendMessage", chat_id=user["id"], text=matn)
    return web.json_response({"ok": bool(r.get("ok"))})


async def api_hajm(request):
    """Eski tayyor fayllar hajmini (MB) Telegram'dan bilish."""
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    if not tekshir_initdata(d.get("initData", "")):
        return web.json_response({"ok": False})
    javob = {}
    s = request.app["s"]
    for x in (d.get("fayllar") or [])[:20]:
        f, sig = x.get("f", ""), x.get("s", "")
        if not f or not hmac.compare_digest(imzo(f), sig):
            continue
        r = await tg(s, "getFile", file_id=f)
        javob[f] = round(r["result"].get("file_size", 0) / 1048576, 1) if r.get("ok") else -1
    return web.json_response({"ok": True, "hajm": javob})


async def api_muqova(request):
    """Audio muqovasi uchun rasm: kvadrat qilib qirqiladi va Telegram'da saqlanadi -> {f, s}."""
    import cv2
    import numpy as np
    papka = tempfile.mkdtemp(prefix="mq_")
    try:
        reader = await request.multipart()
        maydon, rasm = {}, None
        async for part in reader:
            if part.filename:
                data = await part.read(decode=False)
                if len(data) > 15 * 1048576:
                    return web.json_response({"ok": False, "xato": "Rasm 15 MB dan katta."})
                rasm = data
            else:
                maydon[part.name] = (await part.text())[:20000]
        user = tekshir_initdata(maydon.get("initData", ""))
        if not user:
            return web.json_response({"ok": False, "xato": "Ilovani Telegram bot ichidan oching."})
        im = cv2.imdecode(np.frombuffer(rasm or b"", np.uint8), cv2.IMREAD_COLOR) if rasm else None
        if im is None:
            return web.json_response({"ok": False, "xato": "Rasmni ochib bo'lmadi. JPG yoki PNG tanlang."})
        h, w = im.shape[:2]
        k = min(h, w)
        im = im[(h - k) // 2:(h - k) // 2 + k, (w - k) // 2:(w - k) // 2 + k]
        im = cv2.resize(im, (800, 800), interpolation=cv2.INTER_AREA)
        yol = os.path.join(papka, "muqova.jpg")
        cv2.imwrite(yol, im, [cv2.IMWRITE_JPEG_QUALITY, 90])
        d = await tg_saqla(request.app["s"], user["id"], yol, "muqova.jpg", hujjat=True)
        if not d:
            return web.json_response({"ok": False, "xato": "Rasmni saqlab bo'lmadi."})
        return web.json_response({"ok": True, "muqova": {"f": d["f"], "s": imzo(d["f"])}})
    except Exception:
        log.exception("Muqova yuklash")
        return web.json_response({"ok": False, "xato": "Rasm yuklanmadi."})
    finally:
        shutil.rmtree(papka, ignore_errors=True)


async def api_qayta(request):
    d = await request.json()
    user = tekshir_initdata(d.get("initData", ""))
    f = d.get("f", "")
    s = request.app["s"]
    katta = str(d.get("katta") or "")
    izoh, qoldiq = izoh_bol(str(d.get("izoh") or "")[:5000])
    if user and not f and re.fullmatch(r"/yukla/[0-9a-f]{24}\.(mp4|mp3|m4a)", katta):
        if not os.path.exists(os.path.join(KATTA_PAPKA, katta.rsplit("/", 1)[1])):
            return web.json_response({"ok": False})
        yol = os.path.join(KATTA_PAPKA, katta.rsplit("/", 1)[1])
        if await mt_yubor(user["id"], yol, d.get("turi") or "video", izoh,
                          d.get("nom") or "Montajchi video"):
            await qoldiq_yubor(s, user["id"], qoldiq)
            return web.json_response({"ok": True})
        r = await tg(s, "sendMessage", chat_id=user["id"], text=izoh or "🎬 Video",
                     reply_markup={"inline_keyboard": [[{"text": "📥 Videoni yuklab olish", "url": URL + katta}]]})
        if r.get("ok"):
            await qoldiq_yubor(s, user["id"], qoldiq)
        return web.json_response({"ok": bool(r.get("ok"))})
    if not user or not f or not hmac.compare_digest(imzo(f), d.get("s", "")):
        return web.json_response({"ok": False})
    method, field = ("sendVideo", "video") if d.get("turi") == "video" else ("sendAudio", "audio")
    nom = fayl_nomi(d.get("nom"), "")
    if nom:
        # file_id bilan yuborilsa nom o'zgarmaydi — faylni yangi nom bilan qayta yuklaymiz (20 MB gacha)
        papka = tempfile.mkdtemp(prefix="qy_")
        try:
            asl = await tg_yukla(s, f, papka, "asl")
            # Telegram bir xil faylni taniydi va eski nomini qaytaradi — shuning uchun teglarini yangilab,
            # fayl mazmunini o'zgartiramiz (qayta kodlamasdan, sifat o'zgarmaydi)
            ext = ".mp4" if d.get("turi") == "video" else (os.path.splitext(asl)[1] or ".mp3")
            yol = os.path.join(papka, fayl_nomi(nom) + ext)
            kod, _ = await M.ishga(["-i", asl, "-map", "0", "-c", "copy", "-map_metadata", "-1",
                                    "-metadata", f"title={nom}", "-metadata", "artist=Montajchi",
                                    "-metadata", f"comment={time.time():.0f}"]
                                   + (["-movflags", "+faststart"] if ext == ".mp4" else ["-id3v2_version", "3"] if ext == ".mp3" else [])
                                   + [yol], timeout=120)
            if kod != 0 or not os.path.exists(yol):
                yol = nomli_nusxa(asl, nom)
            bz_tg = None
            if d.get("turi") != "video":
                yol, bz_tg = await bezak_qoll(s, yol, papka, nom, bezak_sozlama(d.get("bezak")))
            mid = []
            if await tg_fayl(s, user["id"], yol, d.get("turi") or "audio", izoh, bz_tg, mid):
                mid += await qoldiq_yubor(s, user["id"], qoldiq)
                await eski_ochir(s, user["id"], d.get("eski"))
                return web.json_response({"ok": True, "mid": mid})
            log.warning("Nom bilan yuborilmadi: %s", nom)
        except Exception:
            log.exception("Nom bilan qayta yuborib bo'lmadi, file_id bilan yuboramiz")
        finally:
            shutil.rmtree(papka, ignore_errors=True)
    r = await tg(s, method, chat_id=user["id"], **{field: f}, caption=izoh)
    if not r.get("ok"):
        r = await tg(s, "sendDocument", chat_id=user["id"], document=f, caption=izoh)
    mid = []
    if r.get("ok"):
        mid = [x for x in [(r.get("result") or {}).get("message_id")] if x] + await qoldiq_yubor(s, user["id"], qoldiq)
        await eski_ochir(s, user["id"], d.get("eski"))
    return web.json_response({"ok": bool(r.get("ok")), "mid": mid})


async def yukla_katta(request):
    """50 MB dan katta tayyor fayllarni to'liq sifatda berish (Range qo'llab-quvvatlanadi — video oldinga suriladi)."""
    nom = request.match_info["nom"]
    if not re.fullmatch(r"[0-9a-f]{24}\.(mp4|mp3|m4a)", nom):
        return web.Response(status=404)
    path = os.path.join(KATTA_PAPKA, nom)
    if not os.path.exists(path):
        return web.Response(status=404, text="Havola muddati tugagan yoki fayl o'chirilgan.")
    sarlavha = {"Cache-Control": "private, max-age=86400"}
    if request.query.get("yukla"):
        sarlavha["Content-Disposition"] = f'attachment; filename="montajchi{os.path.splitext(nom)[1]}"'
    return web.FileResponse(path, headers=sarlavha)


async def katta_tozala(app):
    while True:
        try:
            if os.path.isdir(KATTA_PAPKA):
                for f in os.listdir(KATTA_PAPKA):
                    p = os.path.join(KATTA_PAPKA, f)
                    if time.time() - os.path.getmtime(p) > KATTA_KUN * 86400:
                        os.remove(p)
        except Exception:
            log.exception("Tozalash")
        await asyncio.sleep(3600)


async def index(request):
    return web.FileResponse(os.path.join(HERE, "index.html"),
                            headers={"Cache-Control": "no-cache"})


async def boshlash(app):
    app["s"] = ClientSession(timeout=ClientTimeout(total=60))
    app["baza"] = await B.boshlash()
    app["tozala"] = asyncio.get_running_loop().create_task(katta_tozala(app))
    # Telegram sozlamalari fonda bajariladi — port darhol ochiladi va Render deployni tugatadi
    app["sozlash"] = asyncio.get_running_loop().create_task(telegram_sozla(app))


async def telegram_sozla(app):
    await asyncio.sleep(1)
    if not URL:
        log.warning("PUBLIC_URL topilmadi — webhook o'rnatilmadi")
        return
    s = app["s"]
    try:
        await _telegram_sozla(s)
    except Exception:
        log.exception("Telegram sozlashda xato")


async def _telegram_sozla(s):
    await tg(s, "setWebhook", url=URL + "/tg", secret_token=MAXFIY,
             allowed_updates=["message", "callback_query"], drop_pending_updates=True)
    await tg(s, "setChatMenuButton",
             menu_button={"type": "web_app", "text": "Montajchi", "web_app": {"url": URL + "/"}})
    await tg(s, "setMyCommands", commands=[{"command": "start", "description": "Montajchini ochish"},
                                           {"command": "video", "description": "Rasmlardan video montaj"},
                                           {"command": "olmos", "description": "💎 Olmos sotib olish"},
                                           {"command": "hisob", "description": "💎 Hisobim"},
                                           {"command": "yuborildi", "description": "Rasmlar yuborib bo'lindi"}])
    await tg(s, "setMyDescription", description=(
        "🎬 Montajchi — videoni qirqish, MP3 ajratish, musiqa qo'shish, format (9:16) "
        "va audio montaj. Boshlash uchun START ni bosing."))
    await tg(s, "setMyShortDescription", short_description="Audio va videolarni tez montaj qiluvchi bot")
    log.info("✅ Montajchi tayyor: %s", URL)


async def tugatish(app):
    await app["s"].close()
    await B.tugatish()


def main():
    if not TOKEN:
        raise SystemExit("❗ BOT_TOKEN qo'yilmagan (Render → Environment).")
    log.info("ffmpeg: %s | AI: %s | Jamendo: %s", M.FFMPEG,
             GEMINI_MODEL if GEMINI_KEY else "yo'q (pauza usuli)", "bor" if JAMENDO_ID else "yo'q")
    app = web.Application(client_max_size=400 * 1048576)
    app.router.add_get("/", index)
    app.router.add_post("/tg", webhook)
    app.router.add_post("/api/montaj", api_montaj)
    app.router.add_post("/api/musiqa", api_musiqa)
    app.router.add_post("/api/ai_montaj", api_ai_montaj)
    app.router.add_post("/api/holat", api_holat)
    app.router.add_post("/api/slaydshou", api_slaydshou)
    app.router.add_post("/api/kayfiyat", api_kayfiyat)
    app.router.add_post("/api/qoshiq/izla", api_qoshiq_izla)
    app.router.add_post("/api/qoshiq/havola", api_qoshiq_havola)
    app.router.add_post("/api/qoshiq/fayl", api_qoshiq_fayl)
    app.router.add_post("/api/qoshiq/toifa", api_qoshiq_toifa)
    app.router.add_post("/api/qoshiq/royxat", api_qoshiq_royxat)
    app.router.add_get("/api/eshit", api_eshit)
    app.router.add_post("/api/qayta", api_qayta)
    app.router.add_post("/api/hajm", api_hajm)
    app.router.add_post("/api/sher_yubor", api_sher_yubor)
    app.router.add_post("/api/sher_ochir", api_sher_ochir)
    app.router.add_post("/api/imzola", api_imzola)
    app.router.add_post("/api/umumiy", api_umumiy)
    app.router.add_post("/api/olmos", api_olmos)
    app.router.add_post("/api/tolov", api_tolov)
    app.router.add_post("/api/umumiy/ozgartir", api_umumiy_ozgartir)
    app.router.add_post("/api/muqova", api_muqova)
    app.router.add_post("/api/bot_rasmlar", api_bot_rasmlar)
    app.router.add_get("/yukla/{nom}", yukla_katta)
    app.on_startup.append(boshlash)
    app.on_cleanup.append(tugatish)
    log.info("Server %s-portda ishga tushmoqda…", PORT)
    web.run_app(app, host="0.0.0.0", port=PORT, print=None)


if __name__ == "__main__":
    main()
