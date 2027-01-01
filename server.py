"""
Montajchi — Telegram bot + Mini App server (Render uchun).

Environment:
  BOT_TOKEN   — @BotFather bergan token (majburiy)
  PUBLIC_URL  — ixtiyoriy; Render'da RENDER_EXTERNAL_URL o'zi qo'yiladi
"""
import asyncio
import hashlib
import hmac
import html
import contextvars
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
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip()
# Tabrikni tahlil qiladigan modellar: eng kuchlisidan boshlab, javob bermasa — keyingisi
# Bepul rejada har bir modelning kunlik limiti alohida (kuchlilari ~20, yengillari ~500), shuning uchun:
#   tahlilni faqat kuchli modellar qiladi; yengillari — zaxira, kuchlilarning kunlik limiti tugagandagina.
# Pullik rejada Render'ga GEMINI_PULLIK=1 qo'yilsa, hamma ishni kuchli modellar qiladi.
def _royxat(nom, asl):
    return list(dict.fromkeys(x.strip() for x in (os.environ.get(nom, "") + "," + asl).split(",") if x.strip()))


KUCHLI = _royxat("GEMINI_TAHLIL", "gemini-4-hydrogen,gemini-helium,gemini-3.8-flash,gemini-3.6-flash")
YENGIL = _royxat("GEMINI_YENGIL", "gemini-3.5-flash-lite,gemini-3.1-flash-lite")
TAHLIL_MODELLAR = list(dict.fromkeys(KUCHLI + YENGIL + [GEMINI_MODEL]))
PULLIK = os.environ.get("GEMINI_PULLIK", "").strip() in ("1", "ha", "true")
NUTQ_MODEL = os.environ.get("GEMINI_NUTQ", "gemini-3.5-transcribe").strip()     # ovoz -> matn (har bir so'z vaqti bilan)
JAMENDO_ID = os.environ.get("JAMENDO_CLIENT_ID", "").strip()
TG_YUKLASH_MAX = 20 * 1024 * 1024
# 50 MB dan katta tayyor fayllar shu yerda saqlanadi (Render Disk ulansa — SAQLASH_PAPKA=/var/data)
KATTA_PAPKA = os.environ.get("SAQLASH_PAPKA", "/tmp/montajchi_katta")
KATTA_KUN = 3  # bot Telegram'dan 20 MB gacha fayl yuklab oladi
MAXFIY = hashlib.sha256((TOKEN + "wh").encode()).hexdigest()[:32]
HERE = os.path.dirname(os.path.abspath(__file__))

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("montajchi")
# Alohida navbatlar: uzoq video boshqalarning audio montajini ushlab turmaydi.
# Audio montaj vaqtining ko'pi AI javobini kutish — bir nechtasi yonma-yon boradi, og'ir ffmpeg qismi esa cheklangan (M.OGIR).
class Navbat:
    """Adolatli navbat: joy bo'shaganda ishi eng kam foydalanuvchi oldin o'tadi. Bir kishi 10 ta ish qo'ysa,
    birinchisi oddiy navbatda, qolganlari esa boshqalarning birinchi ishidan KEYIN bajariladi."""

    def __init__(self, joy):
        self.joy, self.n = joy, 0
        self.kut, self.faol = [], {}             # [(tartib, uid, future, rec)], uid -> hozir ishlayotganlari
        self.olgan = {}                          # uid -> oxirgi yarim soatda boshlangan ishlari vaqti

    def saralangan(self):
        chek = time.time() - 1800
        self.olgan = {u: v for u, t in self.olgan.items() if (v := [x for x in t if x > chek])}
        nechanchi, l = {u: len(t) for u, t in self.olgan.items()}, []
        for x in sorted(self.kut, key=lambda x: x[0]):
            k = nechanchi.get(x[1], 0)
            nechanchi[x[1]] = k + 1
            l.append((k, x[0], x))
        return [x for _, _, x in sorted(l, key=lambda y: y[:2])]

    def yangila(self):
        while self.kut and sum(self.faol.values()) < self.joy:
            x = self.saralangan()[0]
            self.kut.remove(x)
            self.faol[x[1]] = self.faol.get(x[1], 0) + 1
            self.olgan.setdefault(x[1], []).append(time.time())
            if not x[2].done():
                x[2].set_result(True)
        for i, x in enumerate(self.saralangan()):
            x[3]["oldinda"] = i + 1
            x[3]["bosqich"] = "Navbatda: keyingi siz" if i == 0 else f"Navbatda: oldingizda {i} ta ish"

    def qosh(self, uid, rec):
        """-> (kutiladigan future, oldinda nechta ish bor: 0 — darhol boshlanadi)"""
        self.n += 1
        f = asyncio.get_running_loop().create_future()
        self.kut.append((self.n, uid, f, rec))
        self.yangila()
        return f, 0 if f.done() else rec.get("oldinda", 1)

    def tugadi(self, uid):
        self.faol[uid] = self.faol.get(uid, 1) - 1
        if self.faol[uid] <= 0:
            self.faol.pop(uid, None)
        self.yangila()

    def band(self):
        return bool(self.kut or self.faol)


CPU, XOTIRA = M.server_kuchi()
JOY = {"video": int(os.environ.get("VIDEO_JOY") or max(1, min(int(CPU), int((XOTIRA - 300) / 350)))),
       "audio": int(os.environ.get("AUDIO_JOY") or max(2, min(int(CPU * 8), int((XOTIRA - 250) / 65), 12)))}
NAVBAT = {k: Navbat(v) for k, v in JOY.items()}

SALOM = ("🎬 <b>Montajchi botga xush kelibsiz!</b>\n\n"
         "Audio va videolaringizni tez, oson va sifatli montaj qiling! 🚀 Sizga qulay xizmat va ajoyib natijalar tilaymiz. "
         "Botimizdan mamnuniyat bilan foydalaning! 🎧✨\n\n"
         "Boshlash uchun pastdagi tugmalardan foydalaning 👇")

VIDEO_MAX_MB = 512          # tayyor video shundan katta bo'lsa yuborilmaydi

# 💎 Olmoslar: montaj narxi va sotib olish paketlari (olmos, narx so'mda, bonus)
NARX = {"audio": 2, "video": 3}
PAKETLAR = [(20, 25000, 0), (40, 50000, 0), (80, 100000, 0), (160, 200000, 0),
            (320, 400000, 0), (640, 800000, 0), (1300, 1600000, 0)]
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


async def olmos_yech_ikki(uid):
    """Audio + video birga: ikkalasi ham yechiladi yoki hech biri. -> ([(tur, yechildi)] yoki None, qoldi, kerak)"""
    bp = await B.bepul(uid)
    kerak = sum(NARX[t] for t in ("audio", "video") if not bp[t])
    a, _ = await olmos_yech(uid, "audio")
    if a is None:
        return None, await B.balans(uid), kerak
    v, qoldi = await olmos_yech(uid, "video")
    if v is None:
        if a == "bepul":
            await B.bepul_ishlat(uid, "audio", -1)
        elif a:
            await B.balans_qosh(uid, a)
        return None, await B.balans(uid), kerak
    return [("audio", a), ("video", v)], qoldi, kerak


def olmos_yetmadi(tur, balans, kerak=None):
    kerak = kerak or NARX[tur]
    nom = {"audio": "audio montaj", "video": "video", "ikki": "audio + video montaj"}[tur]
    return {"ok": False, "kod": "olmos", "kerak": kerak, "balans": balans,
            "xato": f"💎 Olmos yetarli emas: {nom} uchun {kerak} ta kerak, hisobingizda {balans} ta."}


VIDEO_MAX_DAQ = 40          # video uchun audio uzunligi chegarasi (daqiqa) — undan uzunini server ulgurmaydi

# 🎞 Bot orqali video montaj uchun rasm yig'ish: uid -> {"faol": bool, "rasmlar": [file_id], "vaqt": t}
BOT_RASM = {}
RASM_MAX = 150


# ---------------- Telegram ----------------
async def tg(session, method, **params):
    for urinish in range(3):
        async with session.post(f"{API}/{method}", json=params) as r:
            d = await r.json()
        if d.get("ok"):
            return d
        log.warning("%s: %s", method, d)
        kut = (d.get("parameters") or {}).get("retry_after")
        if not kut or kut > 40 or urinish == 2:
            return d
        await asyncio.sleep(kut + 0.5)          # ko'p fayl birdan kelganda Telegram "sekinroq" deydi — kutib qayta yuboramiz


def fayl_nomi(nom, zaxira="montaj"):
    """Fayl nomi uchun xavfsiz qism: harf/raqam/bo'sh joy/-_ qoladi."""
    nom = os.path.splitext(str(nom or ""))[0] if re.search(r"\.[A-Za-z0-9]{2,4}$", str(nom or "")) else str(nom or "")
    nom = re.sub(r"[^\w\s\-ʻʼ'’]+", " ", nom).replace("_", " ")
    nom = re.sub(r"\s+", " ", nom).strip()[:60]
    return nom or zaxira


# ---------- 📦 Katta fayllar: Telethon (MTProto) orqali 2000 MB gacha ----------
_MT = {"c": None, "qulf": None, "xato": False, "sabab": "", "aytildi": False}


async def mt_mijoz():
    """Bot nomidan MTProto ulanishi (bir marta ochiladi). TG_API_ID/HASH bo'lmasa yoki telethon yo'q bo'lsa — None."""
    if not (TG_API_ID and TG_API_HASH):
        _MT["sabab"] = "TG_API_ID va TG_API_HASH qo'yilmagan"
        return None
    if _MT["xato"]:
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
            _MT.update(c=c, sabab="")
            log.info("MTProto ulandi: katta fayllar to'liq sifatda yuboriladi")
            return c
        except ImportError:
            log.warning("telethon o'rnatilmagan — katta fayllar havola bilan yuboriladi")
            _MT.update(xato=True, sabab="telethon o'rnatilmagan (requirements.txt ni yuklang)")
        except Exception as e:
            _MT["sabab"] = f"kalitlar qabul qilinmadi: {type(e).__name__}"
            log.exception("MTProto ulanmadi")
        return None


async def mt_yubor(user_id, path, turi, caption, nom, bz=None, holat=None):
    """50 MB dan katta faylni to'liq sifatda yuboradi. Muvaffaqiyatli bo'lsa True."""
    c = await mt_mijoz()
    if not c:
        return False
    kadr = path + ".jpg"
    try:
        from telethon import types
        ma = await M.malumot(path)
        dur = int(ma.get("dur") or 0)
        ext = os.path.splitext(path)[1] or (".mp4" if turi == "video" else ".mp3")
        attr = [types.DocumentAttributeFilename(fayl_nomi(nom) + ext)]
        thumb = (bz or {}).get("thumb")
        if turi == "video":
            await M.ishga(["-ss", f"{min(3, dur / 2):.1f}", "-i", path, "-frames:v", "1", "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
                           "-q:v", "4", kadr], timeout=60)      # chatda ko'rinadigan rasm
            thumb = thumb or kadr
            attr.append(types.DocumentAttributeVideo(duration=dur, w=ma.get("w") or 720, h=ma.get("h") or 1280,
                                                     supports_streaming=True))
        else:
            attr.append(types.DocumentAttributeAudio(duration=dur, title=fayl_nomi(nom)[:60],
                                                     performer=((bz or {}).get("ijrochi") or "Montajchi")[:60]))
        await c.send_file(types.InputPeerUser(int(user_id), 0), path, caption=caption[:1024], attributes=attr,
                          supports_streaming=(turi == "video"), thumb=thumb if thumb and os.path.exists(thumb) else None,
                          force_document=False, part_size_kb=512,
                          progress_callback=(lambda b, j: holat(b / max(1, j))) if holat else None)
        _MT["sabab"] = ""
        return True
    except Exception as e:
        _MT["sabab"] = f"yuborishda xato: {type(e).__name__}"
        log.exception("MTProto orqali yuborilmadi")
        return False
    finally:
        if os.path.exists(kadr):
            os.remove(kadr)


# ---------- 📥 Chatga yuborilgan 20 MB dan katta fayl: Telethon orqali olinadi ----------
KATTA_KIRISH = 300 * 1024 * 1024        # chat orqali qabul qilinadigan eng katta fayl
KATTA_OBJ, KATTA_ISH, KATTA_QULF = {}, {}, asyncio.Semaphore(1)


async def _katta_ol(s, chat, mid, obj):
    papka = tempfile.mkdtemp(prefix="katta_")
    try:
        async with KATTA_QULF:                         # katta fayllar bittalab: server xotirasi va diski to'lib qolmasin
            c = await mt_mijoz()
            if not c:
                raise M.MontajXato("ulanmagan")
            from telethon import types
            x = await c.get_messages(types.InputPeerUser(int(chat), 0), ids=int(mid))
            if not x or not x.media:
                raise M.MontajXato("xabar topilmadi")
            xom = os.path.join(papka, "xom")
            with open(xom, "wb") as f:
                await asyncio.wait_for(c.download_media(x, file=f), 900)
            dur = (await M.malumot(xom)).get("dur") or 0
            if dur < 1:
                raise M.MontajXato("bu faylda ovoz topilmadi")
            kbit = min(256, int(18.5 * 8192 / dur))    # Telegram botga 20 MB gacha beradi: shunga sig'adigan eng yuqori sifat
            if kbit < 64:
                raise M.MontajXato("juda uzun")
            nom = fayl_nomi(obj.get("file_name") or obj.get("title") or "Ovoz", "Ovoz")
            out = os.path.join(papka, "ovoz.m4a")
            kod, _ = await M.ishga(["-i", xom, "-vn", "-map", "0:a:0", "-ar", "44100", "-c:a", "aac", "-b:a", f"{kbit}k", "-movflags", "+faststart", out])
            if kod != 0 or not os.path.exists(out) or os.path.getsize(out) > TG_YUKLASH_MAX:
                raise M.MontajXato("ovozini o'qib bo'lmadi")
            os.remove(xom)
            d = await tg_saqla(s, chat, out, nom + ".m4a")
            if not d:
                raise M.MontajXato("Telegram faylni saqlamadi")
            return {"file_id": d["f"], "file_name": nom + ".m4a", "title": obj.get("title") or nom, "performer": obj.get("performer") or "",
                    "mime_type": "audio/mp4", "duration": int(dur), "file_size": os.path.getsize(out)}
    finally:
        shutil.rmtree(papka, ignore_errors=True)


async def kichik_obj(s, msg, obj):
    """20 MB dan katta fayl bo'lsa, ovozini ajratib bot o'qiy oladigan nusxa qiladi. Bir xabar uchun bir marta bajariladi.
    Bo'lmasa — MontajXato (matni sababi)."""
    if (obj.get("file_size") or 0) <= TG_YUKLASH_MAX:
        return obj
    k = (msg["chat"]["id"], msg["message_id"])
    if k in KATTA_OBJ:
        return KATTA_OBJ[k]
    if msg["chat"].get("type") != "private":
        raise M.MontajXato("guruhda katta fayl olinmaydi")
    if obj["file_size"] > KATTA_KIRISH:
        raise M.MontajXato(f"{KATTA_KIRISH // 1048576} MB dan katta")
    if k not in KATTA_ISH:
        KATTA_ISH[k] = asyncio.get_running_loop().create_task(_katta_ol(s, k[0], k[1], obj))
    try:
        y = await asyncio.shield(KATTA_ISH[k])
    except (M.MontajXato, asyncio.CancelledError):
        raise
    except Exception as e:
        log.exception("Katta faylni olish")
        raise M.MontajXato(f"Telegram'dan olib bo'lmadi ({type(e).__name__})")
    finally:
        if k in KATTA_ISH and KATTA_ISH[k].done():
            KATTA_ISH.pop(k)
    KATTA_OBJ[k] = y
    while len(KATTA_OBJ) > 300:
        KATTA_OBJ.pop(next(iter(KATTA_OBJ)))
    return y


async def katta_keldi(s, msg, obj):
    """Chatga katta fayl keldi: kutish xabari -> tayyor bo'lgach odatdagi tugmalar; bo'lmasa — ilovadan yuklash tugmasi."""
    chat = msg["chat"]["id"]
    m = await tg(s, "sendMessage", chat_id=chat, reply_to_message_id=msg["message_id"],
                 text=f"⏳ Katta fayl qabul qilinmoqda ({obj['file_size'] / 1048576:.0f} MB). Biroz kuting…")
    mid = (m.get("result") or {}).get("message_id")
    try:
        await kichik_obj(s, msg, obj)
        if mid:
            await tg(s, "deleteMessage", chat_id=chat, message_id=mid)
        await fayl_keldi(s, msg, yigilgan=True)
    except M.MontajXato as e:
        if mid:
            await tg(s, "deleteMessage", chat_id=chat, message_id=mid)
        sabab = str(e)
        if sabab == "ulanmagan":
            sabab = _MT["sabab"]
        tugma = {"text": "📁 Shu yerdan yuklash", "web_app": {"url": f"{URL}/?bolim=aiMontaj"}}
        await tg(s, "sendMessage", chat_id=chat, reply_to_message_id=msg["message_id"], parse_mode="HTML",
                 text="Bu faylni chatdan olib bo'lmadi.\nPastdagi tugmani bosib, <b>Audio yuklash</b> orqali yuklang (50 MB gacha) 👇"
                      + (f"\n\nSababi: {html.escape(sabab)}" if admin((msg.get("from") or {}).get("id")) else ""),
                 **({"reply_markup": {"inline_keyboard": [[tugma]]}} if msg["chat"].get("type") == "private" else {}))


HAVOLA_RE = re.compile(r"/yukla/([0-9a-f]{24}\.(?:mp4|mp3|m4a))")


async def havoladan_yubor(s, uid, fayl):
    """Foydalanuvchi to'liq sifat havolasini botga yubordi — o'sha faylni videoning o'zi qilib yuboramiz."""
    yol = os.path.join(KATTA_PAPKA, fayl)
    if not os.path.exists(yol):
        return await tg(s, "sendMessage", chat_id=uid, text="Bu havola eskirgan: fayl serverdan o'chgan. Videoni qayta tayyorlang.")
    m = await tg(s, "sendMessage", chat_id=uid, text=f"⏳ Video yuborilmoqda ({os.path.getsize(yol) / 1048576:.0f} MB)…")
    turi = "video" if fayl.endswith(".mp4") else "audio"
    ok = await mt_yubor(uid, yol, turi, ((await B.profil_ol(uid)).get("matn") or VIDEO_MATN) if turi == "video" else TAYYOR_MATN, "Montajchi")
    mid = (m.get("result") or {}).get("message_id")
    if ok and mid:
        await tg(s, "deleteMessage", chat_id=uid, message_id=mid)
    elif not ok:
        await tg(s, "sendMessage", chat_id=uid, text="Hozircha bu hajmdagi faylni chatga yuborib bo'lmadi. Havola orqali yuklab oling."
                 + (f"\n\nSababi: {_MT['sabab']}" if admin(uid) else ""))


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
    elif chat and shaxsiy and HAVOLA_RE.search(matn):
        asyncio.get_running_loop().create_task(havoladan_yubor(request.app["s"], chat, HAVOLA_RE.search(matn)[1]))
    elif chat and shaxsiy and admin(uid) and matn.split("@")[0].lower() == "/tafsilot":
        t = TAFSILOT.get(uid) or "Bot yangilangandan beri montaj qilmagansiz. Avval bitta montaj qiling, keyin /tafsilot deb yozing."
        for i in range(0, min(len(t), 12000), 4000):
            await tg(request.app["s"], "sendMessage", chat_id=chat, text=t[i:i + 4000])
    elif chat and shaxsiy and admin(uid) and matn.split("@")[0].lower() in ("/limit", "/limitlar"):
        await tg(request.app["s"], "sendMessage", chat_id=chat, text=limit_matn(), disable_web_page_preview=True)
    elif chat and shaxsiy and admin(uid) and matn.split("@")[0].lower() in ("/ishlar", "/ish", "/navbat"):
        await tg(request.app["s"], "sendMessage", chat_id=chat, text=ishlar_matn())
    elif chat and shaxsiy and admin(uid) and matn.split("@")[0].lower() in ("/statistika", "/stat"):
        await tg(request.app["s"], "sendMessage", chat_id=chat, text=stat_matn())
    elif chat and shaxsiy and admin(uid) and matn.split("@")[0].lower() in ("/baza", "/zaxira"):
        await tg(request.app["s"], "sendMessage", chat_id=chat, text=await baza_holati())
    elif chat and shaxsiy and (matn.startswith(("/video", "/rasm")) or matn == "🎞 Video montaj"):
        await rasm_boshla(request.app["s"], chat, uid)
    elif chat and shaxsiy and matn == BEKOR and BOT_RASM.get(uid, {}).get("av"):
        BOT_RASM.pop(uid, None)
        await tg(request.app["s"], "sendMessage", chat_id=chat, text="Bekor qilindi.", reply_markup={"remove_keyboard": True})
    elif chat and shaxsiy and BOT_RASM.get(uid, {}).get("av") and (
            matn == YUBORILDI or matn.split("@")[0].lower() in ("/yuborildi", "/yoborildi", "/tayyor", "/tugadi")):
        asyncio.get_running_loop().create_task(av_tugadi(request.app, chat, msg["from"]))
    elif chat and shaxsiy and matn == YUBORILDI:
        await tg(request.app["s"], "sendMessage", chat_id=chat, reply_markup={"remove_keyboard": True},
                 text="Montaj allaqachon boshlangan bo'lsa, tayyor video shu chatga keladi. Yangisini boshlash uchun audioni qayta yuboring.")
    elif chat and shaxsiy and (matn.split("@")[0].lower() in ("/yuborildi", "/yoborildi", "/tayyor", "/tugadi")):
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
        if dt == "av":
            await av_boshla(ss, cq)
        elif dt == "vm":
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
        elif dt.startswith(("qh:", "fh:", "th:")):
            await toplam_tugma(ss, cq)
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


VAQT = {"audio": "⏳ Audio fayl montaji 5 daqiqadan 10 daqiqagacha vaqt ichida tayyor bo'ladi.",
        "video": "⏳ Video montaj 10 daqiqadan 15 daqiqagacha vaqt ichida tayyor bo'ladi.",
        "ikki": "⏳ Audio + video montaj 15 daqiqadan 20 daqiqagacha vaqt ichida tayyor bo'ladi."}
VAQT_ORALIQ = {"audio": (5, 10), "video": (10, 15), "ikki": (15, 20)}      # daqiqa, navbat bo'lmaganda
FON_ISHLAR = set()
ORTA = {"audio": 150.0, "video": 240.0}      # bitta ish yo'lakni o'rtacha qancha band qiladi (soniya) — haqiqiy ishlardan o'rganib boradi


def orta_organ(rec):
    t = time.time() - rec.pop("_t0", time.time())
    if rec.get("yolak") in ORTA and t > 20:
        ORTA[rec["yolak"]] = 0.8 * ORTA[rec["yolak"]] + 0.2 * min(t, 1800)


def navbat_kut(tur, n=None, ish=None):
    """Navbatda qancha kutiladi -> (soniya, oldinda nechta ish). n — navbatdagi o'rni; None — hali buyurtma berilmagan."""
    y = "video" if tur == "video" else "audio"
    q = NAVBAT[y]
    if n is None:
        n = len(q.kut) + 1 if sum(q.faol.values()) >= q.joy else 0
    kut, oldinda = n / q.joy * ORTA[y], n - 1 + q.joy if n else 0
    if tur == "ikki":                              # audio qismidan keyin video navbati ham bor
        v = NAVBAT["video"]
        vn = len(v.kut) + sum(v.faol.values()) + sum(1 for i, x in ISHLAR.items() if i != ish and x.get("montaj") == "av" and x.get("yolak") == "audio"
                                                     and x["holat"] in ("navbat", "ishlanmoqda"))
        kut += max(0.0, vn / v.joy * ORTA["video"] - kut - ORTA["audio"])
        oldinda = max(oldinda, vn)
    return kut, oldinda


def vaqt_matn(tur, n=None, ish=None):
    """«Qancha vaqtda tayyor bo'ladi»: navbat bo'lmasa — odatdagi matn, ko'p buyurtma bo'lsa — navbatga qarab hisoblangani."""
    kut, oldinda = navbat_kut(tur, n, ish)
    if kut < 90 or not oldinda:
        return VAQT[tur]
    a, b = VAQT_ORALIQ[tur]
    a = max(a, 5 * round((a + kut / 60 * 0.8) / 5))
    b = max(a + 5, 5 * round((b + kut / 60 * 1.2) / 5))
    if ish in ISHLAR:
        ISHLAR[ish]["vq"] = [a, b, time.time()]
    nom = {"audio": "Audio fayl montaji", "video": "Video montaj", "ikki": "Audio + video montaj"}[tur]
    return f"⏳ Hozir buyurtmalar ko'p: oldingizda {oldinda} ta ish bor. {nom} taxminan {a} daqiqadan {b} daqiqagacha vaqt ichida tayyor bo'ladi."


def qolgan_vaqt(rec):
    """Ilovada ko'rinadigan qolgan vaqt (navbatda turgan ishlar uchun)."""
    if not rec.get("vq"):
        return ""
    a, b, t = rec["vq"]
    d = (time.time() - t) / 60
    if b - d < 2:
        return "Ozgina qoldi, montajingiz tez orada tayyor bo'ladi"
    return f"Buyurtmalar ko'p: yana taxminan {max(1, round(a - d))} daqiqadan {round(b - d)} daqiqagacha"


def buyurtma_xabari(app, uid, tur, navbat=0, ish=None):
    """Ilovadan buyurtma berilganda chatga «qabul qilindi» xabari (javobni kutib turmaymiz)."""
    vaqt = vaqt_matn(tur, navbat or 0, ish)

    async def yubor():
        try:
            await tg(app["s"], "sendMessage", chat_id=uid, text="✅ Buyurtmangiz qabul qilindi!\n\n" + vaqt + "\nTayyor bo'lgach, shu chatga yuboriladi.")
        except Exception:
            log.exception("Buyurtma xabari")
    t = asyncio.get_running_loop().create_task(yubor())
    FON_ISHLAR.add(t)
    t.add_done_callback(FON_ISHLAR.discard)


YUBORILDI, BEKOR = "✅ Yuborildi", "❌ Bekor qilish"


async def av_boshla(s, cq):
    """«Audio + video montaj» tugmasi: audio eslab qolinadi, endi rasmlar kutiladi."""
    msg, uid = cq.get("message") or {}, cq["from"]["id"]
    chat, asl = msg["chat"]["id"], msg.get("reply_to_message") or {}
    obj = next((asl[k] for k in ("voice", "audio", "video", "video_note", "document") if asl.get(k)), None)
    if not obj:
        return await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="Audio topilmadi, uni qayta yuboring.", show_alert=True)
    await tg(s, "answerCallbackQuery", callback_query_id=cq["id"])
    try:
        obj = await kichik_obj(s, {"chat": msg["chat"], "message_id": asl.get("message_id")}, obj)
    except M.MontajXato:
        return await tg(s, "sendMessage", chat_id=chat, text="Audioni olib bo'lmadi, uni qayta yuboring.")
    BOT_RASM[uid] = {"faol": True, "rasmlar": [], "vaqt": time.time(),
                     "av": {"f": obj["file_id"], "nom": (obj.get("file_name") or obj.get("title") or "Tabrik")[:60]}}
    await tg(s, "sendMessage", chat_id=chat, parse_mode="HTML",
             text="🖼 <b>Endi rasmlarni yuboring</b>\n\nBir nechtasini birdan yuborishingiz mumkin. "
                  f"Hammasini yuborib bo'lgach, pastdagi <b>{YUBORILDI}</b> tugmasini bosing — montaj boshlanadi.",
             reply_markup={"keyboard": [[{"text": YUBORILDI}], [{"text": BEKOR}]], "resize_keyboard": True, "is_persistent": True})


async def av_tugadi(app, chat, user):
    """Rasmlar yuborib bo'lindi: ilovadagi sozlamalar (avto matn, musiqalar) bilan audio + video montaj boshlanadi."""
    s, uid = app["s"], user["id"]
    r = BOT_RASM.get(uid) or {}
    if not r.get("av") or r.get("ishda"):               # ikki marta bosilsa ikkinchi ish ochilmasin
        return
    rasmlar = [x for x in r.get("rasmlar") or [] if x]
    if not rasmlar:
        r["faol"] = True
        return await tg(s, "sendMessage", chat_id=chat, text=f"Hali rasm kelmadi. Rasmlarni yuboring, keyin «{YUBORILDI}» tugmasini bosing.")
    r["ishda"] = True
    pr = await B.profil_ol(uid)
    p = {"ovoz_f": r["av"]["f"], "ovoz_s": imzo(r["av"]["f"]), "nom": r["av"]["nom"], "qoshiq_rejim": "avto",
         "fonlar": pr.get("fonlar") or [], "qoshiqlar": pr.get("qoshiqlar") or [], "rasmlar": [{"f": f, "s": imzo(f)} for f in rasmlar],
         "sozlama": {k: pr.get(k) for k in ("fon", "qoshiq_max", "tozala", "exo", "matn", "bosh", "ijrochi", "muqova")}}
    j = await ai_ish(app, user, p, tempfile.mkdtemp(prefix="av_"))
    if not j["ok"]:
        r.update(faol=True, ishda=False)               # rasmlar saqlanib turadi: olmos olib, qayta bosish mumkin
        return await tg(s, "sendMessage", chat_id=chat, text=j["xato"] + f"\n\nRasmlaringiz saqlanib turibdi: keyin «{YUBORILDI}» tugmasini qayta bosing.",
                        reply_markup={"inline_keyboard": [[{"text": "💎 Olmos sotib olish", "callback_data": "ol"}]]} if j.get("kod") == "olmos" else None)
    BOT_RASM.pop(uid, None)
    await tg(s, "sendMessage", chat_id=chat, text=f"✅ {len(rasmlar)} ta rasm qabul qilindi!", reply_markup={"remove_keyboard": True})
    await tg(s, "sendMessage", chat_id=chat, text="✅ Buyurtmangiz qabul qilindi!\n\n" + vaqt_matn("ikki", j.get("navbat") or 0, j["ish"]) + "\nTayyor video shu chatga keladi.",
             reply_markup={"inline_keyboard": [[{"text": "📊 Jarayonni ko'rish", "web_app": {"url": URL + "/?ekran=tayyorvideo"}}]]})


async def rasm_keldi(s, chat, uid, msg):
    r = BOT_RASM[uid]
    if msg.get("photo"):
        fid = max(msg["photo"], key=lambda p: p.get("file_size") or p.get("width", 0) * p.get("height", 0))["file_id"]
    else:
        fid = msg["document"]["file_id"]
    if len(r["rasmlar"]) >= RASM_MAX:
        if len(r["rasmlar"]) == RASM_MAX:
            r["rasmlar"].append(None)   # ogohlantirish bir marta
            await tg(s, "sendMessage", chat_id=chat, text=f"⚠️ Ko'pi bilan {RASM_MAX} ta rasm. {YUBORILDI if r.get('av') else '/yuborildi'} ni bosing.")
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
             text="🎞 Endi «Video yasash» bo'limini oching — rasmlar o'sha yerda turibdi. Audio tanlab, «Video tayyorlash»ni bosing.\n\n" + vaqt_matn("video"),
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
    if r.get("faol") or r.get("av"):
        return web.json_response({"ok": True, "rasmlar": [], "kutilmoqda": True})
    rasmlar = [x for x in (r.get("rasmlar") or []) if x]
    BOT_RASM.pop(user["id"], None)
    return web.json_response({"ok": True, "rasmlar": [{"f": f, "s": imzo(f)} for f in rasmlar]})


TAYYOR_MATN = "🎵 Tabrik montaji tayyor!\n\nTayyorladi:\n@Montaj_qiluvchi_bot"       # tayyor audio montaj ostidagi yozuv
VIDEO_MATN = "🎬 Videongiz tayyor!\n\nTayyorladi:\n@Montaj_qiluvchi_bot"              # avto matn qo'yilmagan bo'lsa — video ostidagi yozuv
TOIFA_TUGMALAR = [("Tug'ilgan kun", "tugilgan"),
                  ("Onaga — o'g'lidan", "ona_ogil"),
                  ("Onaga — qizidan", "ona_qiz"),
                  ("Dadaga — o'g'lidan", "dada_ogil"),
                  ("Dadaga — qizidan", "dada_qiz"),
                  ("O'g'il", "ogil"),
                  ("Qiz", "qiz"),
                  ("Akaga — singlisidan", "aka_singil"),
                  ("Akaga — ukasidan", "aka_uka"),
                  ("Opaga — ukasidan", "opa_uka"),
                  ("Opaga — singlisidan", "opa_singil"),
                  ("Ukaga — akasidan", "uka_aka"),
                  ("Ukaga — opasidan", "uka_opa"),
                  ("Singilga — akasidan", "singil_aka"),
                  ("Singilga — opasidan", "singil_opa"),
                  ("Amma", "amma"),
                  ("Xola", "xola"),
                  ("Amaki, tog'a", "amaki"),
                  ("Turmush o'rtoq (ayol)", "ayol"),
                  ("Turmush o'rtoq (erkak)", "erkak"),
                  ("Do'st", "dost"), ("Dugona", "dugona")]


def qoshiq_nomi(obj):
    nom, ijrochi = obj.get("title") or os.path.splitext(obj.get("file_name") or "Qo'shiq")[0], obj.get("performer") or ""
    if not ijrochi:
        for ajr in (" - ", " – ", " — "):
            if ajr in nom:
                ijrochi, nom = [y.strip() for y in nom.split(ajr, 1)]
                break
    return nom, ijrochi


# ---------- Bot egasi birdan ko'p musiqa yuborsa: hammasiga BITTA xabar va bitta tugma ----------
TAFSILOT = {}   # bot egasi -> oxirgi montajining to'liq hisoboti (/tafsilot)
YIGIN = {}      # chat -> {"l": [msg], "t": task}
TOPLAM = {}     # id -> [obj]


async def yigin_tugadi(s, chat):
    await asyncio.sleep(3)
    l = YIGIN.pop(chat)["l"]
    if len(l) == 1:
        return await fayl_keldi(s, l[0], yigilgan=True)
    objlar, katta, kut = [], [], None
    for m in sorted(l, key=lambda m: m["message_id"]):
        o = m.get("audio") or m.get("document")
        if (o.get("file_size") or 0) > TG_YUKLASH_MAX and not kut:
            kut = ((await tg(s, "sendMessage", chat_id=chat, text="⏳ 20 MB dan katta fayllar qabul qilinmoqda. Biroz kuting…")).get("result") or {}).get("message_id")
        try:
            objlar.append(await kichik_obj(s, m, o))
        except M.MontajXato as e:
            katta.append((o, _MT["sabab"] if str(e) == "ulanmagan" else str(e)))
    if kut:
        await tg(s, "deleteMessage", chat_id=chat, message_id=kut)
    matn = ""
    if katta:
        matn = "\n\n⚠️ Katta fayl, saqlab bo'lmadi:\n" + "\n".join(f"• {qoshiq_nomi(o)[0][:50]} — {x}" for o, x in katta[:10])
    if not objlar:
        return await tg(s, "sendMessage", chat_id=chat, text=matn.strip())
    k = os.urandom(4).hex()
    TOPLAM[k] = objlar
    while len(TOPLAM) > 50:
        TOPLAM.pop(next(iter(TOPLAM)))
    royxat = "\n".join(f"{i + 1}. {qoshiq_nomi(o)[0][:50]}" for i, o in enumerate(objlar[:30]))
    await tg(s, "sendMessage", chat_id=chat, reply_to_message_id=l[-1]["message_id"],
             text=f"🎵 {len(objlar)} ta musiqa qabul qilindi:\n\n{royxat}" + ("\n…" if len(objlar) > 30 else "") + matn
                  + "\n\nHammasini qayerga saqlaymiz? 👇",
             reply_markup={"inline_keyboard": [[{"text": f"🎤 Hammasi qo'shiq ({len(objlar)})", "callback_data": "qh:" + k}],
                                               [{"text": f"🎼 Hammasi fon musiqa ({len(objlar)})", "callback_data": "fh:" + k}]]})


async def toplam_kayfiyat(s, objlar):
    """Birdan saqlangan fon musiqalarning kayfiyati fonda, navbat bilan aniqlanadi."""
    for o in objlar:
        papka = tempfile.mkdtemp(prefix="fon_")
        try:
            await B.fon_kayfiyat(o["file_id"], await kayfiyat_aniqla(s, await tg_yukla(s, o["file_id"], papka, "fon")))
        except Exception:
            log.exception("Fon kayfiyati")
        finally:
            shutil.rmtree(papka, ignore_errors=True)


async def toplam_tugma(s, cq):
    amal, k, *q = cq["data"].split(":")
    msg, uid, objlar = cq.get("message") or {}, cq["from"]["id"], TOPLAM.get(k)

    async def javob(t):
        await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text=t)
    if not admin(uid):
        return await javob("Umumiy bazaga faqat bot egasi qo'sha oladi.")
    if not objlar:
        return await javob("Bot yangilangan, ro'yxat eskirgan. Musiqalarni qayta yuboring.")
    n, xato, klav = len(objlar), 0, []
    for o in objlar:
        nom, ijr = qoshiq_nomi(o)
        try:
            if amal == "fh":
                await B.fon_qosh(o["file_id"], nom[:120], "", int(o.get("duration") or 0), uid)
            else:
                await B.qosh(o["file_id"], nom[:120], ijr[:120], q[0] if q else "boshqa", int(o.get("duration") or 0), uid)
        except Exception:
            log.exception("To'plam")
            xato += 1
    if amal == "fh":
        matn = f"✅ {n - xato} ta fon musiqa saqlandi!\n\nKayfiyatini (kayfiyatli yoki ta'sirli) bot bir necha daqiqada o'zi aniqlaydi."
        YIGIN["_"] = asyncio.get_running_loop().create_task(toplam_kayfiyat(s, list(objlar)))
    elif amal == "qh":
        matn = (f"✅ {n - xato} ta qo'shiq bazaga saqlandi!\n\nHammasi bitta toifaga tegishli bo'lsa, tanlang 👇\n"
                "Har xil bo'lsa: Montajchi → Musiqalar → Qo'shiqlar → «Boshqa» bo'limida bittalab o'tkazing.")
        klav = [[{"text": t, "callback_data": f"th:{k}:{i}"} for t, i in TOIFA_TUGMALAR[a:a + 2]] for a in range(0, len(TOIFA_TUGMALAR), 2)]
    else:
        matn = f"✅ {n - xato} ta qo'shiq saqlandi\nToifa: {dict((i, t) for t, i in TOIFA_TUGMALAR).get(q[0], q[0])}"
    if xato:
        matn += f"\n\n⚠️ {xato} tasi saqlanmadi, ularni qayta yuboring."
    await tg(s, "editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=matn,
             reply_markup={"inline_keyboard": klav})
    await javob("✅ Saqlandi")


async def tugma_bosildi(s, cq):
    """Chatdagi qo'shiq ostidagi tugmalar: bazaga qo'shish va toifa tanlash.
    Qo'shiq ma'lumoti bot javob bergan asl xabardan (reply_to_message) olinadi."""
    data, msg = cq.get("data", ""), cq.get("message") or {}
    asl = msg.get("reply_to_message") or {}
    obj = asl.get("audio") or asl.get("document") or asl.get("voice") or {}
    if not obj.get("file_id"):
        await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="Qo'shiq topilmadi, uni qayta yuboring.")
        return
    nom, ijrochi = qoshiq_nomi(obj)
    if not admin((cq.get("from") or {}).get("id")):
        await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="Umumiy bazaga faqat bot egasi qo'sha oladi.")
        return
    try:
        try:
            obj = await kichik_obj(s, {"chat": msg["chat"], "message_id": asl.get("message_id")}, obj)
        except M.MontajXato:
            return await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="Faylni olib bo'lmadi, uni qayta yuboring.", show_alert=True)
        if data == "fon" or data.startswith("fk:"):
            if data == "fon":
                await tg(s, "answerCallbackQuery", callback_query_id=cq["id"], text="⏳ Saqlanmoqda, kayfiyati aniqlanmoqda…")
            papka = tempfile.mkdtemp(prefix="fon_")
            try:
                if data == "fon":
                    await B.fon_qosh(obj["file_id"], nom[:120], "", int(obj.get("duration") or 0), cq["from"]["id"])   # avval saqlaymiz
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


def yangi_ish(uid, user=None, nom="", amal="aiMontaj"):
    """nom, amal — ilovadagi «Jarayonda» ro'yxatida ko'rinishi uchun (ish qayerdan boshlanganidan qat'i nazar)."""
    ish = os.urandom(6).hex()
    u = user or {}
    kim = " ".join(str(u.get(k) or "") for k in ("first_name", "last_name")).strip()[:40]
    ISHLAR[ish] = {"uid": uid, "holat": "navbat", "vaqt": time.time(),
                   "nom": os.path.splitext(str(nom or ""))[0][:40] or "Montaj", "am": amal,
                   "kim": (kim + (f" (@{u['username']})" if u.get("username") else "")).strip()}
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
    olmos = 0
    for tur, n in rec.pop("olmoslar", None) or [(rec.get("tur_ol", "audio"), rec.pop("olmos", 0) or 0)]:
        try:
            if n == "bepul":
                await B.bepul_ishlat(user_id, tur, -1)
                await tg(s, "sendMessage", chat_id=user_id, text=f"🎁 Bepul {'video' if tur == 'video' else 'audio'} montajingiz qaytarildi — yana foydalanishingiz mumkin.")
            elif n:
                rec["qoldi"] = await B.balans_qosh(user_id, n)
                olmos += n
        except Exception:
            log.exception("Olmos qaytarilmadi")
    rec["olmos"] = 0
    if olmos:
        await tg(s, "sendMessage", chat_id=user_id, text=f"💎 {olmos} ta olmos hisobingizga qaytarildi. Hisobingizda: {rec['qoldi']} olmos")


def navbatga(app, user_id, ish_fn, papka, ish, yolak):
    """Ishni o'z navbatiga qo'yadi -> oldinda kutayotganlar soni."""
    ISHLAR[ish]["yolak"] = yolak
    navbat_f, oldinda = NAVBAT[yolak].qosh(user_id, ISHLAR[ish])
    ISHLAR[ish]["_ish"] = asyncio.get_running_loop().create_task(navbatda(app, user_id, ish_fn, papka, ish, yolak, navbat_f))
    return oldinda


async def yolak_almash(user_id, rec, yangi):
    """Audio qismi tugadi — audio joyini boshqalarga bo'shatib, video navbatiga turamiz."""
    orta_organ(rec)
    NAVBAT[rec["yolak"]].tugadi(user_id)
    rec["yolak"] = None
    f, _ = NAVBAT[yangi].qosh(user_id, rec)
    await f
    rec["_t0"] = time.time()
    rec.update(yolak=yangi, bosqich="Video chizilmoqda")


async def navbatda(app, user_id, ish_fn, papka, ish, yolak, navbat_f):
    """ish_fn() -> (fayl, turi, izoh). Har yo'lak o'z navbati bilan bajariladi, natija chatga yuboriladi."""
    s = app["s"]
    rec = ISHLAR.get(ish, {})
    try:
        await navbat_f
        rec["_t0"] = time.time()
        rec["bosqich"] = ""
        rec["holat"] = "ishlanmoqda"
        rec.setdefault("foiz", 2)
        natija = await ish_fn()
        if rec.get("_topshir"):                    # yangi versiyaga topshirildi — natijani o'sha yuboradi
            return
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
            if await mt_yubor(user_id, os.path.join(KATTA_PAPKA, katta), turi, caption, rec["katta_nom"], bz,
                              lambda u: rec.update(foiz=int(90 + 9 * u), bosqich=f"Telegram'ga yuklanmoqda: {int(100 * u)}%")):
                await qoldiq_yubor(s, user_id, qoldiq)
                rec.update(holat="tayyor", f="", turi=turi, izoh=toliq, foiz=100)
                return
            # 2) Bo'lmasa — havola + 50 MB lik nusxa
            if ADMIN_IDS and not _MT["aytildi"]:
                _MT["aytildi"] = True
                await tg(s, "sendMessage", chat_id=min(ADMIN_IDS), text="⚠️ 50 MB dan katta fayl chatga to'liq sifatda yuborilmadi, havola berildi.\n"
                         f"Sababi: {_MT['sabab'] or 'nomaʼlum'}\n\nHolatni /baza buyrug'i bilan tekshirasiz.")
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
        rec["_yuborilmoqda"] = True
        fid = await tg_fayl(s, user_id, out, turi, caption, bz, mid)
        if not fid:
            raise M.MontajXato("Faylni yuborib bo'lmadi.")
        rec["mid"] = mid + await qoldiq_yubor(s, user_id, qoldiq)
        rec.update(holat="tayyor", f=fid if fid != "ok" else "", turi=turi, izoh=toliq, foiz=100, ketdi=round((time.time() - rec["vaqt"]) / 60, 1))
    except M.MontajXato as e:
        if rec.get("_topshir"):
            return
        rec.update(holat="xato", xato=str(e))
        await olmos_qaytar(s, user_id, rec)
        await tg(s, "sendMessage", chat_id=user_id, text=f"❌ {e}")
    except Exception:
        if rec.get("_topshir"):
            return
        log.exception("Ishda xato")
        rec.update(holat="xato", xato="Kutilmagan xato")
        await tg(s, "sendMessage", chat_id=user_id, text="❌ Kutilmagan xato. Qaytadan urinib ko'ring.")
        await olmos_qaytar(s, user_id, rec)
    finally:
        if rec.get("yolak"):
            if rec.get("holat") == "tayyor":
                orta_organ(rec)
            NAVBAT[rec["yolak"]].tugadi(user_id)
        if not rec.get("_topshir"):                # topshirilayotgan ishning fayllari hali kerak
            shutil.rmtree(papka, ignore_errors=True)
        if rec.get("holat") == "tayyor" and rec.get("montaj"):
            stat_qosh(user_id, rec["montaj"])
            await sarf_saqla()
        if rec.get("holat") == "tayyor":
            yech = [n for _, n in rec.get("olmoslar") or [("", rec.get("olmos"))]]
            sarf, qator = sum(n for n in yech if isinstance(n, int)), []
            if "bepul" in yech:
                q = await B.bepul(user_id)
                qator.append(f"🎁 Bepul montajdan foydalanildi. Qolgan bepul: {q['audio']} ta audio · {q['video']} ta video")
            if sarf:
                qator.append(f"💎 Montaj uchun {sarf} ta olmos yechildi.")
            if qator:
                await tg(s, "sendMessage", chat_id=user_id, text="\n".join(qator) + f"\n💎 Hisobingizda: {rec.get('qoldi', 0)} olmos")


# ---------------- Chatga yuborilgan fayl -> "Montaj qilish" tugmasi ----------------
async def fayl_keldi(s, msg, yigilgan=False):
    chat = msg["chat"]["id"]
    musiqa = msg.get("audio") or (msg.get("document") if str((msg.get("document") or {}).get("mime_type", "")).startswith("audio/") else None)
    if musiqa and not yigilgan and admin((msg.get("from") or {}).get("id")):       # ketma-ket kelganlarini 3 s yig'amiz
        y = YIGIN.setdefault(chat, {"l": []})
        y["l"].append(msg)
        if y.get("t"):
            y["t"].cancel()
        y["t"] = asyncio.get_running_loop().create_task(yigin_tugadi(s, chat))
        return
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
        if (chat, msg["message_id"]) not in KATTA_OBJ:     # fonda: Telegram javobni uzoq kutsa, xabarni qayta yuboradi
            t = asyncio.get_running_loop().create_task(katta_keldi(s, msg, obj))
            FON_ISHLAR.add(t)
            t.add_done_callback(FON_ISHLAR.discard)
            return
        obj = KATTA_OBJ[(chat, msg["message_id"])]
    f = obj["file_id"]
    from urllib.parse import quote
    url = f"{URL}/?ovoz={quote(f)}&s={imzo(f)}&n={quote(nom[:40])}"
    tugma = ({"text": "🤖 Montaj qilish", "web_app": {"url": url}} if msg["chat"].get("type") == "private"
             else {"text": "🤖 Montaj qilish", "url": url})
    av_tugma = [{"text": "🎬 Audio + video montaj", "callback_data": "av"}]
    klaviatura = [[tugma], av_tugma] if msg["chat"].get("type") == "private" else [[tugma]]
    qoshiqmi = bool(msg.get("audio")) or str(obj.get("mime_type", "")).startswith("audio/")
    egasi = admin((msg.get("from") or {}).get("id"))
    qoshiqmi = qoshiqmi and egasi and not msg.get("voice")   # musiqani faqat bot egasi qo'sha oladi
    if qoshiqmi:
        klaviatura = klaviatura + [[{"text": "🎼 Fon musiqa sifatida saqlash", "callback_data": "fon"}],
                      [{"text": "🎤 Qo'shiq sifatida saqlash", "callback_data": "qosh"}]]
    await tg(s, "sendMessage", chat_id=chat, reply_to_message_id=msg["message_id"], parse_mode="HTML",
             text=(f"🎵 <b>{nom[:40]}</b> qabul qilindi!\n\n{vaqt_matn('audio')}\n{vaqt_matn('ikki')}\n\n🤖 <b>Montaj qilish</b> — tabrik sifatida montaj qilinadi\n\n"
                   "Yoki botga saqlang (hamma foydalanuvchilar uchun):\n"
                   "🎼 <b>Fon musiqa</b> — tabrik ostida chaladi\n🎤 <b>Qo'shiq</b> — tabrik oxiriga qo'yiladi"
                   if qoshiqmi else
                   f"🎙 <b>{nom[:40]}</b> qabul qilindi!\n\n{vaqt_matn('audio')}\n{vaqt_matn('ikki')}\n\n🤖 <b>Montaj qilish</b> — tabrik sifatida montaj qilinadi.\n"
                   "🎬 <b>Audio + video montaj</b> — rasmlaringiz bilan bitta tayyor video bo'ladi.\n\n"
                   "Boshlash uchun tugmani bosing 👇"),
             reply_markup={"inline_keyboard": klaviatura})


# ---------------- Montaj ishi ----------------
NOMLAR = {"qirqish": "✂️ Qirqildi", "mp3": "🎵 MP3 tayyor", "musiqa": "🎶 Musiqa qo'shildi",
          "format": "📐 Format tayyor", "audio": "🎧 Audio montaj tayyor"}


async def sher_oqi_ish(app, ish, p, fayllar, papka):
    """She'r o'qish: yozib olingan ovoz professional montaj qilinadi."""
    s = app["s"]

    def jarayon(foiz, matn):
        if ish in ISHLAR:
            ISHLAR[ish].update(foiz=int(foiz), bosqich=matn)
    jarayon(3, "Fon musiqa tanlanmoqda")
    fon, musiqa = str(p.get("fon") or ""), None
    if fon != "yoq":
        if not fon:                                    # avto: she'rga yaraydigan ta'sirli musiqa (FON_QOIDA hisobga olinadi)
            fonlar = await B.fon_royxat()
            fon = fon_tanla(fonlar, ["tanishuv", "sher"], "")[1]["f"] if fonlar else ""
        if fon:
            musiqa = await musiqa_yukla(s, fon, papka, "sher_fon", "fon")
    out, info = await M.sher_oqi(fayllar[0], musiqa, papka, bool(p.get("exo")), jarayon)
    nom, bz = str(p.get("nom") or "").strip()[:60] or "She'r", bezak_sozlama(p.get("sozlama"))
    out, bezak = await bezak_qoll(s, out, papka, nom, bz)
    if ish in ISHLAR:
        ISHLAR[ish]["dur"] = M.vaqt_yoz(info["dur"])
    return out, "audio", f"🎤 {nom}\n\nTayyorladi:\n@Montaj_qiluvchi_bot", bezak


async def oddiy_ish(amal, p, fayllar, papka, app=None, ish=None):
    if amal == "sherOqi":
        return await sher_oqi_ish(app, ish, p, fayllar, papka)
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


async def formani_oqi(request, papka, max_fayl=6, max_mb=MAX_MB, rasmlar=None):
    """multipart: fayllar papkaga yoziladi -> (fayllar[(path, asl_nom)], maydonlar, user)"""
    fayllar, maydon = [], {}
    reader = await request.multipart()
    async for part in reader:
        if part.filename:
            rasmmi = rasmlar is not None and part.name == "rasm"
            if len(rasmlar if rasmmi else fayllar) >= (60 if rasmmi else max_fayl):
                raise web.HTTPBadRequest(text="Ko'pi bilan 60 ta rasm." if rasmmi else f"Ko'pi bilan {max_fayl} ta fayl.")
            ext = os.path.splitext(part.filename)[1][:6] or ".bin"
            path = os.path.join(papka, f"rasm{len(rasmlar):03d}.jpg" if rasmmi else f"in{len(fayllar)}{ext}")
            hajm = 0
            with open(path, "wb") as f:
                while chunk := await part.read_chunk(1 << 16):
                    hajm += len(chunk)
                    if hajm > max_mb * 1048576:
                        raise web.HTTPBadRequest(text=f"«{part.filename}» {max_mb} MB dan katta.")
                    f.write(chunk)
            if rasmmi:
                rasmlar.append(path)
            else:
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


async def tg_saqla(s, chat_id, path, nom, hujjat=False, _urinish=0):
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
        kut = (d.get("parameters") or {}).get("retry_after")
        if kut and kut <= 40 and _urinish < 2:            # Telegram "sekinroq" dedi — kutib, qayta yuboramiz
            await asyncio.sleep(kut + 0.5)
            return await tg_saqla(s, chat_id, path, nom, hujjat, _urinish + 1)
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


# ---------------- Tayyorlangan musiqalar (tez montaj) ----------------
# Bot bo'sh turganda bazadagi musiqa va qo'shiqlar oldindan yuklab olinib, tekislab qo'yiladi (M.kesh_tayyorla).
KESH_MAX = 1500 * 1024 * 1024
KESH_ISH = {"kutmoqda": {}, "tayyor": set(), "jami": 0}        # kutmoqda: {(file_id, tur, max_sek): True} — hozirgina ishlatilganlari oldin


async def musiqa_yukla(s, file_id, papka, nom, tur=None, max_sek=420):
    """tg_yukla kabi, lekin musiqa fayli serverda saqlanadi: keyingi safar qayta yuklab olinmaydi."""
    bosh = "m_" + hashlib.sha1(file_id.encode()).hexdigest()[:32]
    if tur and (file_id, tur, max_sek) not in KESH_ISH["tayyor"] and len(KESH_ISH["kutmoqda"]) < 200:
        KESH_ISH["kutmoqda"][(file_id, tur, max_sek)] = True
    try:
        for f in (os.listdir(M.KESH) if os.path.isdir(M.KESH) else []):
            if f.startswith(bosh + "."):
                y = os.path.join(papka, nom + os.path.splitext(f)[1])
                shutil.copyfile(os.path.join(M.KESH, f), y)
                os.utime(os.path.join(M.KESH, f))
                return y
    except OSError:
        log.exception("Musiqa keshi")
    y = await tg_yukla(s, file_id, papka, nom)
    try:
        os.makedirs(M.KESH, exist_ok=True)
        q = os.path.join(M.KESH, bosh + os.path.splitext(y)[1])
        shutil.copyfile(y, q + "~")
        os.replace(q + "~", q)
    except OSError:
        log.exception("Musiqa keshi")
    return y


def kesh_hajm(tozala=True):
    """Kesh hajmi; chegaradan oshsa, eng ko'p vaqt ishlatilmaganlari o'chiriladi -> (hajm, chegara)."""
    if not os.path.isdir(M.KESH):
        return 0, KESH_MAX
    l = sorted((os.stat(p).st_mtime, os.path.getsize(p), p) for p in (os.path.join(M.KESH, f) for f in os.listdir(M.KESH)))
    hajm = sum(x[1] for x in l)
    chegara = min(KESH_MAX, int((shutil.disk_usage(M.KESH).free + hajm) * 0.4))
    for _, h, p in l if tozala else []:
        if hajm <= chegara:
            break
        os.remove(p)
        hajm -= h
        KESH_ISH["tayyor"].clear()                     # o'chirilgani keyin qayta tayyorlanishi mumkin
    return hajm, chegara


async def kesh_aylanma(app):
    """Hech qanday montaj bo'lmayotganda musiqalarni bittalab tayyorlaydi (eng past ustuvorlikda)."""
    M.USTUVOR.set(19)
    await asyncio.sleep(60)
    keyingi = 0
    while True:
        await asyncio.sleep(3)
        try:
            if any(n.band() for n in NAVBAT.values()):
                await asyncio.sleep(10)
                continue
            if time.time() > keyingi:                  # baza ro'yxati vaqti-vaqti bilan yangilanadi (yangi qo'shilganlar uchun)
                keyingi = time.time() + 600
                baza = [(x["f"], "fon", 420) for x in await B.fon_royxat()] + [(x["f"], "qoshiq", 240) for x in await B.qoshiq_royxat(1000)]
                KESH_ISH["jami"] = len(baza)
                KESH_ISH["baza"] = set(baza)
            yangi = next((x for x in KESH_ISH["kutmoqda"] if x not in KESH_ISH["tayyor"]), None)
            hajm, chegara = kesh_hajm()
            if not yangi and hajm < chegara * 0.9:     # joy to'lsa, bazaning qolgani faqat ishlatilganda tayyorlanadi
                yangi = next((x for x in KESH_ISH.get("baza", ()) if x not in KESH_ISH["tayyor"]), None)
            if not yangi:
                await asyncio.sleep(30)
                continue
            KESH_ISH["kutmoqda"].pop(yangi, None)
            KESH_ISH["tayyor"].add(yangi)              # ochilmaydigan fayl ustida aylanib qolmaslik uchun oldindan belgilanadi
            papka = tempfile.mkdtemp(prefix="kesh_")
            try:
                y = await musiqa_yukla(app["s"], yangi[0], papka, "m")
                await M.kesh_tayyorla(y, yangi[1], papka, yangi[2])
            finally:
                shutil.rmtree(papka, ignore_errors=True)
        except asyncio.CancelledError:
            raise
        except M.MontajXato:
            pass
        except Exception:
            log.exception("Musiqalarni tayyorlash")
            await asyncio.sleep(60)


# ---------------- AI: nutqni tushunib 3 qismga ajratish ----------------
# 1) ovoz -> matn: har bir so'z o'z vaqti bilan;  2) eng kuchli model matnni o'qib, ovozni tinglab qismlarni topadi;
# 3) vaqt AI'ning taxminidan emas, topilgan SO'Zning o'zidan olinadi — musiqa gap o'rtasida almashmaydi.
PROMPT = """You are an expert editor of recorded Uzbek greetings (tabriknoma). You get the recording and its transcript.
Transcript lines are numbered: [line number] (start time) text. A new line usually means a pause in speech.
The transcript is automatic and may contain mistakes: listen to the audio and trust what you HEAR (words, intonation, rhythm).

The recording has up to three parts, normally in this order (some presenters recite the POEM right after the introduction and say the prose
greeting after it: then part 2 starts at the first word of that poem, and the poem is still listed in "sherlar"):
1) TANISHUV (introduction): the presenter greets, says who he is, for whom / from whom / on what occasion the greeting is.
   It may itself contain "Assalomu alaykum" and may be long. It lasts until the presenter has completely finished it, including
   the handover sentence, for example: "boshladim", "boshladik", "maylimi?", "eshittirsam bo'ladimi?", "eshittirsam maylimi?", "diqqat bilan tinglang", "tinglang", "eshiting", "quloq soling",
   "tabrikni o'qib eshittiraman", "tabrikni o'qib beraman", "tabrikni eshitamiz", "marhamat, tinglang", "tabrik sizga".
2) TABRIK (the greeting itself): starts right AFTER the handover sentence, normally with a new "Assalomu alaykum ..." spoken
   to the person being congratulated. The handover sentence still belongs to part 1.
   Do not mistake the presenter's own first "Assalomu alaykum" for the beginning of part 2.
   Decide in this order: (a) a handover phrase such as "boshladim / maylimi / eshittirsam bo'ladimi / diqqat bilan tinglang / quloq soling / eshiting"
   -> part 2 is the first word of the new sentence after it (skip a short "ha, mayli" reply); if several such phrases occur, take the
   FIRST one after which the presenter no longer introduces (no more "kim nomidan", names of sender and receiver). Everything after it - a name, an
   "Assalomu alaykum", praise, memories, an epigraph - already belongs to part 2; do NOT wait for a later salom or for the word "tabriklayman"; (b) a second "Assalomu alaykum", "Salom" or similar opening word addressed to the congratulated person -> part 2 is that word; (c) if neither exists,
   use the MEANING of the text: part 2 starts at the first sentence spoken directly to the congratulated person (his or her name or
   "onajonim, opajonim, do'stim...", "sizni ... bilan tabriklayman", wishes), after the presenter's greetings, names and "kim nomidan" are over.
   Lines that contain such phrases, found by a word search (may be wrong or empty): {belgi}
   If the recording has no introduction at all (it begins directly with the greeting to the person), part 2 starts at line 1.
3) SHER (poem): where the speaker starts RECITING VERSE. How to recognise it:
   - short lines of similar length (usually 7-11 syllables) in quatrains, spoken with a steady rhythm;
   - line endings rhyme: 2-4, or 1-2-4, or 1-4, or 1-2 and 3-4, or 1-3 and 2-4 (sounds before a repeated word count too);
   - at least 4 such lines in a row.
   Ordinary prose wishes ("sog'-salomat bo'ling, baxtli bo'ling, omon bo'ling") share endings but are NOT a poem.
   Check the endings of the lines one by one before deciding. The start is the FIRST line of the first quatrain, not a later one.
   One transcript line may hold two verse lines, or one verse line may be split in two.
   A sentence announcing the poem ("ushbu she'rni sizga bag'ishlayman", "she'rimni qabul qiling") is still prose: the poem starts after it.

Transcript (recording length {dur:.0f} s):
{matn}

Answer JSON only:
{{"topshirish": "<the handover sentence as spoken, or empty>",
  "tabrik": {{"satr": <line number where part 2 starts>, "boshi": "<first 3-5 words of part 2, copied from the transcript>"}} or null,
  "sherlar": [{{"satr": <line number where the poem starts>, "boshi": "<first 3-5 words, copied from the transcript>",
              "oxirgi_satr": <last line number>, "qofiya": ["<rhyming words>"]}}],
  "kimdan": "<id>", "kimga": "<id>", "ishonch": "yuqori" | "past", "dalil": "<short: the words that prove it>",
  "izoh": "<very short Uzbek description of the whole greeting>"}}
"sherlar" lists every poem in order, also one that stands right at the start of part 2, or [] if there is none. "oxirgi_satr" must be exact: the last verse line before prose returns.
""" + "@KIM@"

KIM_QOIDA = """"kimdan" = who SENDS the greeting, "kimga" = who IS CONGRATULATED (never the presenter). "ishonch" is "past" if you had to guess.
How to decide:
 - A sender named with -si/-i is the relative OF THE CONGRATULATED PERSON: "onasi tomonidan", "oyisi nomidan", "dadasidan",
   "ota-onasi nomidan" -> the parent congratulates their CHILD: kimga is ogil or qiz, NOT ona or dada.
   "o'g'li / qizi / farzandlari nomidan" -> a parent is congratulated: ona or dada; kimdan is ogil or qiz. "rafiqasi / ayoli nomidan" -> erkak.
   "eri / turmush o'rtog'i nomidan" to a woman -> ayol. "singlisi / ukasi nomidan" -> opa or aka. "opasi / akasi nomidan" -> singil or uka.
   "jiyani nomidan" -> amma, xola or amaki.
   Several senders ("farzandlari", "ukasi va singlisi"): choose the one in whose voice the greeting and the poem speak
   ("o'g'lingizman", "qizingiz", "men singlingiz"), otherwise the one named first.
 - For kimga = ona, dada, aka, opa, uka, singil the SENDER'S SEX matters as much as the receiver: decide it from the relation word
   (o'g'li/ukasi/akasi = male, qizi/singlisi/opasi = female), else from the sender's name, else from how the sender calls himself or
   herself in the greeting and poem ("o'g'lingiz", "qizingiz", "ukang", "singling", "akang", "opang"), else from the speaker's voice
   when the sender reads the greeting personally (a presenter's voice proves nothing).
 - Direct address in the greeting and in the poem is the strongest evidence: "onajonim" -> ona, "o'g'lim" -> ogil, "qizim" -> qiz,
   "opajon" -> opa. But "onang", "otang", "dadang" in the text are the SENDERS speaking about themselves to their child.
 - Child but the words "o'g'lim" / "qizim" are absent: decide son or daughter from the name (Dilshod, Jasur, Husan are male; Dildora,
   Madina, Yulduz are female; endings -bek, -jon + male name / -xon, -oy, -gul, -niso, -a), from "yigit", "kuyov", "mard", "botir", "polvon"
   (male) or "kelin", "malika", "oppoq qiz", "gulim", "go'zal" (female), and from the poem.
Ids for "kimga": ona (mother), dada (father), ogil (son), qiz (daughter), farzand (child, only when son/daughter truly cannot be determined),
 aka (elder brother), uka (younger brother), opa (elder sister), singil (younger sister), ayol (wife, said by husband), erkak (husband, said by wife),
 amma (father's sister), xola (mother's sister), amaki (paternal or maternal uncle), dost (friend), dugona (a woman's female friend: both sides are women, "dugonam", "dugonasi nomidan"),
 tugilgan (anyone else: grandparent, colleague, teacher, in-law, niece, several different people, or unknown).
Ids for "kimdan": ona, dada, ota_ona, ogil (son), qiz (daughter), farzand (child, only when the sex truly cannot be determined), er, xotin, aka, opa, uka, singil, jiyan, dost, dugona, boshqa."""
PROMPT = PROMPT.replace("@KIM@", KIM_QOIDA)

KIM_PROMPT = """Listen to this Uzbek greeting and read its transcript (automatic, may contain mistakes; trust what you hear).
Your only task: determine precisely WHO congratulates WHOM. A song for the right person will be chosen from your answer.
Think step by step: (1) what the presenter says in the introduction about sender and receiver; (2) names and their gender;
(3) every form of address in the greeting; (4) the poem, line by line: whose voice it is and to whom it speaks.
Then combine all four; if they disagree, prefer the direct forms of address and the poem over a single unclear word.

Transcript:
{matn}

""" + KIM_QOIDA + """
{oldingi}
Answer JSON only:
{{"boshlovchi": "<what the introduction shows>", "murojaat": ["<forms of address found>"], "sher": "<what the poem shows>",
  "kimdan": "<id>", "kimga": "<id>", "ishonch": "yuqori" | "past", "dalil": "<short: the decisive words>"}}"""

TABRIK_PROMPT = """You get the first {o:.0f} seconds of a recorded Uzbek greeting (tabriknoma) and its automatic transcript:
[line number] (start time) text
{matn}

First comes the INTRODUCTION: the presenter greets the listeners, asks how they are, says who he is, for whom, from whom ("... nomidan") and on what
occasion the greeting is. Then the GREETING ITSELF begins and background music must change exactly on its first word. Find that word.
Go through the lines one by one and mark each as K (introduction) or T (the greeting itself). Judge by meaning and by what you hear
(a pause, a new tone, as if reading aloud or speaking to the person):
 - K: hello to listeners, small talk, the presenter's name, names of sender and receiver in the third person, the occasion, and handover phrases
   ("boshladim", "maylimi", "eshittirsam bo'ladimi", "diqqat bilan tinglang", "quloq soling", "tinglang", "eshiting", "o'qib eshittiraman") and replies to them;
 - T: speech addressed to the congratulated person ("aziz onajonim", "sizni ... tabriklayman"), praise, wishes, memories, a poem recited to the person, or a new "Assalomu alaykum" to him or her.
The answer is the first T line after which the introduction does not return. Being late is as bad as being early: do not skip an address by name, a salom to
the person or praise that comes before the sentence with "tabriklayman" - all of that is T. After a handover phrase the very next sentence is already T. Most recordings have NO special starting phrase: then decide only by meaning.
If the recording opens straight with a hello to the congratulated person, that hello and "how are you" part is K as well, and the answer is the first
sentence of congratulation, praise or wishes after it. Answer line 1 only if the very first words already are the congratulation itself.
A first estimate was line {taxmin}; it may be wrong. Lines with typical starting phrases: {belgi}
Answer JSON only: {{"belgilar": "<K/T for each line>", "satr": <line number>, "boshi": "<first 3-5 words of the greeting itself, copied from the transcript>",
  "sabab": "<short, in Uzbek>"}}"""

SHER_PROMPT = """This is a fragment ({a:.0f}-{o:.0f} s) of a recorded Uzbek greeting. Somewhere in it the speaker passes from ordinary speech to
RECITING A POEM, and background music must change exactly on the first word of the poem. Find that word.
Transcript lines of this fragment (automatic, may contain mistakes; trust what you hear): [line number] (time in the whole recording) text
{matn}

Work through the transcript line by line, in order:
1. For every line decide by its TEXT whether it is prose (N) or verse (S). Verse: measured lines of close length (usually 7-11 syllables,
   sometimes 14-16) whose endings rhyme inside a group of four (2-4, 1-4, 1-2-4, 1-2/3-4, 1-3/2-4). Transcript lines are pauses, not verse lines:
   re-split the words into equal verse lines before judging. Confirm with the audio (even rhythm, recitation tone).
2. Take the block of S lines and check its first quatrain: four lines of equal length AND rhyme. A line before the block is S only if it has the same number
   of syllables AND completes a rhymed group of four together with its neighbours. A warm or rhythmic wish or an address in ordinary speech is N.
   The first quatrain may open with an address ("Onajonim, mehribonim...") only if that line itself fits the measure and the rhyme group.
3. The answer is the first word of the first S line: not the second quatrain, and not the prose sentence before the poem. Too early and too late are equally bad.
Prose wishes with similar endings are not a poem. A sentence announcing the poem ("ushbu she'rni sizga bag'ishlayman") is prose; the poem starts right after it.
A first estimate was line {taxmin}; it may be too early or too late.
Answer JSON only: {{"belgilar": [{{"satr": <line number>, "tur": "N" | "S"}}], "tortlik": ["<4 lines of the first quatrain>"], "qofiya": "<scheme, e.g. 2-4>",
  "satr": <line number where the poem's first word is, or null if there is no poem here>, "boshi": "<first 3-5 words of the poem, copied from the transcript>"}}"""

SHER_IZLA_PROMPT = """You are an expert in Uzbek folk and written verse. In this recording a presenter reads a greeting; usually its LAST part (sometimes the part
right after the introduction) is a POEM (she'r) recited to the congratulated person. A previous quick analysis failed to locate it. Your ONLY task: find its first word.

Automatic transcript: [line number] (start time in seconds) text. A line break is only a pause in speech, NOT a verse line; spelling may be wrong.
{matn}

Work like this:
1. Listen to the whole recording. Mark where intonation changes from free speech to measured, rhythmic recitation with even pauses.
2. For every such place write the words out again as verse lines of equal length (7-8, 9-10, 11, sometimes 14-16 syllables), ignoring transcript line breaks.
3. For each group of four lines compare the endings: 2-4, 1-4, 1-2-4, 1-3 with 2-4, 1-2 with 3-4. A repeated last word (radif) counts when the word before it rhymes.
   Near rhymes and mis-spelled words count: judge by sound.
4. Among all places choose the one where length and rhyme fit best over at least one full quatrain, then go BACK line by line while the lines still
   belong to the poem, to reach its very first line. A sentence announcing the poem is not part of it.
Rhythm-and-rhyme arithmetic on the transcript suggested these possible lines (may be wrong or empty): {nomzod}
Only lines from {boshi} on can contain the poem.
Answer JSON only: {{"nomzodlar": [{{"satr": <line>, "tortlik": ["<4 verse lines>"], "qofiya": "<scheme>", "ball": <0-100>}}],
  "satr": <line number of the poem's first word in the best candidate, or null if nobody recites verse anywhere>,
  "boshi": "<first 3-5 words of the poem, copied from the transcript>", "ehtimol": <0-100>}}"""

QAYSI_PROMPT = """Fragment ({a:.0f}-{o:.0f} s) of a recorded Uzbek greeting. First the presenter INTRODUCES (hello to listeners, for whom, from whom, occasion, "boshladim",
"tinglang"...), then the GREETING ITSELF to the congratulated person begins; background music must change exactly on the first word of the greeting itself.
Transcript: [line number] (time) text
{matn}
Two places are suspected: line {x} and line {y}. Listen to the fragment, read the lines before, between and after them, and decide where the greeting itself really begins.
- If between the two places the presenter still introduces (names of sender/receiver in the third person, "... nomidan", talking to listeners, asking permission): the LATER one.
- If between them the speaker already addresses the person or already reads the greeting text (salom to the person, name, praise, memories, epigraph): the EARLIER one.
- If both are wrong, give the right line. Too early and too late are equally bad.
Answer JSON only: {{"satr": <line number>, "boshi": "<first 3-5 words of the greeting itself, copied from the transcript>", "sabab": "<short, in Uzbek>"}}"""

TASDIQ_PROMPT = """Fragment ({a:.0f}-{o:.0f} s) of a recorded Uzbek greeting. A POEM certainly is being recited from line {b}. Question: do the lines from {x} up to the
one before {b} already belong to the poem, or are they still ordinary prose (address, wishes, an announcement)?
Transcript: [line number] (time) text
{matn}
Split the words of lines {x}..{b} into verse lines: they are verse only if they have the same number of syllables as the poem after them AND rhyme in groups of
four, and are recited with the same rhythm. If in doubt, answer "N".
Answer JSON only: {{"tur": "S" | "N", "sabab": "<short>"}}"""

SHER_OXIRI_PROMPT = """Fragment ({a:.0f}-{o:.0f} s) of a recorded Uzbek greeting. A POEM is being recited from line {b}. After it the speaker may return to ordinary prose
(wishes, congratulation, thanks); then the background music must change exactly on the first word of that prose. Find it.
Transcript: [line number] (time) text
{matn}
Mark every line S (verse: equal syllable count, rhymed groups of four, recitation rhythm) or N (prose). Prose wishes with similar endings are N.
A single prose line between two quatrains does not end the poem. A first estimate of the first prose line was {taxmin}; it may be wrong.
Answer JSON only: {{"belgilar": "<S/N for each line>", "satr": <line number where prose starts for good, or null if the poem goes on to the end of the fragment>,
  "boshi": "<first 3-5 words of that prose, copied from the transcript>"}}"""

BOLAK_PROMPT = """These are {n} consecutive fragments of ONE recorded Uzbek greeting, each preceded by its number.
Write down exactly what is said in each fragment in Uzbek Latin script. Do not translate, summarise or move words between fragments.
If a fragment has no speech, give an empty string.
Answer JSON only: {{"bolaklar": [{{"n": <number>, "matn": "<text>"}}, ...]}}"""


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
    "dost": ["do stim", "dostim", "do'stim", "jo ram", "joram", "o rtog im", "ortogim"],
    "dugona": ["dugonam", "dugonamga", "dugonajon", "dugonajonim", "dugonaginam"],
    "amma": ["ammajon", "ammam", "ammajonim"],
    "xola": ["xolajon", "xolam", "xolaginam", "xolajonim"],
    "amaki": ["amakijon", "amakim", "tog ajon", "togajon", "tog am", "togam"],
    "ayol": ["xotinim", "rafiqam", "umr yo ldoshim", "umr yoldoshim", "jonim xotin", "malikam", "sevgilim"],
    "erkak": ["turmush o rtog im", "eri m", "erim", "erimga", "umr yo ldoshim erim", "kuyovim"],
    "tugilgan": ["tug ilgan kun", "tugilgan kun", "tavallud"],
}


# kim tabriklayotgani -> kim tabriklanayotgani bo'lishi mumkin
KIMDAN_KIMGA = {"ona": ("ogil", "qiz", "farzand"), "dada": ("ogil", "qiz", "farzand"), "ota_ona": ("ogil", "qiz", "farzand"),
                "farzand": ("ona", "dada"), "ogil": ("ona", "dada"), "qiz": ("ona", "dada"), "er": ("ayol",), "xotin": ("erkak",), "aka": ("uka", "singil"), "opa": ("uka", "singil"),
                "uka": ("aka", "opa"), "singil": ("aka", "opa"), "jiyan": ("amma", "xola", "amaki"), "dost": ("dost", "dugona"), "dugona": ("dugona",)}
# bu toifalar tabriklovchiga qarab ikkiga bo'lingan: "ona" + "ogil" -> "ona_ogil"
IKKILIK = {"ona": ("ogil", "qiz"), "dada": ("ogil", "qiz"), "aka": ("uka", "singil"), "opa": ("uka", "singil"),
           "uka": ("aka", "opa"), "singil": ("aka", "opa")}
KIMGA_NOMI = {"tugilgan": "Tug'ilgan kun", "ona": "Onaga", "dada": "Dadaga", "ogil": "O'g'ilga", "qiz": "Qizga", "farzand": "Farzandga",
              "aka": "Akaga", "uka": "Ukaga", "opa": "Opaga", "singil": "Singilga", "amma": "Ammaga", "xola": "Xolaga", "amaki": "Amaki/tog'aga",
              "ayol": "Turmush o'rtog'iga", "erkak": "Turmush o'rtog'iga", "dost": "Do'stga", "dugona": "Dugonaga"}
KIMDAN_NOMI = {"ogil": "o'g'li", "qiz": "qizi", "ona": "onasi", "dada": "dadasi", "ota_ona": "ota-onasi", "farzand": "farzandi", "er": "eri", "xotin": "rafiqasi", "aka": "akasi",
               "opa": "opasi", "uka": "ukasi", "singil": "singlisi", "jiyan": "jiyani", "dost": "do'sti", "dugona": "dugonasi"}
KIMDAN_SOZ = {"ota_ona": "ota onasi|onasi va (da|o)|otasi va on|dadasi va on", "ona": "onasi|onajonisi|oyisi|ayasi|mamasi|volidasi",
              "dada": "dadasi|otasi|adasi|padari|papasi", "farzand": "farzandlari|farzandi|bolalari", "ogil": "ogli|ogillari", "qiz": "qizi|qizlari",
              "xotin": "rafiqasi|ayoli|xotini", "er": "eri|turmush ortogi", "aka": "akasi|akalari", "opa": "opasi|opalari",
              "uka": "ukasi|ukalari", "singil": "singlisi|singillari", "jiyan": "jiyani|jiyanlari", "dost": "dosti|dostlari", "dugona": "dugonasi|dugonalari"}


def kimdan_sozdan(matn):
    """«onasi tomonidan», «farzandlari nomidan» kabi gaplardan tabriklovchini topadi."""
    m = " " + B.normal(matn) + " "
    # «nomidan»ga eng yaqin turgan qarindosh: «onasiga o'g'li nomidan» -> o'g'li
    eng = max(((x.start(), x.end(), kim) for kim, q in KIMDAN_SOZ.items()
               for x in re.finditer(rf" ({q})(?=( [a-z]+){{0,3}} (nomidan|tomonidan))", m)), default=None, key=lambda x: (x[1], -x[0]))
    return eng[2] if eng else ""


def yaqin_kim(a, b):
    """Ikki manba bir-biriga zid emasmi: ona / ota-onasi, farzandi / o'g'li."""
    return a == b or any(a in g and b in g for g in ({"ona", "dada", "ota_ona"}, {"farzand", "ogil", "qiz"}, {"dost", "dugona"})) and not {a, b} == {"ogil", "qiz"}


def qoshiq_toifasi(kimga, kimdan):
    """Kimga + kimdan -> qo'shiqlar bo'limi: ona + ogil -> ona_ogil."""
    return f"{kimga}_{kimdan}" if kimdan in IKKILIK.get(kimga, ()) else kimga


def kim_ziddiyat(j, aytilgan=""):
    """AI javobi shubhalimi: noaniq, ishonchi past yoki «onasidan -> onaga» kabi mantiqsiz."""
    kimga, kimdan = (str(j.get(x, "")).strip().lower() for x in ("kimga", "kimdan"))
    if aytilgan and not yaqin_kim(aytilgan, kimdan):      # boshlovchi «singlisi nomidan» degan, AI esa boshqacha tushungan
        return True
    if kimga in IKKILIK and kimdan not in IKKILIK[kimga]:
        return True
    return (kimga not in KIMGA_NOMI or kimga == "farzand" or str(j.get("ishonch", "")).lower() != "yuqori"
            or (kimdan in KIMDAN_KIMGA and kimga not in KIMDAN_KIMGA[kimdan] and kimga != "tugilgan"))


def kimga_sozdan(matn):
    """AI bo'lmaganda: murojaat so'zlari va tabriklovchiga qarab toifa (bo'lmasa '')."""
    mumkin = KIMDAN_KIMGA.get(kimdan_sozdan(matn))
    m = " " + B.normal(matn) + " "
    hisob = {}
    for toifa, sozlar in KIMGA_SOZLAR.items():
        if mumkin and toifa not in mumkin:
            continue
        for sz in sozlar:
            n = m.count(" " + B.normal(sz) + " ")
            if n:
                hisob[toifa] = hisob.get(toifa, 0) + n * (1 if toifa == "tugilgan" else 2)
    if mumkin and not hisob:
        return "farzand" if "farzand" in mumkin else mumkin[0] if len(mumkin) == 1 or mumkin[0] == "dost" else ""
    return max(hisob, key=hisob.get) if hisob else ""


QISM_NOMI = {"tanishuv": "👋 Tanishuv", "tabrik": "💐 Tabrik", "sher": "📜 She'r", "tilak": "🤲 Tilaklar", "xulosa": "🎀 Yakun"}


def gemini_matn(d):
    """Javobdagi matn (modelning ichki mulohazalarisiz)."""
    c = (d.get("candidates") or [{}])[0]
    return "".join(p.get("text", "") for p in (c.get("content") or {}).get("parts") or [] if not p.get("thought"))


AI_XATO = contextvars.ContextVar("ai_xato", default=None)     # shu montajdagi AI xatolari (bot egasiga sababini aytish uchun)
DAM = {}                # model -> qachongacha so'ralmaydi (kunlik limiti tugagan)
ZAXIRA_MODEL = {"vaqt": 0.0, "l": []}


SARF = {"kun": "", "s": {}, "n": 0}      # bugun (Tinch okeani vaqti — limit shu bo'yicha yangilanadi) har bir modelga nechta so'rov ketdi


def ai_sarf():
    kun = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 8 * 3600))
    if SARF["kun"] != kun:
        SARF.update(kun=kun, s={}, n=0)
        DAM.clear()
    return SARF["s"]


LIMIT = {}              # model -> kunlik limit: Google rad javobida aytgan aniq son (bo'lmasa — taxminiy)


def limit_organ(model, d):
    """Kunlik limit tugaganda Google limitning aniq sonini ham aytadi — eslab qolamiz."""
    for x in ((d or {}).get("error") or {}).get("details") or []:
        for v in (x.get("violations") or []) if isinstance(x, dict) else []:
            if "perday" in str(v.get("quotaId", "")).lower() and str(v.get("quotaValue", "")).isdigit():
                LIMIT[model] = int(v["quotaValue"])


def qoldiq(m, asl):
    """Modelda bugun qolgan so'rovlar (taxminan)."""
    return 0 if DAM.get(m, 0) > time.time() else max(0, LIMIT.get(m, asl) - ai_sarf().get(m, 0))


def limit_hisob():
    """-> (kuchli model bilan yana nechta tabrik, undan keyin yengil model bilan yana nechta)."""
    ai_sarf()
    kuchli, yengil = sum(qoldiq(m, 20) for m in KUCHLI), qoldiq(YENGIL[0], 500)
    nutq = qoldiq(NUTQ_MODEL, 10 ** 6) if NUTQ_MODEL in LIMIT or DAM.get(NUTQ_MODEL, 0) > time.time() else 10 ** 6
    n = m = 0
    while kuchli >= 1 and n < 1000:                        # bitta tabrikka 1 ta asosiy so'rov, noaniq joyi bo'lsa yana 1-2 ta
        kuchli -= 1.5; yengil -= 1 + (0 if nutq >= 2 else 3); nutq -= 2
        n += 1
    while yengil >= 6 and m < 1000:
        yengil -= 4 + (0 if nutq >= 2 else 3); nutq -= 2; m += 1
    return n, m


def limit_matn():
    if not GEMINI_KEY:
        return "🤖 GEMINI_API_KEY qo'yilmagan — AI ishlamayapti."
    s, (n, m) = ai_sarf(), limit_hisob()
    t = time.time() - 8 * 3600
    qoldi = int(86400 - t % 86400)
    q = []
    for x in KUCHLI + YENGIL[:1] + [NUTQ_MODEL]:
        asl = 20 if x in KUCHLI else 500 if x in YENGIL else None
        nomi = x.replace("gemini-", "")
        if x in LIMIT or asl:
            holat = "ishlamayapti yoki limiti tugagan" if DAM.get(x, 0) > time.time() else f"yana {qoldiq(x, asl or 0)} ta"
            q.append(f"• {nomi}: {s.get(x, 0)} / {'' if x in LIMIT else '~'}{LIMIT.get(x, asl)} — {holat}")
        else:
            q.append(f"• {nomi}: {s.get(x, 0)} ta" + (" — limiti tugagan" if DAM.get(x, 0) > time.time() else " (limiti hali noma'lum)"))
    if PULLIK:
        bosh = "💳 Pullik reja: qolgan pulni aistudio.google.com → Spend sahifasida ko'rasiz."
    else:
        bosh = f"🤖 Bugun yana taxminan {n + m} ta tabrikka yetadi" + (f"\n({n} tasi kuchli AI bilan, {m} tasi yengil AI bilan)" if m else "")
        if n + m == 0:
            bosh = "🤖 Bugungi AI limiti tugagan. Montajlar ishlaydi, lekin musiqalar pauzalar bo'yicha qo'yiladi."
    return (f"{bosh}\n\n✅ Shu limitdan foydalangan tabriklar: {SARF['n']} ta (/statistika — kunlik hisob)\n⏰ Limit {qoldi // 3600} soat {qoldi % 3600 // 60} daqiqadan keyin yangilanadi (13:00)"
            f"\n\nAI so'rovlari (ishlatildi / kunlik limit):\n" + "\n".join(q) + "\n\n«~» — taxminiy limit. Aniq son: aistudio.google.com/rate-limit")


STAT = {}               # "2026-12-25" (Toshkent kuni) -> {"a": audio, "v": video, "av": audio+video, "u": {uid: nechta}}


def stat_kun(orqaga=0):
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 5 * 3600 - orqaga * 86400))


JAMI = {}               # uid -> {"a": audio, "v": video, "av": audio+video}: har bir odamning butun davrdagi montajlari (profilida ko'rinadi)


def shaxsiy_stat(uid, eski=None):
    """Foydalanuvchining o'z hisobi. eski — ilovada saqlangan oldingi tarix: birinchi marta shundan boshlab sanaymiz."""
    j = JAMI.setdefault(str(uid), {"a": 0, "v": 0, "av": 0})
    yangi = False
    if isinstance(eski, dict) and not j.get("s"):
        for t in ("a", "v"):
            try:
                j[t] = max(j[t], min(15, max(0, int(eski.get(t) or 0))))
            except (TypeError, ValueError):
                pass
        j["s"] = yangi = True
    bor, hisobda = j["a"] + j["v"] + j["av"], sum(k["u"].get(str(uid), 0) for k in STAT.values())
    if yangi:                                          # turi yozilmagan eski montajlar ham jamiga kirsin
        j["x"] = max(0, hisobda - bor)
    oy = stat_kun()[:7]
    return {"a": j["a"], "v": j["v"], "av": j["av"], "jami": max(bor + j.get("x", 0), hisobda),
            "bugun": (STAT.get(stat_kun()) or {}).get("u", {}).get(str(uid), 0),
            "oy": sum(k["u"].get(str(uid), 0) for d, k in STAT.items() if d[:7] == oy)}, yangi


def stat_qosh(uid, tur):
    """Tayyor bo'lgan har bir montaj hisobga olinadi (bot egasiniki ham)."""
    j = JAMI.setdefault(str(uid), {"a": 0, "v": 0, "av": 0})
    j[tur] += 1
    k = STAT.setdefault(stat_kun(), {"a": 0, "v": 0, "av": 0, "u": {}})
    k[tur] += 1
    k["u"][str(uid)] = k["u"].get(str(uid), 0) + 1
    for x in sorted(STAT)[:-31]:                       # oxirgi 31 kun
        del STAT[x]


def stat_matn():
    def jami(k):
        return k["a"] + k["v"] + k["av"]
    b = STAT.get(stat_kun()) or {"a": 0, "v": 0, "av": 0, "u": {}}
    t = (f"📊 Bugun botda jami {jami(b)} ta montaj qilindi\n🎙 Audio: {b['a']} · 🎬 Video: {b['v']} · 🎬 Audio + video: {b['av']}\n"
         f"🤖 AI limitidan foydalangani (audio va audio + video): {b['a'] + b['av']} ta\n👥 Foydalanuvchilar: {len(b['u'])} kishi")
    kop = sorted(b["u"].items(), key=lambda x: -x[1])[:3]
    if kop:
        t += "\nEng ko'p: " + ", ".join(("siz" if admin(int(u)) else f"ID {u}") + f" — {n} ta" for u, n in kop)
    kunlar = [(stat_kun(i), STAT.get(stat_kun(i))) for i in range(1, 7)]
    if any(k for _, k in kunlar):
        t += "\n\n📅 Oldingi kunlar:\n" + "\n".join(f"{d[8:]}.{d[5:7]} — {jami(k)} ta, shundan AI bilan {k['a'] + k['av']} ta ({len(k['u'])} kishi)" for d, k in kunlar if k)
    oy = [k for d, k in STAT.items() if d[:7] == stat_kun()[:7]]
    return t + f"\n\n🗓 Shu oyda jami: {sum(map(jami, oy))} ta, shundan AI bilan {sum(k['a'] + k['av'] for k in oy)} ta"


async def sarf_saqla():
    """Bugungi sarf yangilanishdan keyin ham esda qolsin."""
    try:
        await B.profil_qoy(0, {"sarf": {"kun": SARF["kun"], "s": dict(SARF["s"]), "n": SARF["n"], "limit": dict(LIMIT)}, "stat": json.loads(json.dumps(STAT)), "jami": json.loads(json.dumps(JAMI)),
                              "reja": json.loads(json.dumps(VIDEO_TARIX))})
    except Exception:
        log.exception("AI sarfi")


async def sarf_tikla():
    p = await B.profil_ol(0)
    x = p.get("sarf") or {}
    for u, k in (p.get("reja") or {}).items():
        VIDEO_TARIX.setdefault(u, k)
    for u, k in (p.get("jami") or {}).items():
        y = JAMI.setdefault(u, {"a": 0, "v": 0, "av": 0})
        for t in ("a", "v", "av"):
            y[t] += int(k.get(t) or 0)
        if k.get("s"):
            y["s"], y["x"] = True, int(k.get("x") or 0)
    for d, k in (p.get("stat") or {}).items():
        y = STAT.setdefault(d, {"a": 0, "v": 0, "av": 0, "u": {}})
        for t in ("a", "v", "av"):
            y[t] += int(k.get(t) or 0)
        for u, n in (k.get("u") or {}).items():
            y["u"][u] = y["u"].get(u, 0) + int(n)
    LIMIT.update({k: int(v) for k, v in (x.get("limit") or {}).items()})
    s = ai_sarf()
    if x.get("kun") == SARF["kun"]:
        for k, v in (x.get("s") or {}).items():
            s[k] = s.get(k, 0) + int(v)
        SARF["n"] += int(x.get("n") or 0)


def kuchli_bor():
    """Kuchli AI limiti hali tugamaganmi (birorta modelda joy bormi)."""
    return any(DAM.get(m, 0) <= time.time() for m in KUCHLI)


def ai_xato(model, matn):
    l = AI_XATO.get()
    if l is not None and len(l) < 40:
        l.append((model, str(matn)[:160]))


def ai_xato_izoh():
    """Xatolarning qisqa sababi (o'zbekcha)."""
    l = AI_XATO.get() or []
    m = " ".join(x[1] for x in l).lower()
    if not GEMINI_KEY:
        return "GEMINI_API_KEY qo'yilmagan"
    if "429" in m or "quota" in m or "exhausted" in m:
        return "Gemini AI limiti tugagan (429)"
    if "api key" in m or "api_key" in m or "403" in m or "401" in m:
        return "Gemini kaliti ishlamayapti"
    if "404" in m:
        return "Gemini modeli topilmadi (404)"
    if any(x in m for x in ("500", "502", "503", "overloaded", "timeout")):
        return "Gemini serveri band"
    return l[-1][1] if l else ""


async def zaxira_modellar(s):
    """Asosiy modellarning hammasi band/limitda bo'lsa: shu kalit bilan ochiq boshqa flash modellar (har birining limiti alohida)."""
    if time.time() - ZAXIRA_MODEL["vaqt"] > 6 * 3600:
        ZAXIRA_MODEL["vaqt"] = time.time()
        try:
            async with s.get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200", headers={"x-goog-api-key": GEMINI_KEY},
                             timeout=ClientTimeout(total=20)) as r:
                d = await r.json(content_type=None)
            yoq = ("image", "tts", "live", "audio", "embed", "transcribe", "robot", "computer", "video", "exp")
            ZAXIRA_MODEL["l"] = [n for n in (str(x.get("name", "")).split("/")[-1] for x in reversed(d.get("models") or [])
                                             if "generateContent" in (x.get("supportedGenerationMethods") or []))
                                 if "flash" in n and not any(y in n for y in yoq)][:12]
            log.info("Zaxira AI modellar: %s", ZAXIRA_MODEL["l"])
        except Exception as e:
            log.warning("Modellar ro'yxati: %s", type(e).__name__)
    return ZAXIRA_MODEL["l"]


async def gemini_post(s, model, body, timeout, qayta=True):
    """Bitta so'rov. Band/limit bo'lsa (429, 5xx) bir marta kutib qayta uriniladi. Xato bo'lsa — None."""
    sarf = ai_sarf()
    if DAM.get(model, 0) > time.time():
        ai_xato(model, "429 limit")
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    for urinish in range(2):
        sarf[model] = sarf.get(model, 0) + 1
        try:
            async with s.post(url, json=body, headers={"x-goog-api-key": GEMINI_KEY}, timeout=ClientTimeout(total=timeout)) as r:
                d = await r.json(content_type=None)
            if isinstance(d, dict) and d.get("candidates"):
                return d
            kod = ((d or {}).get("error") or {}).get("code") if isinstance(d, dict) else None
            log.warning("Gemini %s javob bermadi: %s", model, str(d)[:300])
            xm = str(((d or {}).get("error") or {}).get("message") or d)[:200] if isinstance(d, dict) else str(d)[:200]
            ai_xato(model, f"{kod}: {xm}")
            if kod == 429:
                limit_organ(model, d)
            if kod == 429 and re.search(r"per ?day|perday|daily|limit: 0", str(d), re.I):
                DAM[model] = time.time() + 1800          # kunlik limit: kutib o'tirmay, darrov boshqa modelga o'tamiz
                return None
            if kod == 404 or (kod in (400, 403) and re.search(r"not (found|supported|available)|unsupported|billing|free tier", str(d), re.I)):
                DAM[model] = time.time() + 6 * 3600      # bu model kalitga ochiq emas — har safar urinib vaqt ketkazmaymiz
            if kod not in (429, 500, 502, 503) or urinish or not qayta:
                return None
            await asyncio.sleep(6)
        except Exception as e:
            log.warning("Gemini %s: %s %s", model, type(e).__name__, e)
            ai_xato(model, "timeout" if isinstance(e, asyncio.TimeoutError) else type(e).__name__)
            return None
    return None


async def gemini_json(s, modellar, parts, timeout=240, chuqur="high", tez=False):
    """Modellarni kuchlisidan boshlab sinaydi -> (json, model) yoki (None, ""). tez — faqat bir aylanish, kutmasdan."""
    asosiy = list(modellar)
    navbat = list(asosiy) if tez else asosiy + ["+"] + asosiy
    while navbat:
        model = navbat.pop(0)
        if model == "+":                           # hammasi band/limitda: avval zaxira modellar, keyin biroz kutib yana bir aylanish
            boshqa = [m for m in await zaxira_modellar(s) if m not in asosiy and DAM.get(m, 0) < time.time()][:4]
            navbat = boshqa + ["kut"] + navbat
            continue
        if model == "kut":
            if all(DAM.get(m, 0) > time.time() for m in asosiy):
                break
            await asyncio.sleep(20)
            continue
        gc = {"responseMimeType": "application/json"}
        if "2.5" not in model:
            gc["thinkingConfig"] = {"thinkingLevel": chuqur}
        d = await gemini_post(s, model, {"contents": [{"parts": parts}], "generationConfig": gc}, timeout, qayta=not tez)
        if not d:
            continue
        m = gemini_matn(d)
        try:
            j = json.loads(m[m.find("{"):m.rfind("}") + 1])
            if isinstance(j, dict):
                return j, model
        except ValueError:
            log.warning("Gemini %s: JSON emas: %s", model, m[:200])
    return None, ""


KECHIKDI = 60          # soniya: kuchli model shuncha vaqtda javob bermasa, yonidan keyingi kuchli model ham ishga tushadi


async def gemini_poyga(s, modellar, parts, timeout=200, chuqur="high"):
    """Birinchi model so'raladi; band bo'lsa — darrov, sekin bo'lsa — KECHIKDI soniyadan keyin keyingisi ham qo'shiladi. Kim birinchi javob bersa, o'shaniki."""
    navbat, ishlar = [m for m in modellar if DAM.get(m, 0) <= time.time()], set()
    try:
        while navbat or ishlar:
            if navbat:
                ishlar.add(asyncio.create_task(gemini_json(s, [navbat.pop(0)], parts, timeout, chuqur, tez=True)))
            tayyor, ishlar = await asyncio.wait(ishlar, timeout=KECHIKDI if navbat else None, return_when=asyncio.FIRST_COMPLETED)
            for t in tayyor:
                if t.exception():
                    log.warning("Gemini: %r", t.exception())
                elif t.result()[0]:
                    return t.result()
        return None, ""
    finally:
        for t in ishlar:
            t.cancel()


def soniya(x, yoq=None):
    try:
        return float(str(x).strip().rstrip("s"))
    except ValueError:
        return yoq


async def nutq_parcha(s, wav, dur):
    """~1.5 daqiqalik parcha -> [(so'z, boshi, oxiri)] (parcha boshidan). Maxsus nutq modeli har bir so'zning vaqtini beradi."""
    for tillar in (["uz-UZ"], []):
        att = {"wordTimestamp": True}
        if tillar:
            att["languageCodes"] = tillar
        d = await gemini_post(s, NUTQ_MODEL, {"contents": [{"parts": [{"inline_data": {"mime_type": "audio/wav", "data": wav}}]}],
                                              "generationConfig": {"audioTranscriptionConfig": att}}, 150)
        if not d:
            continue
        sozlar, oldingi = [], 0.0
        for c in d["candidates"][:1]:
            for p in (c.get("content") or {}).get("parts") or []:
                for w in (p.get("audioTranscription") or {}).get("words") or []:
                    soz = str(w.get("word", "")).strip()
                    a = soniya(w.get("startOffset"), oldingi)
                    o = max(a, soniya(w.get("endOffset"), a))
                    if not soz or a < oldingi - 1.0 or a > dur + 1:
                        continue
                    a = max(a, oldingi); o = max(a, o)
                    sozlar.append((soz, a, o)); oldingi = o
        if sozlar:
            return sozlar
    return []


def eshitilmagan(sozlar, bl):
    """Ovoz bor, lekin matnga tushmagan nutq bo'laklari (har birida kamida 1.2 s)."""
    return [(a, o) for a, o in bl if o - a >= 1.2 and sum(max(0.0, min(o, z) - max(a, x)) for _, x, z in sozlar) < (o - a) * 0.2]


async def sozga_aylantir(s, pcm, holat=lambda f, m: None):
    """Butun yozuv -> so'zlar. Uzun yozuvda oxiri (ko'pincha she'r!) tushib qolmasligi uchun parchalab eshittiriladi,
    matnga tushmagan joylar boshqa usulda qayta tinglatiladi. -> (so'zlar, izoh)"""
    bl = await asyncio.to_thread(M.bolaklar, pcm)
    parchalar = []
    for a, o in bl:
        if parchalar and o - parchalar[-1][0] <= 150:
            parchalar[-1][1] = o
        else:
            parchalar.append([a, o])
    qulf, tayyor = asyncio.Semaphore(3), [0]

    async def bir(a, o):
        a, o = max(0.0, a - 0.2), o + 0.3
        async with qulf:
            w = await nutq_parcha(s, base64.b64encode(M.wav_bolak(pcm, a, o)).decode(), o - a)
        tayyor[0] += 1
        holat(16 + int(8 * tayyor[0] / len(parchalar)), "Sun'iy intellekt tinglab, so'zga aylantirmoqda")
        return [(x, a + b0, a + b1) for x, b0, b1 in w]
    sozlar = [w for l in await asyncio.gather(*(bir(a, o) for a, o in parchalar)) for w in l]
    nutq = sum(o - a for a, o in bl)
    yoq = eshitilmagan(sozlar, bl)
    asl = sum(o - a for a, o in yoq)
    if asl > max(4.0, nutq * 0.03):
        holat(24, "Tushib qolgan so'zlar qayta tinglanmoqda")
        yangi = await bolak_sozlar(s, pcm, yoq)
        sozlar = sorted([w for w in sozlar if not any(a <= (w[1] + w[2]) / 2 <= o for a, o in yoq)] + yangi, key=lambda w: w[1])
        yoq = eshitilmagan(sozlar, bl)
    qoldi = sum(o - a for a, o in yoq)
    izoh = f"matnga aylandi: nutqning {100 - round(100 * qoldi / max(nutq, 1))}% i" + (f" ({asl:.0f} soniyasi qayta tinglandi)" if asl > max(4.0, nutq * 0.03) else "")
    log.info("Ovoz -> matn: %d parcha, %d so'z, %s", len(parchalar), len(sozlar), izoh)
    return (sozlar if len(sozlar) >= 12 else []), izoh


async def bolak_sozlar(s, pcm, bl):
    """Ko'rsatilgan nutq bo'laklari raqami bilan yuboriladi — vaqt bo'lakning o'zidan ma'lum."""
    guruhlar, g, uz = [], [], 0.0
    for i, (a, o) in enumerate(bl):
        if g and uz + o - a > 80:
            guruhlar.append(g); g, uz = [], 0.0
        g.append(i); uz += o - a
    if g:
        guruhlar.append(g)
    modellar = list(dict.fromkeys(YENGIL + TAHLIL_MODELLAR))
    qulf = asyncio.Semaphore(3)

    async def bir(g):
        parts = []
        for i in g:
            parts += [{"text": f"Fragment {i + 1}:"},
                      {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(M.wav_bolak(pcm, *bl[i])).decode()}}]
        parts.append({"text": BOLAK_PROMPT.format(n=len(g))})
        async with qulf:
            return (await gemini_json(s, modellar, parts, 180, "low"))[0]
    matnlar = {}
    for g, j in zip(guruhlar, await asyncio.gather(*(bir(g) for g in guruhlar))):
        for x in (j or {}).get("bolaklar") or []:
            if isinstance(x, dict) and isinstance(x.get("n"), int) and x["n"] - 1 in g:
                matnlar[x["n"] - 1] = str(x.get("matn") or "")
    sozlar = []
    for i, (a, o) in enumerate(bl):
        w = matnlar.get(i, "").split()
        jami, yurgan = sum(len(x) + 1 for x in w), 0
        for x in w:
            b0 = a + (o - a) * yurgan / jami
            yurgan += len(x) + 1
            sozlar.append((x, b0, a + (o - a) * yurgan / jami))
    return sozlar


def satrlarga(sozlar):
    """So'zlarni pauza va gap tugashi bo'yicha satrlarga ajratadi -> [[so'z raqamlari], ...]"""
    satr, r = [], []
    for i, (w, a, o) in enumerate(sozlar):
        if r:
            oraliq = a - sozlar[i - 1][2]
            if oraliq >= 0.3 or len(r) >= 12 or (len(r) >= 3 and sozlar[i - 1][0][-1:] in ".!?;"):
                satr.append(r); r = []
        r.append(i)
    if r:
        satr.append(r)
    return satr


def soz_top(sozlar, satr, n, boshi):
    """AI aytgan satr va birinchi so'zlardan aniq so'z raqamini topadi (AI bir-ikki satr adashsa ham)."""
    import difflib
    try:
        n = int(n) - 1
    except (TypeError, ValueError):
        return None
    if not 0 <= n < len(satr):
        return None
    kerak = B.normal(boshi).split()[:5]
    if not kerak:
        return satr[n][0]
    eng, ball = satr[n][0], 0.0
    for k in range(max(0, n - 2), min(len(satr), n + 3)):
        for i in satr[k]:
            bor = B.normal(" ".join(x[0] for x in sozlar[i:i + len(kerak)]))
            q = difflib.SequenceMatcher(None, " ".join(kerak), bor).ratio() - abs(k - n) * 0.04 - (0 if i == satr[k][0] else 0.03)
            if q > ball:
                eng, ball = i, q
    return eng if ball >= 0.6 else satr[n][0]


def salommi(sozlar, i):
    """«Assalomu alaykum», «Salom», «Xayrli kun» kabi boshlang'ich so'z shu yerdan boshlanadimi."""
    w = B.normal(sozlar[i][0]).replace(" ", "")
    if w.startswith(("assalom", "asalom", "assalam", "asalam")):
        return True
    keyingi = B.normal(sozlar[i + 1][0]) if i + 1 < len(sozlar) else ""
    if w == "salom" and keyingi.startswith(("alayk", "aleyk")):
        return True
    # yakka «salom» faqat yangi gap boshida; «salom yo'lladi / aytdi» — salomlashish emas
    gap_boshi = i == 0 or sozlar[i][1] - sozlar[i - 1][2] >= 0.25 or sozlar[i - 1][0][-1:] in ".!?"
    return gap_boshi and ((w == "salom" and not keyingi.startswith(("yolla", "ayt", "yubor", "ber", "deb"))) or
                          (w in ("xayrli", "hayrli") and keyingi.startswith(("kun", "kech", "tong", "oqshom"))))


# Tabrik boshlanishini bildiradigan so'zlar (normallashtirilgan matnda): kuchli va oddiy
BOSHLASH = re.compile(r"\b(boshladi[km]|boshlay(man|miz|mizmi|pman|pmiz|lik)|boshlayap(man|miz)|diqqat bilan( \w+)? (tingla|eshit)\w*|diqqat qiling\w*|"
                      r"diqqatingiz\w* \w+|quloq (soling|tuting)\w*|marhamat( \w+)? (tingla|eshit)\w*|"
                      r"tabri\w+( \w+)? (tinglang|eshiting|boshlandi|boshlanadi)\w*|"
                      r"(eshittir|oqi|oqib ber|oqib eshittir|boshla|yetkaz|ayt)\w*sa[mk] (maylimi\w*|mayli|bol\w*mi)|"
                      r"(eshittir|oqi|boshla)\w*(ay|aylik)mi|maylimi\w*|ruxsat\w* (bilan|bering\w*|berasiz\w*)|quloq bering\w*|etibor (bering|qiling)\w*)\b")
TINGLASH = re.compile(r"\b(tinglang(iz|lar|izlar)?|eshiting(iz|lar|izlar)?|eshitami[zn]\w*|tinglaymiz|eshittira(man|miz)|eshitasiz\w*|marhamat|"
                      r"oq(ib|iyman|iymiz)( (beraman|beramiz|eshittiraman|eshittiramiz))?)\b")
QOSHIMCHA = {"bolmasa", "endi", "hozir", "iltimos", "marhamat", "unda", "birga", "birgalikda", "shuni", "buni", "mana", "xop", "ha", "mayli", "qani",
             "azizlar", "dostlar", "aziz", "hurmatli", "jon", "xolos", "bizni", "meni", "diqqat", "bilan", "boladi", "albatta", "rahmat", "ozi"}
SHER_ELONI = re.compile(r"\b(sher\w*|misra\w*|tortlik\w*|satrlar\w*)\b.*\b(bagishla\w*|qabul \w+|oqi\w*|eshit\w*|tingla\w*|atadi\w*|atayman|yolla\w*)\b")
TANISH_SOZ = re.compile(r"\b(nomidan|tomonidan|mikrofon\w*|boshlovchi\w*|tinglovchi\w*|tabriknoma\w*|(yolla|yubor)(di|gan|yapti|moqda|ymiz|yman|ishdi|ishgan|amiz)\w*|tabriklaydi\w*|buyurtma\w*)\b")


def belgi_top(sozlar, satr):
    """Matndan tabrik boshlanishi mumkin bo'lgan joylar -> [(kuch, so'z raqami, aytilgan belgi)], vaqt tartibida.
    3 — «boshladim / diqqat bilan tinglang / eshiting» va undan keyingi salom; 2 — shunday so'zning o'zi (tabrik undan keyingi gapdan);
    1.5 — ikkinchi «Assalomu alaykum»; 1 — faqat «tinglang/eshiting»."""
    n, matn, joy = len(sozlar), "", []                 # matndagi har bir belgi qaysi so'zga tegishli
    for i, x in enumerate(sozlar):
        q = B.normal(x[0]).replace(" ", "") + " "
        matn += q
        joy += [i] * len(q)
    qator = {i: r for r in satr for i in r}
    salom = [i for i in range(n) if salommi(sozlar, i)]
    topildi = [(2, m) for m in BOSHLASH.finditer(matn)] + [(1, m) for m in TINGLASH.finditer(matn)]
    natija = {}
    for kuch, m in sorted(topildi, key=lambda x: x[1].start()):
        i, oxir = joy[m.start()], joy[m.end() - 1]
        keyin = next((x for x in salom if oxir < x <= oxir + 18 and sozlar[x][1] - sozlar[oxir][2] <= 12), None)
        # salom belgidan ancha keyin kelsa ham tabrik belgining o'zidan boshlanadi; faqat orada hali tanishuv davom etsa — salomdan
        orada = B.normal(" ".join(x[0] for x in sozlar[oxir + 1:keyin])) if keyin is not None else ""
        yaqin = keyin is not None and (keyin - oxir <= 5 and sozlar[keyin][1] - sozlar[oxir][2] <= 4 or TANISH_SOZ.search(orada))
        if keyin is not None:
            kuch = 3
        if yaqin:
            k = keyin
        else:
            k, r = oxir + 1, qator[oxir]
            for q in ([x for x in r if x > oxir], qator.get(r[-1] + 1, [])):  # «...tinglang bo'lmasa», «Ha, mayli» — yangi gap undan keyin
                m_ = [B.normal(sozlar[x][0]).replace(" ", "") for x in q]
                if q and q[0] == k and len(q) <= 4 and (all(x in QOSHIMCHA for x in m_) or m_[-1].startswith(("tinglovchi", "mehmon", "azizlar", "dostlar"))):
                    k = q[-1] + 1
        if k < n and (k not in natija or natija[k][0] < kuch):
            natija[k] = (kuch, k, " ".join(x[0] for x in sozlar[i:oxir + 1]).strip(" .,!?"))
    # «boshladim, diqqat bilan tinglang» — ketma-ket belgilar bitta: oxirgisidan keyin boshlanadi
    r = [natija[k] for k in sorted(natija)]
    r = [x for q, x in enumerate(r) if not (q + 1 < len(r) and r[q + 1][1] - x[1] <= 6 and sozlar[r[q + 1][1]][1] - sozlar[x[1]][1] <= 6 and x[0] < 3)]
    bor = {x[1] for x in r}
    r += [(1.5, i, "ikkinchi salom") for i in salom if i not in bor and i >= 6 and sozlar[i][1] - sozlar[0][1] >= 5]
    return sorted(r, key=lambda x: x[1])


def belgi_mos(belgilar, sozlar, tab):
    """AI ko'rsatgan joy yonidagi aytilgan belgi (bo'lsa) — tabrik aynan o'shandan boshlanadi."""
    t = sozlar[tab][1]
    oraliq = {3: (-18, 10), 2: (-14, 6), 1.5: (-8, 5), 1: (-6, 2.5)}
    yaqin = [x for x in belgilar if oraliq[x[0]][0] <= sozlar[x[1]][1] - t <= oraliq[x[0]][1]]
    if salommi(sozlar, tab):                           # AI salomni ko'rsatdi: faqat undan keyingi, topshirishdan so'nggi salom kuchliroq
        yaqin = [x for x in yaqin if x[1] == tab or x[0] >= 3 or (x[0] >= 2 and x[1] < tab)]
    return max(yaqin, key=lambda x: (x[0], -abs(sozlar[x[1]][1] - t))) if yaqin else None


def asosiy_belgi(sozlar, satr, belgilar, kam):
    """Tabrik boshlanadigan belgi. «Eshittirsam maylimi?»dan keyin yana tanishuv («... nomidan», «mikrofonda») davom etsa — keyingi belgi olinadi."""
    uzun = sozlar[-1][2] - sozlar[0][1]
    chek = sozlar[0][1] + (min(max(45, uzun * 0.5), uzun * 0.75) if kam > 1 else uzun * 0.4)
    nomzod = [x for x in belgilar if x[0] >= kam and x[1] >= 1 and sozlar[x[1]][1] <= chek and (kam > 1 or x[1] >= 4)]
    for q, x in enumerate(nomzod):
        t = sozlar[x[1]][1]
        keyingi = next((y for y in belgilar if y[1] > x[1] and y[0] >= 1.5 and sozlar[y[1]][1] <= chek), None)
        if keyingi and any(x[1] <= g[0] < keyingi[1] and sozlar[g[0]][1] <= t + 40 and
                           TANISH_SOZ.search(B.normal(" ".join(sozlar[i][0] for i in g))) for g in satr):
            continue
        return x
    return nomzod[-1] if nomzod else None


def qoida_tabrik(sozlar, satr=None, belgilar=None):
    """AI tahlil qila olmasa: aytilgan so'zlar, ikkinchi salom, bo'lmasa — tanishuv gaplari («... nomidan») tugagan joy."""
    satr = satr or satrlarga(sozlar)
    belgilar = belgi_top(sozlar, satr) if belgilar is None else belgilar
    for kam in (3, 2, 1.5, 1):
        x = asosiy_belgi(sozlar, satr, belgilar, kam)
        if x:
            return x[1]
    return mazmun_tabrik(sozlar, satr)


TABRIK_SOZ = re.compile(r"\b(tabrikla(yman|ymiz|b|gani|sh)\w*|qutla\w+|muborak\w*|(aziz|mehribon|qadrli|suyukli|jondan|gozal|dilbar|hurmatli) (?!tinglov|mehmon|dostlar)\w+|"
                        r"\w{3,}(jonim|ginam|jonginam)|(ona|ota|dada|aya|oyi|opa|aka|uka|singl|ogl|qiz|dost|dugona|amma|xola|buvi|bobo)(m|im|jon)|"
                        r"(tug\w+|tavallud) (kun|ayyom|yosh)\w*ng(iz)?\w*|(sizga|senga|sizni|seni|sizning|sening)|tila(yman|ymiz|gim|klarim)\w*|"
                        r"\w+(ing|ingiz|inglar) (bolsin|bosin)|(bol|yur|yash|kor)ing\w*|umr\w*|baxt\w*|sihat\w*|salomatlik\w*|omad\w*)\b")
KIRISH_SOZ = re.compile(r"\b(assalom\w*|asalom\w*|assalam\w*|salom|xayrli (kun|kech|tong|oqshom)\w*|yaxshimisi\w*|yaxshi yuribsi\w*|qalay\w*|qandaysi\w*|ahvol\w*|"
                        r"charchama\w*|tinglovchi\w*|dostlar|mehmon\w*|ismim|mikrofon\w*|boshlovchi\w*|telegram\w*|kanal\w*|bot\w*|"
                        r"(tug\w+|tavallud) (kun|ayyom)\w*(i|lari)( ekan| munosabati)?)\b")


def mazmun_tabrik(sozlar, satr, sher=None):
    """Aytilgan belgi ham, AI javobi ham bo'lmasa: salom-alik va tanishuv gaplari tugab, murojaat, tabrik va tilaklar boshlanadigan satr.
    Matnni ikkiga eng yaxshi ajratadigan joy olinadi. So'zlar ham yordam bermasa — boshlanishdagi eng uzun pauza."""
    bosh, tugash = sozlar[0][1], sozlar[sher][1] if sher else sozlar[-1][2]
    uzun = tugash - bosh
    m = [B.normal(" ".join(sozlar[i][0] for i in q)) for q in satr]
    ball = []                                          # + tabrikka, - tanishuvga o'xshaydi
    for x in m:
        t, k = min(3, len(TABRIK_SOZ.findall(x))), min(3, 2 * len(TANISH_SOZ.findall(x)) + len(KIRISH_SOZ.findall(x)))
        ball.append(t - 1.5 * k)
    joylar = [k for k in range(1, len(satr)) if sozlar[satr[k][0]][1] - bosh >= 2.5 and sozlar[satr[k][0]][1] <= bosh + min(max(45, uzun * 0.5), uzun * 0.75)]
    if not joylar:
        return None
    if any(x > 0 for x in ball) and any(x < 0 for x in ball):
        eng = max(joylar, key=lambda k: (sum(ball[k:]) - sum(ball[:k]) + (0.5 if ball[k] > 0 else 0), -k))
    else:
        yaqin = [k for k in joylar if sozlar[satr[k][0]][1] <= bosh + max(8, uzun * 0.35)] or joylar[:1]
        eng = max(yaqin, key=lambda k: sozlar[satr[k][0]][1] - sozlar[satr[k - 1][-1]][2])
    return satr[eng][0]


def elondan_keyin(sozlar, satr, i):
    """«Ushbu she'rni sizga bag'ishlayman» — hali she'r emas: keyingi satrga o'tamiz."""
    for _ in range(2):
        k = next(k for k, q in enumerate(satr) if i in q)
        if k + 1 < len(satr) and i == satr[k][0] and SHER_ELONI.search(B.normal(" ".join(sozlar[x][0] for x in satr[k]))):
            i = satr[k + 1][0]
        else:
            break
    return i


def bogin(t):
    return sum(ch in "aeiou" for ch in t)


def qofiyadosh(a, b):
    """Ikki satr oxiri ohangdoshmi (kamida 3 harf yoki takror so'zdan oldingi so'zlar)."""
    a, b = a.split(), b.split()
    if not a or not b:
        return False
    if a[-1] == b[-1]:
        a, b = a[:-1], b[:-1]
        if not a or not b:
            return False
        return a[-1] != b[-1] and a[-1][-2:] == b[-1][-2:]
    return len(a[-1]) >= 3 and a[-1][-3:] == b[-1][-3:]


def qoida_sher(sozlar, satr, boshidan):
    """AI tahlil qila olmasa: bo'g'ini teng, 2-4 (yoki 1-2-4, 1-4, 1-2/3-4) satri qofiyadosh ikki to'rtlikni izlaydi."""
    m = [B.normal(" ".join(sozlar[i][0] for i in r)) for r in satr]

    def tortlik(k):
        q = m[k:k + 4]
        if len(q) < 4:
            return 0
        bg = [bogin(x) for x in q]
        if min(bg) < 5 or max(bg) > 17 or max(bg) - min(bg) > 4:
            return 0
        return 2 * qofiyadosh(q[1], q[3]) + qofiyadosh(q[0], q[2]) + qofiyadosh(q[0], q[3]) + 2 * (qofiyadosh(q[0], q[1]) and qofiyadosh(q[2], q[3]))
    for k in range(len(satr)):
        if satr[k][0] >= boshidan and tortlik(k) and tortlik(k + 4):
            # to'rtlik chegarasi: yaqin 4 satrdan qofiyasi eng to'liq joylashgani
            nomzod = [x for x in range(k, min(k + 4, len(satr))) if tortlik(x) and tortlik(x + 4)]
            return satr[max(nomzod, key=lambda x: (tortlik(x) + tortlik(x + 4), -x))][0]
    return None


def vazn_sher(sozlar, boshidan=0, talab=5):
    """Matndan she'rni vazn va qofiya bo'yicha izlaydi: transkript satrlariga qaramay, so'zlarni bir xil bo'g'inli misralarga
    bo'lib ko'radi, ketma-ket ikki to'rtlikning qofiyasi va misra oxiridagi pauzalarni baholaydi. -> [(ball, so'z raqami)] (kuchlisi oldinda)"""
    n = len(sozlar)
    soz = [B.normal(x[0]).replace(" ", "") for x in sozlar]
    bg = [bogin(x) for x in soz]
    pz = [sozlar[i + 1][1] - sozlar[i][2] if i + 1 < n else 1.0 for i in range(n)]

    def misralar(i, m):
        natija, oxir = [], []
        for _ in range(8):
            jami, joy, k = 0, [], i
            while k < n and jami <= m + 2:
                jami += bg[k]
                if m - 2 <= jami <= m + 2:
                    joy.append((min(pz[k], 0.6) - 0.05 * abs(jami - m), k))
                k += 1
            if not joy:
                return None
            k = max(joy)[1]
            natija.append(" ".join(soz[i:k + 1])); oxir.append(pz[k]); i = k + 1
        return natija, oxir

    def qof(q):
        a, b, c, d = q
        x = qofiyadosh
        return max(3 * x(b, d) + x(a, c) + x(a, b), 2 * (x(a, b) and x(c, d)) + x(b, c), 2 * x(a, d))
    natija = {}
    for i in range(max(0, boshidan), n):
        if i and pz[i - 1] < 0.12 and sozlar[i - 1][0][-1:] not in ".!?,;:":
            continue                               # misra odatda pauzadan keyin boshlanadi
        for m in (7, 8, 9, 10, 11, 12, 14, 15):
            r = misralar(i, m)
            if not r:
                continue
            q1, q2 = qof(r[0][:4]), qof(r[0][4:])
            if not q1 or not q2:
                continue
            ball = q1 + q2 + sum(p >= 0.12 for p in r[1]) / 4
            natija[i] = max(natija.get(i, 0), ball)
    return sorted(((b, i) for i, b in natija.items() if b >= talab), key=lambda x: (-x[0], x[1]))


def bitta_tortlik(sozlar, boshidan=0):
    """Qisqa (4 misrali) she'r: bir xil bo'g'inli, qofiyadosh 4 misra, orasida pauzalar bilan -> so'z raqami yoki None."""
    n, eng = len(sozlar), None
    soz = [B.normal(x[0]).replace(" ", "") for x in sozlar]
    bg = [bogin(x) for x in soz]
    pz = [sozlar[i + 1][1] - sozlar[i][2] if i + 1 < n else 1.0 for i in range(n)]
    x = qofiyadosh
    for i in range(max(1, boshidan), n):
        if pz[i - 1] < 0.12 and sozlar[i - 1][0][-1:] not in ".!?,;:":
            continue
        for m in (7, 8, 9, 10, 11, 12, 14, 15):
            q, tin, farq, k = [], 0, 0, i
            for _ in range(4):
                jami, joy, bosh = 0, [], k
                while k < n and jami <= m + 1:
                    jami += bg[k]
                    if abs(jami - m) <= 1:
                        joy.append((min(pz[k], 0.6) - 0.1 * abs(jami - m), k, abs(jami - m)))
                    k += 1
                if not joy:
                    break
                _, o, f = max(joy)
                q.append(" ".join(soz[bosh:o + 1])); tin += pz[o] >= 0.12; farq += f; k = o + 1
            if len(q) < 4 or tin < 3:
                continue
            a, b, c, d = q
            ball = max(3 * x(b, d) + x(a, c) + x(a, b), 2 * (x(a, b) and x(c, d)) + x(b, c), 2 * x(a, d)) + tin / 4 - farq / 4 + i / n
            if ball >= 3.5 and (eng is None or ball > eng[0]):
                eng = (ball, i)
    return eng[1] if eng else None


def uchinchi_joy(sozlar, satr, quyi, dur):
    """She'r umuman topilmadi: 3-musiqa baribir kirsin — tabrikning oxirgi uchdan biridagi eng katta pauzadan keyingi gap boshi."""
    oxir = sozlar[-1][2]
    if oxir - quyi < 30:
        return None
    eng = None
    for k in range(1, len(satr)):
        i = satr[k][0]
        t = (sozlar[i][1] - quyi) / (oxir - quyi)
        if 0.45 <= t <= 0.8 and sozlar[i][1] < min(oxir - 8, dur - 4):
            ball = min(sozlar[i][1] - sozlar[i - 1][2], 1.5) + 0.4 * (sozlar[i - 1][0][-1:] in ".!?") - abs(t - 0.62)
            if eng is None or ball > eng[0]:
                eng = (ball, i)
    return eng[1] if eng else None


def tortlik_orqaga(sozlar, sher, erkin=False):
    """Topilgan she'r boshidan oldingi 4 misra ham shu vaznda va qofiyadoshmi -> ularning birinchi so'zi (yoki None)."""
    n = len(sozlar)
    soz = [B.normal(x[0]).replace(" ", "") for x in sozlar]
    pz = [1.0 if not i else sozlar[i][1] - sozlar[i - 1][2] for i in range(n)]      # so'zdan oldingi pauza

    def yur(i, m, yon):                                # 4 misra: oldinga (yon=1) yoki orqaga (-1) -> (misralar, chegaralar)
        q, chek = [], []
        for _ in range(4):
            jami, nomzod, k = 0, [], i if yon > 0 else i - 1
            while 0 <= k < n and jami <= m + 2:
                jami += bogin(soz[k])
                keyin = k + 1 if yon > 0 else k         # misra chegarasidagi so'z
                if abs(jami - m) <= 2 and (keyin >= n or pz[keyin] >= 0.12):
                    nomzod.append((min(pz[keyin], 0.6) if keyin < n else 0.6, -abs(jami - m), keyin))
                k += yon
            if not nomzod:
                return None
            x = max(nomzod)
            a, o = (i, x[2]) if yon > 0 else (x[2], i)
            q.append((" ".join(soz[a:o]), sum(bogin(w) for w in soz[a:o]))); chek.append(x[2]); i = x[2]
        return (q, chek) if yon > 0 else (q[::-1], chek[::-1])

    eng = None
    for m in (7, 8, 9, 10, 11, 12, 14, 15):
        old = yur(sher, m, 1)
        if not old or max(x[1] for x in old[0]) - min(x[1] for x in old[0]) > 3:
            continue
        orq = yur(sher, m, -1)
        if not orq or max(x[1] for x in orq[0]) - min(x[1] for x in orq[0]) > 3:
            continue
        a, b, c, d = (x[0] for x in orq[0])
        x = qofiyadosh
        qof = max(3 * x(b, d) + x(a, c) + x(a, b), 2 * (x(a, b) and x(c, d)), 2 * x(a, d), 2 * x(a, c))
        farq = sum(abs(q[1] - m) for q in old[0] + orq[0])
        # erkin: she'rni AI emas, qoida topgan — qofiyasi eshitilmasa ham vazni aynan bir xil oldingi to'rtlik she'rniki
        tekis = erkin and all(abs(q[1] - m) <= 1 for q in orq[0]) and sum(abs(q[1] - m) for q in orq[0]) <= 2 and sum(abs(q[1] - m) for q in old[0]) <= 2
        if (qof >= 2 and farq <= 9) or (qof == 1 and farq <= 5) or tekis:
            ball = qof * 2 - farq * 0.5
            if eng is None or ball > eng[0]:
                eng = (ball, orq[1][0])
    return eng[1] if eng else None


def sher_orqaga(sozlar, satr, sher, quyi, vazn, erkin=False):
    """Topilgan joydan oldin ham she'r bormi: e'lon gapi yoki vazni va qofiyasi mos oldingi to'rtlik bo'lsa — she'r o'shandan boshlanadi."""
    k0 = next(k for k, q in enumerate(satr) if sher in q)
    t = sozlar[sher][1]
    for k in range(k0 - 1, -1, -1):                    # «ushbu she'rni sizga bag'ishlayman» — undan keyingi satr
        if sozlar[satr[k][0]][1] < max(quyi, t - 40):
            break
        if SHER_ELONI.search(B.normal(" ".join(sozlar[i][0] for i in satr[k]))) and sozlar[satr[k + 1][0]][1] > quyi:
            return satr[k + 1][0], "e'lon gapidan keyin"
    yangi = sher
    for _ in range(6):                                 # to'rtlikma-to'rtlik orqaga: sakkiz misrasi hozirgi boshlanishgacha yetadigan joy
        t = sozlar[yangi][1]
        oldin = [(b, i) for b, i in vazn if i < yangi and b >= 7 and sozlar[i][1] > quyi and t - sozlar[i][1] <= 25]
        if oldin:
            kuchli = max(oldin)[0]
            yangi = min(i for b, i in oldin if b >= kuchli - 1)
            continue
        i = tortlik_orqaga(sozlar, yangi, erkin)
        if i is None or sozlar[i][1] <= quyi:
            break
        yangi = i
    return (yangi, "oldingi to'rtlik ham she'r") if yangi != sher else (sher, "")


def gemini_chegara_fn(s):
    if not GEMINI_KEY:
        return None

    async def fn(path, dur, holat=lambda f, m: None):
        kichik = path + ".ai.mp3"
        tezlik = 64 if dur < 1200 else 32
        await M.ishga(["-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", f"{tezlik}k", kichik], timeout=300)
        with open(kichik, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        pcm = await M.pcm_oqi(path)
        holat(16, "Sun'iy intellekt tinglab, so'zga aylantirmoqda")
        sozlar, usul = await sozga_aylantir(s, pcm, holat)
        if not sozlar:
            log.warning("AI ovozni so'zga aylantira olmadi")
            ai_xato("nutq", "ovoz matnga aylanmadi")
            return None
        for ai in (True, False):                       # AI javobi kutilmagan ko'rinishda kelib xato bersa — faqat matn qoidalari bilan
            try:
                return await tahlil(path, dur, holat, b64, pcm, sozlar, usul, ai)
            except Exception as e:
                log.exception("AI tahlil (ai=%s)", ai)
                ai_xato("tahlil", f"{type(e).__name__}: {e}")
        return None

    async def tahlil(path, dur, holat, b64, pcm, sozlar, usul, ai):
        async def sora(*a, **k):
            """Kuchli AI limiti tugamaguncha faqat kuchlisi ishlaydi (band bo'lsa, kutib qayta so'raladi). Yengili — zaxira: limit tugagandagina."""
            j, m = None, ""
            for urinish in range(3 if ai else 0):
                if not kuchli_bor():
                    break
                if urinish:
                    await asyncio.sleep(8 * urinish)
                j, m = await gemini_poyga(s, KUCHLI, *a, **k)
                if j:
                    break
            if ai and not j:
                j, m = await gemini_json(s, TAHLIL_MODELLAR, *a, **k)
            for kalit in ("sherlar", "belgilar"):       # ro'yxat o'rnida boshqa narsa kelsa
                if j and not isinstance(j.get(kalit), list):
                    j[kalit] = []
            return j, m
        satr = satrlarga(sozlar)
        matn = "\n".join(f"[{k + 1}] ({sozlar[r[0]][1]:.1f}) " + " ".join(sozlar[i][0] for i in r) for k, r in enumerate(satr))
        log.info("Matn (%s, %d so'z):\n%s", usul, len(sozlar), matn[:6000])
        izlar = [usul]                                 # bot egasi /tafsilot bilan ko'radigan izoh
        belgilar = belgi_top(sozlar, satr)

        def satri(i):
            return next(k + 1 for k, r in enumerate(satr) if i in r)
        belgi_m = ", ".join(f"line {satri(i)} («{b}»)" for _, i, b in belgilar[:8]) or "-"
        holat(26, "Sun'iy intellekt so'zlarni tahlil qilmoqda")
        j, model = await sora([{"inline_data": {"mime_type": "audio/mp3", "data": b64}},
                                                          {"text": PROMPT.format(matn=matn, dur=dur, belgi=belgi_m)}])
        # kimdan-kimga shubhali bo'lsa, qayta so'rov hoziroq, qolgan aniqlashtirishlar bilan bir vaqtda ketadi
        toliq = " ".join(x[0] for x in sozlar)
        aytilgan = kimdan_sozdan(toliq)
        jk = {k: (str(v) if k in ("kimga", "kimdan", "ishonch") else v) for k, v in (j or {}).items()}
        kim_ish = None
        if kim_ziddiyat(jk, aytilgan):
            oldingi = f"A first quick look gave kimdan={jk.get('kimdan')}, kimga={jk.get('kimga')}; it is doubtful, verify it." if j else ""
            kim_ish = asyncio.create_task(sora([{"inline_data": {"mime_type": "audio/mp3", "data": b64}},
                                                {"text": KIM_PROMPT.format(matn=matn, oldingi=oldingi)}], chuqur="low"))
        # --- 2-qism: tabrik ---
        if j:
            t = j.get("tabrik") if isinstance(j.get("tabrik"), dict) else None
            tab = soz_top(sozlar, satr, t.get("satr"), str(t.get("boshi", ""))) if t else None
            b = belgi_mos(belgilar, sozlar, tab) if tab is not None else None
            kuchli = asosiy_belgi(sozlar, satr, belgilar, 3)
            if b is None and not (tab is not None and tab >= 4 and salommi(sozlar, tab) and not kuchli):
                # aytilgan belgi yo'q yoki AI boshqa joyni ko'rsatyapti — matn mazmuni bo'yicha alohida aniqlaymiz
                holat(28, "Tabrik boshlangan joy aniqlanmoqda")
                o = min(dur, max(75.0, (sozlar[tab][1] if tab is not None else 0) + 40, (sozlar[kuchli[1]][1] if kuchli else 0) + 40), 420.0)
                jt, _m = await sora([
                    {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(M.wav_bolak(pcm, 0.0, o)).decode()}},
                    {"text": TABRIK_PROMPT.format(o=o, taxmin=satri(tab) if tab is not None else "-", belgi=belgi_m, matn="\n".join(
                        q for q, r in zip(matn.split("\n"), satr) if sozlar[r[0]][1] < o))}])
                yangi = soz_top(sozlar, satr, jt["satr"], str(jt.get("boshi", ""))) if jt and jt.get("satr") else None
                if yangi is not None and sozlar[yangi][1] <= o:
                    tab = yangi
                    izlar.append("tabrik matn mazmunidan topildi" + (f": {str(jt.get('sabab'))[:120]}" if jt.get("sabab") else ""))
                elif kuchli:
                    tab = kuchli[1]
                b = belgi_mos(belgilar, sozlar, tab) if tab is not None else None
            hal = False
            if b and tab is not None and b[1] != tab and abs(sozlar[b[1]][1] - sozlar[tab][1]) > 1 and kuchli_bor():
                # aytilgan belgi bilan AI javobi ikki xil joyni ko'rsatyapti: o'rtasidagi gaplarni eshitib, AI o'zi hal qiladi
                holat(28, "Tabrik boshlangan joy tekshirilmoqda")
                x, y = sorted((tab, b[1]))
                a, o = max(0.0, sozlar[x][1] - 20), min(dur, sozlar[y][1] + 20)
                jt, _m = await sora([
                    {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(M.wav_bolak(pcm, a, o)).decode()}},
                    {"text": QAYSI_PROMPT.format(a=a, o=o, x=satri(x), y=satri(y), matn="\n".join(
                        q for q, r in zip(matn.split("\n"), satr) if a - 0.1 <= sozlar[r[0]][1] <= o))}])
                yangi = soz_top(sozlar, satr, jt["satr"], str(jt.get("boshi", ""))) if jt and jt.get("satr") else None
                if yangi is not None and a - 0.1 <= sozlar[yangi][1] <= o:
                    izlar.append(f"tabrik joyi ikki xil chiqdi ({sozlar[x][1]:.1f} va {sozlar[y][1]:.1f}-soniya), AI hal qildi: {sozlar[yangi][1]:.1f}-soniya"
                                 + (f" — {str(jt.get('sabab'))[:120]}" if jt.get("sabab") else ""))
                    tab, hal = yangi, True
            if b and not hal:
                tab = b[1]
                izlar.append(f"tabrik belgisi: «{b[2]}»")
            sherlar = [soz_top(sozlar, satr, x.get("satr"), str(x.get("boshi", ""))) for x in j.get("sherlar") or [] if isinstance(x, dict)]
        else:
            tab = qoida_tabrik(sozlar, satr, belgilar)
            sherlar = [qoida_sher(sozlar, satr, tab or 0)]
        if tab is None or sozlar[tab][1] - sozlar[0][1] < 2.5:
            # AI «tanishuv yo'q» dedi yoki topolmadi: 2-musiqa baribir qo'yiladi — salom-alikdan keyingi birinchi tabrik gapidan
            i = next((i for i in sorted(x for x in sherlar if x) if sozlar[i][1] - sozlar[0][1] >= 8), None)
            yangi = mazmun_tabrik(sozlar, satr, i)
            if yangi is not None and not (i and sozlar[i][1] - sozlar[yangi][1] < 4):
                tab = yangi
                izlar.append("aytilgan belgi yo'q: tabrik salom-alik va tanishuv gaplari tugagan joydan olindi")
        # ayrimlar tanishuvdan keyin darhol she'r o'qib, tabrik so'zlarini undan keyin aytadi: 2-qism she'rning o'zidan boshlanadi
        sherdan_keyin = None
        if j and tab is not None:
            for x in sorted(i for i in sherlar if i and i < tab):
                if (sozlar[tab][1] - sozlar[x][1] >= 8 and sozlar[x][1] - sozlar[0][1] >= 2.5 and not any(x < b[1] <= tab and b[0] >= 1.5 for b in belgilar)
                        and not TANISH_SOZ.search(B.normal(" ".join(q[0] for q in sozlar[x:tab])))):
                    izlar.append(f"she'r tabrik so'zlaridan oldin o'qilgan: 2-qism {sozlar[x][1]:.1f}-soniyadagi she'rdan boshlandi")
                    sherdan_keyin, tab = tab, x
                    break
        sher_oxir = {}                                     # she'r boshi -> undan keyingi birinchi so'z (AI aytgan oxirgi satr bo'yicha)
        for x in (j or {}).get("sherlar") or []:
            if isinstance(x, dict) and isinstance(x.get("oxirgi_satr"), int) and 0 < x["oxirgi_satr"] < len(satr):
                i = soz_top(sozlar, satr, x.get("satr"), str(x.get("boshi", "")))
                if i is not None and satr[x["oxirgi_satr"]][0] > i:
                    sher_oxir[i] = satr[x["oxirgi_satr"]][0]

        def oxiri(i):
            """Shu joydan boshlangan she'rdan keyingi birinchi so'z (ma'lum bo'lmasa — None)."""
            y = min(sher_oxir, key=lambda x: abs(sozlar[x][1] - sozlar[i][1]), default=None)
            return sher_oxir[y] if y is not None and abs(sozlar[y][1] - sozlar[i][1]) <= 4 else None
        gaplar = [sozlar[r[0]][1] for k, r in enumerate(satr) if k and sozlar[r[0]][1] - sozlar[satr[k - 1][-1]][2] >= 0.25]
        ovoz_boshi = await asyncio.to_thread(M.gap_boshlari, pcm)

        def lahza(i):
            """So'z haqiqatda yangragan lahza: matn vaqtlari ovozdan surilib qolgan bo'lsa, tuzatiladi."""
            d = M.vaqt_surilishi([t for t in gaplar if abs(t - sozlar[i][1]) <= 75], ovoz_boshi)
            if d:
                izlar.append(f"{sozlar[i][1]:.1f}-soniyada matn vaqti {d:+.2f} s tuzatildi")
            return M.almashish(pcm, sozlar[i - 1][2] + d, sozlar[i][1] + d, sozlar[i + 1][1] + d if i + 1 < len(sozlar) else None)
        kirish = tab is not None and sozlar[tab][1] - sozlar[0][1] >= 2.5       # tabrikdan oldin tanishuv bormi
        qismlar = [{"tur": "tanishuv" if kirish or (tab is None and j is None) else "tabrik", "bosh": 0.0}]
        if kirish:
            qismlar.append({"tur": "tabrik", "bosh": lahza(tab)})
        # --- 3-qism: birinchi she'rdan oxirigacha ---
        quyi = sozlar[tab][1] if tab is not None else sozlar[0][1]

        def mos(i):
            return i and quyi <= sozlar[i][1] < dur - 4

        taxmin_sher = []

        async def sher_izla(nega):
            """Butun yozuvni faqat she'r uchun qayta tinglatish."""
            holat(29, "She'r qismi izlanmoqda")
            qism = path + ".she.mp3"
            await M.ishga(["-ss", f"{max(0.0, quyi - 1):.2f}", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k", qism], timeout=300)
            with open(qism, "rb") as f:
                b64q = base64.b64encode(f.read()).decode()
            js, m2 = await sora([
                {"text": f"The audio below starts at second {max(0.0, quyi - 1):.0f} of the recording; transcript times count from the recording's beginning."},
                {"inline_data": {"mime_type": "audio/mp3", "data": b64q}},
                {"text": SHER_IZLA_PROMPT.format(matn=matn, boshi=satri(tab) if tab is not None else 1,
                                                 nomzod=", ".join(str(satri(i)) for _, i in vazn[:4]) or "-")}])
            i = None
            if js and js.get("satr"):
                i = soz_top(sozlar, satr, js["satr"], str(js.get("boshi", "")))
                if mos(i):
                    taxmin_sher.append(i)              # ishonchi past bo'lsa ham, boshqa hech narsa topilmasa kerak bo'ladi
                if (soniya(js.get("ehtimol"), 50) or 0) < 35:
                    i = None
            for x in sorted([x for x in (js or {}).get("nomzodlar") or [] if isinstance(x, dict) and x.get("satr")], key=lambda x: -(soniya(x.get("ball"), 0) or 0)):
                y = soz_top(sozlar, satr, x["satr"], str((x.get("tortlik") or [""])[0]) if isinstance(x.get("tortlik"), list) else "")
                if mos(y):
                    taxmin_sher.append(y)
            izlar.append(f"{nega} → qayta izlandi: " + (f"{sozlar[i][1]:.0f}-soniya, ishonch {js.get('ehtimol')}%" if i is not None else
                                                          "topilmadi" if js else "AI javob bermadi"))
            return i if mos(i) else None
        izlar.append(f"Tabrik {sozlar[tab][1]:.1f}-soniyada: «" + " ".join(x[0] for x in sozlar[tab:tab + 8]) + "…»" if tab is not None
                     else "Tabrik boshi topilmadi")
        vazn = [x for x in await asyncio.to_thread(vazn_sher, sozlar, tab or 0) if mos(x[1])]
        sher = next((i for i in sorted(x for x in sherlar if x) if mos(i)), None)
        # tabrikning o'zi qisqa she'r bilan ochilib, asosiy she'r keyin kelsa — alohida musiqa o'sha keyingisiga
        keyingi = [i for i in sorted(x for x in sherlar if x) if mos(i) and sozlar[i][1] - quyi >= 15]
        if sher is not None and sozlar[sher][1] - quyi < 2.5 and keyingi:
            sher = keyingi[0]
            izlar.append("tabrik she'r bilan boshlangan, keyingi she'r olindi")
        izlandi, erkin = False, not j
        if j:
            izlar.append("1-tahlil: " + (f"she'r {sozlar[sher][1]:.0f}-soniyada" if sher is not None else "she'r topilmadi"))
            if sher is None:
                izlandi, sher = True, await sher_izla("1-tahlilda yo'q")
        if sher is None and vazn and vazn[0][0] >= 6:      # AI topmadi/javob bermadi, vazn va qofiya esa aniq she'rni ko'rsatyapti
            kuchli = vazn[0][0]
            sher = min(i for b0, i in vazn if b0 >= kuchli - 2)
            erkin = True
            izlar.append(f"vazn va qofiya bo'yicha topildi: {sozlar[sher][1]:.0f}-soniya")
        if sher is not None and j:
            # she'r joyi vazn-qofiya bilan aynan mos kelsa, qayta so'ralmaydi (kuchli AI limiti ko'proq tabrikka yetadi)
            aniq = bool(vazn) and vazn[0][0] >= 6 and any(abs(sozlar[i][1] - sozlar[sher][1]) <= 1 for b, i in vazn if b >= vazn[0][0] - 2)
            if aniq:
                izlar.append("she'r joyi vazn va qofiya bilan tasdiqlandi")
            for _ in range(0 if aniq or (model not in YENGIL and not kuchli_bor()) else 2):
                holat(31, "She'r boshlangan joy aniqlanmoqda")
                a, o = max(0.0, quyi - 1, sozlar[sher][1] - 60), min(dur, sozlar[sher][1] + 30)
                shu = [k for k, r in enumerate(satr) if sozlar[r[0]][1] >= a - 0.1 and sozlar[r[-1]][2] <= o + 0.1]
                js, _m = await sora([
                    {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(M.wav_bolak(pcm, a, o)).decode()}},
                    {"text": SHER_PROMPT.format(a=a, o=o, taxmin=satri(sher), matn="\n".join(
                        f"[{k + 1}] ({sozlar[satr[k][0]][1]:.1f}) " + " ".join(sozlar[i][0] for i in satr[k]) for k in shu))}])
                if js and js.get("satr"):
                    yangi = soz_top(sozlar, satr, js["satr"], str(js.get("boshi", "")))
                    # satrma-satr belgilar: tanlangan satrdan oldin uzluksiz «S» bo'lsa, she'r o'shandan boshlangan
                    blg = {x["satr"]: str(x.get("tur", "")).upper()[:1] for x in js.get("belgilar") or [] if isinstance(x, dict) and isinstance(x.get("satr"), int)}
                    if yangi is not None and yangi == satr[satri(yangi) - 1][0]:
                        q = satri(yangi)
                        while blg.get(q - 1) == "S" and mos(satr[q - 2][0]):
                            q -= 1
                        yangi = satr[q - 1][0]
                    if yangi is not None and _m in YENGIL and model not in YENGIL and sozlar[yangi][1] > sozlar[sher][1] + 3:
                        izlar.append(f"yengil model {sozlar[yangi][1]:.1f}-soniyani aytdi, kuchlisining javobi qoldirildi")
                        yangi = None
                    if mos(yangi) and a - 0.1 <= sozlar[yangi][1] <= o:
                        izlar.append(f"aniq boshlanishi: {sozlar[yangi][1]:.1f}-soniya, qofiya {js.get('qofiya')}")
                        chetda = sozlar[yangi][1] - a < 6 and a > quyi      # parcha boshida — she'r undan ham oldin boshlangan bo'lishi mumkin
                        sher = yangi
                        if chetda:
                            continue
                elif js and not izlandi and (_m not in YENGIL or model in YENGIL):                   # bu joyda she'r yo'q ekan — butun yozuvdan qayta izlaymiz
                    izlandi, boshqa = True, await sher_izla("ko'rsatilgan joyda she'r emas")
                    if boshqa is not None:
                        sher = boshqa
                        continue
                break
        if sher is None:                                   # oxirgi chora: she'r e'lon qilingan gapdan keyingi satr
            for k, q in enumerate(satr[:-4]):
                if mos(satr[k + 1][0]) and SHER_ELONI.search(B.normal(" ".join(sozlar[i][0] for i in q))):
                    sher = satr[k + 1][0]
                    izlar.append("she'r e'lon qilingan gapdan keyin olindi")
        if sher is None:                                   # hech biri aniq emas: ishonchi pastroq topilmalar
            i = taxmin_sher[0] if taxmin_sher else vazn[0][1] if vazn else await asyncio.to_thread(bitta_tortlik, sozlar, (tab or 0) + 1)
            if mos(i) and sozlar[i][1] - quyi >= 2.5:
                sher, erkin = i, True
                izlar.append(f"she'r taxminan olindi ({'AI nomzodi' if taxmin_sher else 'vazn' if vazn else 'bitta to‘rtlik'}): {sozlar[i][1]:.0f}-soniya")
        if sher is not None:
            oldin, sabab = sher_orqaga(sozlar, satr, sher, quyi, vazn, erkin)
            if mos(oldin) and oldin < sher and not erkin:      # she'rni AI topgan, qoida esa oldinroqni aytyapti: AI tasdiqlasagina siljitamiz
                a, o = max(0.0, sozlar[oldin][1] - 6), min(dur, sozlar[sher][1] + 15)
                shu = [k for k, q in enumerate(satr) if a - 0.1 <= sozlar[q[0]][1] <= o]
                js, _m = await sora([
                    {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(M.wav_bolak(pcm, a, o)).decode()}},
                    {"text": TASDIQ_PROMPT.format(a=a, o=o, b=satri(sher), x=satri(oldin), matn="\n".join(
                        f"[{k + 1}] ({sozlar[satr[k][0]][1]:.1f}) " + " ".join(sozlar[i][0] for i in satr[k]) for k in shu))}], chuqur="low") if kuchli_bor() else (None, "")
                if str((js or {}).get("tur", "")).strip().upper()[:1] != "S":
                    izlar.append(f"{sozlar[oldin][1]:.1f}-soniyadagi gaplar hali she'r emas, joyi o'zgartirilmadi")
                    oldin = sher
            if mos(oldin) and oldin < sher:
                izlar.append(f"she'r oldinroq boshlangan ({sabab}): {sozlar[oldin][1]:.1f}-soniya")
                sher = oldin
            yangi = elondan_keyin(sozlar, satr, sher)
            sher = yangi if mos(yangi) else sher
        if sher is not None:
            if sozlar[sher][1] - quyi < 2.5:               # tabrikning o'zi she'r bilan boshlangan
                qismlar[-1]["tur"] = "sher"
                k = sherdan_keyin if sherdan_keyin is not None and sherdan_keyin > sher else oxiri(sher)

                def joyli(k):
                    return k is not None and sozlar[k][1] - sozlar[sher][1] >= 8 and min(dur, sozlar[-1][2]) - sozlar[k][1] >= 12
                if joyli(k) and (model not in YENGIL or kuchli_bor()):      # she'r tugab, oddiy gap boshlanadigan joyni AI eshitib tasdiqlaydi
                    holat(32, "She'r tugagan joy aniqlanmoqda")
                    a, o = max(0.0, sozlar[sher][1] - 1, sozlar[k][1] - 45), min(dur, sozlar[k][1] + 45)
                    shu = [x for x, q in enumerate(satr) if a - 0.1 <= sozlar[q[0]][1] <= o]
                    js, _m = await sora([
                        {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(M.wav_bolak(pcm, a, o)).decode()}},
                        {"text": SHER_OXIRI_PROMPT.format(a=a, o=o, b=max(satri(sher), shu[0] + 1 if shu else 1), taxmin=satri(k), matn="\n".join(
                            f"[{x + 1}] ({sozlar[satr[x][0]][1]:.1f}) " + " ".join(sozlar[i][0] for i in satr[x]) for x in shu))}], chuqur="low")
                    if js and "satr" in js:
                        k = soz_top(sozlar, satr, js["satr"], str(js.get("boshi", ""))) if js["satr"] else None
                        k = k if k is not None and a <= sozlar[k][1] <= o else None
                if joyli(k):
                    qismlar.append({"tur": "tabrik", "bosh": lahza(k)})
                    izlar.append(f"she'r 2-qismda, {sozlar[k][1]:.1f}-soniyada tugadi: undan keyingi tabrik so'zlariga alohida musiqa")
                else:
                    izlar.append("she'r 2-qismda va oxirigacha davom etadi")
            else:
                k = oxiri(tab) if tab is not None and tab in sherlar else None
                if k is not None and kirish and (sozlar[min(k, sher)][1] - quyi) >= max(15, 0.5 * (sozlar[sher][1] - quyi)):
                    qismlar[-1]["tur"] = "sher"            # 2-qism ham asosan she'r: unga ham she'rga mos musiqa
                    izlar.append("2-qism ham she'r")
                qismlar.append({"tur": "sher", "bosh": lahza(sher)})
        else:
            i = uchinchi_joy(sozlar, satr, quyi, dur)
            if i is not None:
                qismlar.append({"tur": "tilak", "bosh": lahza(i)})
                izlar.append(f"she'r topilmadi: 3-musiqa tabrik oxiridagi pauzadan keyin qo'yildi, {sozlar[i][1]:.0f}-soniya")
        izlar.append("Boshi: «" + " ".join(x[0] for x in sozlar[sher:sher + 10]) + "…»" if sher is not None else "She'r topilmadi" + ("" if len(qismlar) > 1 and qismlar[-1]["tur"] == "tilak" else ", 3-musiqa qo'yilmadi"))
        log.info("AI (%s) qismlar=%s topshirish=%r sherlar=%s", model or "qoida", [(q["tur"], round(q["bosh"], 2)) for q in qismlar],
                 (j or {}).get("topshirish"), (j or {}).get("sherlar"))
        # --- kimdan va kimga: qo'shiq toifasi shunga qarab tanlanadi ---
        if kim_ish:
            holat(33, "Tabrik kimga atalgani aniqlanmoqda")
            j2, _ = await kim_ish
            if j2 and str(j2.get("kimga", "")).strip().lower() in KIMGA_NOMI:
                jk = j2
            elif str(jk.get("kimdan")) in KIMDAN_KIMGA and jk.get("kimga") not in KIMDAN_KIMGA[str(jk["kimdan"])]:
                jk = {}                            # ikkinchi tahlil bo'lmadi, birinchisi esa mantiqsiz — so'zlarga qaraymiz
        kimga, kimdan = (str(jk.get(x, "")).strip().lower() for x in ("kimga", "kimdan"))
        if kimga not in KIMGA_NOMI:
            kimga, kimdan = kimga_sozdan(toliq), aytilgan
        if kimga in IKKILIK and kimdan not in IKKILIK[kimga] and aytilgan in IKKILIK[kimga]:
            kimdan = aytilgan
        log.info("Kimdan=%s kimga=%s ishonch=%s dalil=%s", kimdan or "-", kimga or "-", jk.get("ishonch"), str(jk.get("dalil", ""))[:200])
        izoh = str((j or {}).get("izoh", ""))[:300]
        if kimdan in KIMDAN_NOMI:
            izoh = (izoh + "\n" if izoh else "") + "Tabriklovchi: " + KIMDAN_NOMI[kimdan]
        return {"qismlar": qismlar, "izoh": izoh, "toifa": qoshiq_toifasi(kimga, kimdan), "sher_izoh": izlar, "matn": matn, "model": model, "nutq_oxiri": sozlar[-1][2]}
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
            j, _ = await gemini_json(s, YENGIL,
                                     [{"inline_data": {"mime_type": "audio/mp3", "data": b64}}, {"text": KAYFIYAT_PROMPT}], 90, "low")
            k = (j or {}).get("kayfiyat", "")
            if k in ("kayfiyatli", "tasirli"):
                return k
        except Exception:
            log.exception("Gemini kayfiyat")
    try:
        return (await M.kayfiyat_tahlil(path))[0]
    except Exception:
        log.exception("Kayfiyat tahlili")
        return "tasirli"


# ---------------- Mos qo'shiqni tanlash ----------------
TAVSIF_PROMPT = """Listen to this song (usually Uzbek). It may be placed at the end of a personal greeting, so describe what it is about.
Do NOT quote the lyrics. Answer JSON only, in Uzbek:
{"kimga": "<whom the singer addresses: onaga, dadaga, opaga, do'stga, sevgilisiga, hammaga ...>",
 "kimdan": "<in whose voice: o'g'li, qizi, ukasi ... or noma'lum>", "munosabat": "<occasion: tug'ilgan kun, umumiy, to'y, sog'inch ...>",
 "kayfiyat": "<quvnoq | ta'sirli | sokin | g'amgin>", "mazmun": "<one short sentence, own words>"}"""

TANLASH_PROMPT = """You choose the song that will play at the end of a recorded Uzbek greeting. Read the transcript (automatic, may contain mistakes):
who congratulates whom, the occasion, what the greeting and especially the poem speak about, and their mood.
{matn}

Songs of the matching section ({bolim}): number. title | what the song is about (may be missing: then judge by the title and what you know of the song)
{royxat}

Choose the ONE song that continues the greeting best: right addressee and right sender's voice first, then the theme and images of the poem, then mood.
Never choose a sad song about death, separation or longing for someone lost if another one exists.
Answer JSON only: {{"raqam": <number>, "sabab": "<very short reason in Uzbek>"}}"""
OXIRGI_Q = {}        # uid -> yaqinda qo'yilgan qo'shiqlar: ketma-ket bir xili chiqmasin


async def qoshiq_tavsifi(s, f):
    """Qo'shiqni bir marta tinglab, qisqa tavsifini saqlaydi. AI javob bermasa False."""
    papka = tempfile.mkdtemp(prefix="tv_")
    try:
        try:
            yol = await tg_yukla(s, f, papka, "q")
        except M.MontajXato:
            await B.tavsif_qoy(f, "")             # fayl ochilmadi — qayta-qayta urinmaymiz
            return True
        kichik = os.path.join(papka, "k.mp3")
        await M.ishga(["-t", "240", "-i", yol, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", kichik], timeout=180)
        with open(kichik, "rb") as fl:
            b64 = base64.b64encode(fl.read()).decode()
        j, _ = await gemini_json(s, YENGIL,
                                 [{"inline_data": {"mime_type": "audio/mp3", "data": b64}}, {"text": TAVSIF_PROMPT}], 120, "low")
        if not j:
            return False
        await B.tavsif_qoy(f, "; ".join(f"{k}: {str(j[k])[:160]}" for k in ("kimga", "kimdan", "munosabat", "kayfiyat", "mazmun") if j.get(k)))
        return True
    finally:
        shutil.rmtree(papka, ignore_errors=True)


async def tavsif_aylanma(s):
    """Bazadagi qo'shiqlar montaj yo'q paytda bittalab tinglab chiqiladi (har biri faqat bir marta)."""
    await asyncio.sleep(120)
    while GEMINI_KEY:
        kut = 300
        try:
            bor = await B.tavsiflar()
            yoq = next((x["f"] for x in await B.qoshiq_royxat(2000) if x["f"] not in bor), None)
            if yoq and not PULLIK and sum(ai_sarf().get(m, 0) for m in YENGIL) > 120:
                kut = 1800                          # montajlar uchun limit saqlanadi, qolgani ertaga tinglanadi
            elif yoq and not any(x.band() for x in NAVBAT.values()):
                kut = 25 if await qoshiq_tavsifi(s, yoq) else 1800      # limit tugagan bo'lsa — yarim soatdan keyin
            elif yoq:
                kut = 60
        except Exception:
            log.exception("Qo'shiq tavsifi")
        await asyncio.sleep(kut)


async def mos_qoshiq(s, uid, royxat, bolim, matn):
    """Bo'limdagi qo'shiqlardan tabrik va she'r mazmuniga eng mosini tanlaydi -> (qo'shiq, sabab)."""
    royxat = list({B.normal(f"{x.get('ijrochi') or ''} {x.get('nom') or ''}") or x["f"]: x for x in royxat}.values())
    eski = OXIRGI_Q.setdefault(uid, [])
    yaqinda = set(eski[-(len(royxat) // 2):]) if len(royxat) > 1 else set()
    nomzod = [x for x in royxat if x["f"] not in yaqinda] or royxat
    random.shuffle(nomzod)
    x, sabab = nomzod[0], ""
    if len(nomzod) > 1 and matn and GEMINI_KEY:
        try:
            tv = await B.tavsiflar()
        except Exception:
            tv = {}
        nomzod = nomzod[:60]
        qator = "\n".join(f"{i + 1}. {' — '.join(y for y in (q.get('ijrochi'), q.get('nom')) if y)[:90]} | {tv.get(q['f']) or '-'}" for i, q in enumerate(nomzod))
        j, _ = await gemini_json(s, list(dict.fromkeys(YENGIL + TAHLIL_MODELLAR)), [{"text": TANLASH_PROMPT.format(matn=matn[:15000], bolim=bolim, royxat=qator)}], 90, "low")
        try:
            n = int((j or {}).get("raqam")) - 1
            if 0 <= n < len(nomzod):
                x, sabab = nomzod[n], str(j.get("sabab", ""))[:200]
        except (TypeError, ValueError):
            pass
    eski.append(x["f"]); del eski[:-60]
    return x, sabab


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
    papka, rasmlar = tempfile.mkdtemp(prefix="ai_"), []
    try:
        fayllar, maydon, user = await formani_oqi(request, papka, max_fayl=1, rasmlar=rasmlar)
        p = json.loads(maydon.get("params") or "{}")
    except Exception as e:
        shutil.rmtree(papka, ignore_errors=True)
        return xato_javob(e)
    j = await ai_ish(request.app, user, p, papka, fayllar, rasmlar)
    if j.get("ok") and not j.get("eski"):
        buyurtma_xabari(request.app, user["id"], "ikki" if j.get("video") else "audio", j.get("navbat"), j["ish"])
    return web.json_response(j)


# Bot egasining qoidalari: «Fon Music N» faqat belgilangan qismga yoki faqat belgilangan odamga atalgan tabrikka qo'yiladi.
# Ro'yxatda yo'q musiqalar hamma joyga qo'yilishi mumkin. qism: tabrik — tabrik so'zlari, sher — she'r (2- yoki 3-qismda kelishidan qat'i nazar; tilak — AI ishlamagandagi 3-qism).
FON_QOIDA = {26: {"qism": ("tabrik", "sher", "tilak")}, 19: {"qism": ("tabrik", "sher", "tilak")}, 20: {"qism": ("sher",)},
             7: {"kimga": "ona"}, 42: {"kimga": "dada"}}
FON_RAQAM = re.compile(r"\bfon ?(?:music|musiqa|musika|muzika|muzyka) ?0*(\d+)\b")


def fon_qoidasi(x):
    """Musiqa nomidagi raqam bo'yicha qoida: «Fon Music 26.mp3» -> FON_QOIDA[26] yoki {}."""
    m = FON_RAQAM.search(B.normal(x.get("n") or ""))
    return FON_QOIDA.get(int(m[1]), {}) if m else {}


def fon_tanla(fonlar, turlar, toifa, qolda=None):
    """Har bir qismga fon musiqa: 1-qismga kayfiyatli, qolganiga ta'sirli; qoidasi borlari faqat o'z joyiga; takrorlanmaydi.
    qolda — foydalanuvchi o'zi tanlagani {tanishuv|tabrik|sher: musiqa}: qoida va kayfiyatga qaralmaydi, tanlanmagan qismlar avto."""
    kim, natija, qolda = (toifa or "").split("_")[0], [], qolda or {}
    joy = {"tilak": "sher", "xulosa": "sher"}
    aniq = [qolda.get(joy.get(tur, tur)) for tur in turlar]
    if qolda and not any(aniq):                # AI ovozda faqat boshqa qismlarni topdi: tanlangani baribir ishlatiladi
        aniq = [qolda.get("tabrik") or qolda.get("tanishuv") or qolda.get("sher")] * len(turlar)
    bor = {x["f"] for x in aniq if x}
    for i, tur in enumerate(turlar):
        if aniq[i]:
            natija.append(aniq[i])
            continue
        mumkin = []
        for x in fonlar:
            q = fon_qoidasi(x)
            if ("qism" not in q or (i > 0 and tur in q["qism"])) and ("kimga" not in q or q["kimga"] == kim):
                mumkin.append(x)
        mumkin = mumkin or [x for x in fonlar if not fon_qoidasi(x)] or fonlar      # boshqa musiqa umuman bo'lmasa — montaj to'xtamasin
        yangi = [x for x in mumkin if x["f"] not in bor]
        if i == 0:
            mos = [x for x in yangi if x.get("k") == "kayfiyatli"]
        else:
            mos = [x for x in yangi if x.get("k") != "kayfiyatli" or "qism" in fon_qoidasi(x)]
        x = random.choice(mos or yangi or [x for x in mumkin if not natija or x["f"] != natija[-1]["f"]] or mumkin)
        natija.append(x)
        bor.add(x["f"])
    return natija


def fon_qoida_matn(fonlar):
    """/baza uchun: qoidasi bor musiqalar bazada topildimi."""
    bor = {}
    for x in fonlar:
        m = FON_RAQAM.search(B.normal(x.get("n") or ""))
        if m:
            bor[int(m[1])] = bor.get(int(m[1]), 0) + 1
    izoh = {"ona": "faqat onaga", "dada": "faqat otaga"}
    return "\n".join(f"{'✅' if n in bor else '❌ topilmadi:'} Fon Music {n} — " + (izoh[q["kimga"]] if "kimga" in q else "faqat she'r qismi" if q["qism"] == ("sher",) else "2- yoki 3-qism")
                     for n, q in sorted(FON_QOIDA.items()))


MONTAJ_BOR = ("Bu fayl allaqachon montaj qilingan: ichida fon musiqa va qo'shiq bor. Yana montaj qilinsa, musiqalar ustma-ust tushadi.\n\n"
              "🎙 Montaj uchun musiqasiz, asl ovozni yuklang.\n🎬 Tayyor montajdan video qilmoqchi bo'lsangiz — «Video yasash» bo'limidan foydalaning.")


async def ai_ish(app, user, p, papka, fayllar=(), rasmlar=(), davom=None):
    """Audio montaj ishini ochadi (ilovadan ham, bot chatidan ham). Rasm bo'lsa — montaj ustiga video ham yasaladi,
    bitta tayyor video yuboriladi. rasmlar — yuklangan fayllar, p["rasmlar"] — botga yuborilganlar [{f, s}]. -> javob (dict)"""
    def rad(xato):
        shutil.rmtree(papka, ignore_errors=True)
        return {"ok": False, "xato": xato}
    if TUGAYAPTI["h"]:
        return rad(TUGAYAPTI_MATN)
    rasm_tg = [x for x in p.get("rasmlar") or [] if imzo_togri(x)][:RASM_MAX]
    videoli = bool(rasmlar or rasm_tg)
    if fayllar and not davom and await M.montaj_qilinganmi(fayllar[0][0]):
        return rad(MONTAJ_BOR)
    try:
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
        # bitta musiqa ikki marta yuklangan bo'lsa (nomi bir xil) — bittasi qoladi, aks holda almashgani eshitilmaydi
        hammasi = list({x["f"]: x for x in fonlar}.values())
        fonlar = list({B.normal(x.get("n") or "") or x["f"]: x for x in reversed(hammasi)}.values())
        if len(fonlar) < 3 <= len(hammasi) or len(fonlar) < 2 <= len(hammasi):
            fonlar = hammasi                       # nomlari bir xil («audio», «musiqa»...), lekin boshqa-boshqa fayllar
        if not fonlar:
            raise web.HTTPBadRequest(text="Hali fon musiqa yo'q. «Sozlamalar → Fon musiqalar» bo'limiga kamida 1 ta fon musiqa yuklang.")
    except web.HTTPException as e:
        return rad(e.text)
    except Exception:
        log.exception("AI montaj")
        return rad("Yuklashda xato.")

    # foydalanuvchi o'zi tanlagan fonlar: faqat o'zining, umumiy ro'yxatdagi yoki imzoli musiqa qabul qilinadi
    fon_t = p.get("fon_tanlov") if isinstance(p.get("fon_tanlov"), dict) else {}
    hf = {x["f"]: x for x in hammasi}
    fon_t = {k: hf[x] if isinstance(x, str) else {"f": x["f"], "n": str(x.get("n") or "Musiqa")[:60], "k": ""}       # imzoli — telefondan hozir yuklangani
             for k in ("tanishuv", "tabrik", "sher") for x in [fon_t.get(k)] if (isinstance(x, str) and x in hf) or imzo_togri(x)}
    tanlov = []                               # montajda ishlatilgan musiqalar (AI tahlilidan keyin tanlanadi)
    rejim = p.get("qoshiq_rejim") or ("avto" if p.get("qoshiq", True) else "yoq")
    tanlangan = p.get("tanlangan") if isinstance(p.get("tanlangan"), dict) else None
    # o'z kutubxonasidagi qo'shiq imzosiz keladi — file_id faqat shu botniki bo'lishi mumkin, xavfsiz
    if rejim in ("tanlash", "yuklash") and not (tanlangan and (tanlangan.get("f") or jamendo_ochir(tanlangan.get("j")))):
        return rad("Qo'shiq tanlanmagan. Qo'shiqni tanlang yoki «Avto qo'shiq»ni belgilang.")
    sozlama = p.get("sozlama") if isinstance(p.get("sozlama"), dict) else {}
    bosh_m = sozlama.get("bosh") if isinstance(sozlama.get("bosh"), dict) else None
    if bosh_m and not imzo_togri(bosh_m):
        return rad("Boshlang'ich musiqa topilmadi. Sozlamalarda uni o'chirib, qaytadan yuklang.")
    s, ovoz0 = app["s"], (fayllar[0][0] if fayllar else None)
    kalit = takror_kalit(user["id"], "ai" + json.dumps(p, sort_keys=True), [f[0] for f in fayllar] + list(rasmlar))
    eski_ish = None if davom else takror_bormi(kalit)
    if eski_ish:
        shutil.rmtree(papka, ignore_errors=True)
        return {"ok": True, "navbat": 0, "ish": eski_ish, "eski": True, "video": videoli}
    manba_f = [("ovoz", *f[:2]) for f in fayllar[:1]] + [("rasm", x) for x in rasmlar]

    q_max = int(sozlama.get("qoshiq_max") or 240)
    yozuvda = {}                                       # yozuvning o'zida qo'shiq bo'lsa: {"f", "t"}

    async def qoshiq_fn(toifa, tahlil=None):
        """AI aniqlagan toifadagi qo'shiq; u yerda bo'lmasa — «Tug'ilgan kun»; u ham bo'sh bo'lsa — toifasiz qo'shiq yoki Jamendo."""
        if yozuvda.get("f"):
            return yozuvda["f"], f"yozuvingizning o'zidagi qo'shiq ({M.vaqt_yoz(yozuvda['t'])} dan)"
        if rejim == "yoq":
            return None, ""
        if rejim in ("tanlash", "yuklash"):
            if tanlangan.get("j"):
                return await jamendo_yukla(s, jamendo_ochir(tanlangan["j"]), papka)
            return await musiqa_yukla(s, tanlangan["f"], papka, "qoshiq", "qoshiq", q_max), tanlangan.get("nom") or "Tanlangan qo'shiq"
        # Tartib: har bir toifa uchun avval foydalanuvchining o'z qo'shiqlari, keyin umumiy baza (bot egasida ikkalasi birga).
        # Boshqa odamga atalgan qo'shiq (masalan, o'g'ilga «Ona uchun») hech qachon qo'yilmaydi.
        guruhlar = []                                  # [(qo'shiqlar, bo'lim)] — ustuvorlik bo'yicha
        # eski (kim tomonidan ekani ajratilmagan) qo'shiqlar ham o'sha odamga atalgan — «Tug'ilgan kun»dan oldin ko'riladi
        for t in ([toifa] if toifa else []) + ([toifa.split("_")[0]] if "_" in toifa else ["dost"] if toifa == "dugona" else []) + ([] if toifa == "tugilgan" else ["tugilgan"]):
            ozim = [{"f": x["f"], "nom": x.get("n", "")} for x in qoshiqlar if x.get("c") == t]
            if ozim and not admin(user["id"]):
                guruhlar.append((ozim, t))
            try:
                bazada = await B.toifadan(t, 200)
                fl = {x["f"] for x in bazada}
                if admin(user["id"]):
                    bazada += [x for x in ozim if x["f"] not in fl]
            except Exception:
                log.exception("Baza")
                bazada = ozim if admin(user["id"]) else []
            if bazada:
                guruhlar.append((bazada, t))
        # mos bo'limlar bo'sh: toifasi belgilanmagan qo'shiqlar — o'ziniki va umumiy bazadagisi
        ozim = [{"f": x["f"], "nom": x.get("n", "")} for x in qoshiqlar if x.get("c") in (None, "", "boshqa")]
        try:
            fl = {x["f"] for x in ozim}
            ozim += [x for x in await B.toifadan("boshqa", 200) if x["f"] not in fl]
        except Exception:
            log.exception("Baza")
        if ozim:
            guruhlar.append((ozim, ""))
        xatolar = 0
        for royxat, bolim in guruhlar:
            bn = dict((k, t) for t, k in TOIFA_TUGMALAR).get(bolim) or KIMGA_NOMI.get(bolim)
            nechta, buzuq = len(royxat), set()
            while len(buzuq) < min(3, nechta):         # fayli ochilmagan qo'shiq o'rniga boshqasi olinadi — montaj to'xtamaydi
                x, sabab = await mos_qoshiq(s, user["id"], [q for q in royxat if q["f"] not in buzuq], bn or "toifasiz",
                                            None if buzuq else (tahlil or {}).get("matn"))
                try:
                    yol = await musiqa_yukla(s, x["f"], papka, "qoshiq", "qoshiq", q_max)
                except M.MontajXato as e:
                    log.warning("Avto qo'shiq ochilmadi (%s): %s", x.get("nom"), e)
                    buzuq.add(x["f"]); xatolar += 1
                    continue
                log.info("Avto qo'shiq: toifa=%s, bo'lim=%s (%d ta), tanlandi=%s, sabab=%s", toifa or "-", bolim or "-", nechta, x.get("nom"), sabab)
                nom = " — ".join(y for y in (x.get("ijrochi"), x.get("nom")) if y) or "Qo'shiq"
                return yol, nom + (f" («{bn}» bo'limidan, {nechta} tadan)" if bn else f" (toifasiz, {nechta} tadan)") + (f"\n   Sababi: {sabab}" if sabab else "")
        if ish in ISHLAR:
            tn = dict((k, t) for t, k in TOIFA_TUGMALAR).get(toifa) or KIMGA_NOMI.get(toifa) or toifa
            ISHLAR[ish]["_qoshiq_yoq"] = f"{xatolar} ta qo'shiq fayli ochilmadi" if xatolar else f"«{tn or 'Tug\u02bbilgan kun'}» va «Tug'ilgan kun» bo'limlarida qo'shiq yo'q"
        return await jamendo_qoshiq(s, papka)

    def jarayon(foiz, matn):
        if ish in ISHLAR:
            bosqich_vaqti(ISHLAR[ish], matn)
            ISHLAR[ish].update(foiz=int(foiz * 0.45 if videoli else foiz), bosqich=matn)

    chegara_asl, chegara = gemini_chegara_fn(s), None
    if chegara_asl:
        async def chegara(*a):
            """AI tahlili bir marta qilinadi: bot yangilanib, ish davom ettirilsa — tayyor javob ishlatiladi."""
            t = (davom or {}).get("tahlil") or await chegara_asl(*a)
            if ish in ISHLAR:
                ISHLAR[ish]["_tahlil"] = t
            return t

    async def ish_fn():
        nom = p.get("nom") or (fayllar[0][1] if fayllar else "") or "Tabrik montaj"
        if davom and davom.get("audio") and videoli:       # audio qismi yangilanishdan oldin tayyor bo'lgan — faqat video qoldi
            ISHLAR[ish]["_audio"] = davom["audio"]
            return await rasm_video(davom["audio"], nom, bezak_sozlama(sozlama))
        ovoz = ovoz0 or await tg_yukla(s, ovoz_tg, papka, "ovoz")
        if not ovoz0 and await M.montaj_qilinganmi(ovoz):
            raise M.MontajXato(MONTAJ_BOR)
        # «O'zgartirish» uchun asl ovozni saqlab qo'yamiz
        mb = None if videoli else {"f": ovoz_tg, "s": imzo(ovoz_tg)} if ovoz_tg else await manba_saqla(s, user["id"], ovoz, (fayllar[0][1] if fayllar else "ovoz.m4a"))
        if mb and ish in ISHLAR:
            ISHLAR[ish]["manba"] = {"ovoz": mb}
        jarayon(9, "Yozuv tekshirilmoqda")
        try:                                           # yozuv oxirida qo'shiq bo'lsa: fon musiqa undan oldin tugaydi, ikkinchi qo'shiq qo'yilmaydi
            x = await M.qoshiqni_ajrat(ovoz, papka)
        except Exception:
            log.exception("Yozuvdagi qo'shiq")
            x = None
        if x:
            ovoz = x[0]
            if rejim not in ("tanlash", "yuklash"):    # qo'shiqni o'zi tanlagan bo'lsa — yozuvdagisining o'rniga o'sha qo'yiladi
                yozuvda.update(f=x[1], t=x[2])
            log.info("Yozuvning o'zida qo'shiq bor: %.1f-soniyadan", x[2])

        async def fon_fn(toifa, turlar):
            """Har bir qismga qoidaga mos musiqa -> (fayllar, qismlarning fayl raqamlari)."""
            har_qism = fon_tanla(fonlar, turlar, toifa, fon_t)
            tanlov[:] = list({x["f"]: x for x in har_qism}.values())
            log.info("Fon musiqalar: toifa=%s, %s", toifa or "-", ", ".join(f"{t}={x.get('n')}" for t, x in zip(turlar, har_qism)))
            fl = [x["f"] for x in tanlov]
            return [await musiqa_yukla(s, f, papka, f"fon{i}", "fon") for i, f in enumerate(fl)], [fl.index(x["f"]) for x in har_qism]
        bosh_yol = None
        if bosh_m:
            try:
                bosh_yol = await tg_yukla(s, bosh_m["f"], papka, "boshlangich")
            except M.MontajXato:
                raise M.MontajXato("Boshlang'ich musiqani olib bo'lmadi. Sozlamalarda uni o'chirib, qaytadan yuklang.")
        AI_XATO.set([])
        jarayon(10, "Ovoz tayyorlanmoqda")
        out, info = await M.ai_tabrik(ovoz, fon_fn, qoshiq_fn, papka, chegara, jarayon=jarayon,
                                      sozlama={"fon": sozlama.get("fon"), "qoshiq_max": 600 if yozuvda else q_max, "qoshiq_ulash": bool(yozuvda),
                                               "tozala": bool(sozlama.get("tozala")), "exo": bool(sozlama.get("exo"))}, boshlangich=bosh_yol)
        if info["usul"] == "ai" and info.get("model"):
            ai_sarf()
            SARF["n"] += 1
        await sarf_saqla()
        if ish in ISHLAR:
            ISHLAR[ish]["dur"] = M.vaqt_yoz((await M.malumot(out))["dur"])
        q_path, q_nom = info["qoshiq"], info.get("q_nom")
        v = M.vaqt_yoz
        kim = KIMGA_NOMI.get((info.get("toifa") or "").split("_")[0], "")
        hisobot = "Montaj tafsiloti" + (f" · {kim}" if kim else "") + "\n\n"
        if bosh_yol:
            hisobot += f"🎬 Boshida: {str(bosh_m.get('n') or 'musiqa')[:60]}\n"
        for k, q in enumerate(info["qismlar"]):
            mus = tanlov[q["mus"]].get("n", "Musiqa") if q["mus"] < len(tanlov) else "Musiqa"
            hisobot += f"{k + 1}. {QISM_NOMI.get(q['tur'], q['tur'])}  {v(q['bosh'])}–{v(q['oxir'])} · 🎵 {mus}\n"
        hisobot += f"🎤 Oxirida qo'shiq: {q_nom}\n" if q_path else f"🎤 Qo'shiq qo'yilmadi: {ISHLAR[ish]['_qoshiq_yoq']}\n" if (ISHLAR.get(ish) or {}).get("_qoshiq_yoq") else ""
        hisobot += ("\n🧠 " + info["izoh"]) if info["usul"] == "ai" and info["izoh"] else \
                   {"ai": "", "xato": "\n⚠️ Sun'iy intellekt hozir javob bermadi, musiqalar nutqdagi pauzalar bo'yicha qo'yildi"}.get(
                       info["usul"], "\n🧠 Qismlar nutqdagi pauzalar bo'yicha ajratildi")
        kerak = min(3, len(info["qismlar"]))
        if fon_t:
            kerak = 0                          # o'zi tanlagan: bitta musiqa bo'lishi ham mumkin
        if len({t["f"] for t in tanlov}) < kerak:
            hisobot += f"\n⚠️ Botda atigi {len(fonlar)} xil fon musiqa bor. Uch qismda uch xil musiqa uchun kamida 3 ta kerak."
        turli = len({t["f"] for t in tanlov})
        if admin(user["id"]) and (info["usul"] != "ai" or turli < kerak or not info.get("model")):       # sababini darrov aytamiz
            sabab = ([f"• AI: {ai_xato_izoh() or 'javob bermadi'}. Musiqalar " + ("matndagi so'zlar" if info["usul"] == "ai" else "pauzalar") + " bo'yicha qo'yildi."]
                     if info["usul"] != "ai" or not info.get("model") else [])
            if turli < kerak:
                sabab.append(f"• Bazada {len(hammasi)} ta fon musiqa bor, kamida 3 ta har xil musiqa kerak.")
            await tg(s, "sendMessage", chat_id=user["id"], text="ℹ️ Montaj haqida (faqat sizga ko'rinadi):\n" + "\n".join(sabab))
        if admin(user["id"]):
            TAFSILOT[user["id"]] = hisobot + "\n\n" + vaqtlar_matn(ISHLAR.get(ish) or {"vaqt": time.time()}) + "\n\n📜 AI tahlili:\n" + "\n".join("• " + x for x in info.get("sher_izoh") or ["tahlil bo'lmadi"]) + (
                "\n\n⚠️ AI xatolari:\n" + "\n".join(f"{a}: {b}" for a, b in (AI_XATO.get() or [])[:8]) if AI_XATO.get() else "") + (
                f"\n\n🤖 {info.get('model') or 'AI javob bermadi'}\n\n📝 AI eshitgan matn (soniyasi bilan):\n{info.get('matn') or '-'}")
        log.info("%s", hisobot)                # qismlar va qo'shiq tafsiloti faqat Render logida
        caption = TAYYOR_MATN
        bz = bezak_sozlama(sozlama)
        if videoli:
            ISHLAR[ish]["_audio"] = out
            return await rasm_video(out, nom, bz)
        out, bz_tg = await bezak_qoll(s, out, papka, nom, bz)
        if bz["matn"]:
            caption = bz["matn"]          # avto matn va/yoki tanlangan she'r fayl bilan birga boradi
        return out, "audio", caption, bz_tg

    async def rasm_video(audio, nom, bz):
        """Tayyor audio montaj + rasmlar -> bitta video. Video navbatida bajariladi."""
        rec = ISHLAR[ish]
        A = (await M.malumot(audio))["dur"]
        if A > VIDEO_MAX_DAQ * 60:
            raise M.MontajXato(f"Montaj {M.vaqt_yoz(A)} chiqdi. Video uchun {VIDEO_MAX_DAQ} daqiqadan oshmasligi kerak.")
        qulf = asyncio.Semaphore(5)

        async def ol(i, x):
            async with qulf:
                return await tg_yukla(s, x["f"], papka, f"trasm{i:03d}")
        yollar = list(rasmlar) + list(await asyncio.gather(*(ol(i, x) for i, x in enumerate(rasm_tg))))
        await yolak_almash(user["id"], rec, "video")

        async def manba():
            """«O'zgartirish» uchun: tayyor audio va rasmlar — video chizilayotgan paytda saqlanadi."""
            mb_audio = await manba_saqla(s, user["id"], audio, "audio.mp3")
            q3 = asyncio.Semaphore(3)

            async def bir(i, y):
                async with q3:
                    return await manba_saqla(s, user["id"], y, f"rasm{i + 1}.jpg", hujjat=True)
            mb_r = [r for r in await asyncio.gather(*(bir(i, y) for i, y in enumerate(rasmlar))) if r] + [{"f": x["f"], "s": x["s"]} for x in rasm_tg]
            if mb_audio:
                rec["manba"] = {"audio": mb_audio, "rasmlar": mb_r, "nisbat": "9:16", "uslub": "kartochka", "mavzu": mavzu}
        reja = keyingi_reja(user["id"])
        mavzu = reja["fon"][0]
        manba_ishi = asyncio.create_task(manba())
        try:
            v_kbps = M.siqish_bitreyt(A, VIDEO_MAX_MB - 12) if M.video_taxmin(len(yollar), A)["eng_katta"] > VIDEO_MAX_MB else None
            video, info = await M.kartochkali_slaydshou(yollar, audio, papka, "9:16", mavzu, v_kbps=v_kbps, reja=reja,
                                                        jarayon=lambda u: rec.update(foiz=int(46 + 52 * u), bosqich="Video chizilmoqda"))
        finally:
            try:
                await manba_ishi
            except Exception:
                log.exception("Manba saqlanmadi")
        rec["dur"] = M.vaqt_yoz(A)
        return nomli_nusxa(video, nom), "video", bz["matn"] or VIDEO_MATN

    if davom:
        ish = davom["ish"]
        davom_yoz(ish, "ai", user, p, manba_f)
        navbatga(app, user["id"], ish_fn, papka, ish, "audio")
        return {"ok": True, "ish": ish}
    if videoli:
        yechildi, qoldi, kerak = await olmos_yech_ikki(user["id"])
    else:
        yechildi, qoldi = await olmos_yech(user["id"], "audio")
        kerak = NARX["audio"]
    if yechildi is None:
        shutil.rmtree(papka, ignore_errors=True)
        return olmos_yetmadi("ikki" if videoli else "audio", qoldi, kerak)
    ish = yangi_ish(user["id"], user, p.get("nom") or (fayllar[0][1] if fayllar else "") or "Tabrik montaj", "slaydshou" if videoli else "aiMontaj")
    ISHLAR[ish].update(qoldi=qoldi, tur_ol="audio", montaj="av" if videoli else "a", **({"olmoslar": yechildi} if videoli else {"olmos": yechildi}))
    TAKROR[kalit] = (ish, time.time())
    davom_yoz(ish, "ai", user, p, manba_f)
    navbat = navbatga(app, user["id"], ish_fn, papka, ish, "audio")
    return {"ok": True, "navbat": navbat, "ish": ish, "balans": qoldi, "video": videoli}


# ---------------- Rasmlardan video (slaydshou) ----------------
FON_NAVBATI = {}


def keyingi_fon(uid):
    """Har bir videoga boshqa fon: hammasi bir martadan chiqmaguncha takrorlanmaydi, ketma-ket ikkita bir xil ham bo'lmaydi."""
    eski, qolgan = FON_NAVBATI.pop(uid, (None, []))
    if not qolgan:
        qolgan = random.sample(M.FONLAR, len(M.FONLAR))
        if qolgan[0] == eski:
            qolgan.append(qolgan.pop(0))
    FON_NAVBATI[uid] = (qolgan[0], qolgan[1:])
    while len(FON_NAVBATI) > 5000:
        FON_NAVBATI.pop(next(iter(FON_NAVBATI)))
    return qolgan[0]


VIDEO_TARIX = {}        # uid -> oxirgi videolarining rejalari (yangilanishdan keyin ham saqlanadi)


def keyingi_reja(uid):
    """Yangi videoning fon, effekt va animatsiyalar ketma-ketligi: oldingi videolarinikidan boshqacha."""
    tarix = VIDEO_TARIX.pop(str(uid), [])
    r = M.video_rejasi(keyingi_fon(uid) if not tarix or uid in FON_NAVBATI else random.choice([x for x in M.FONLAR if x not in {t["fon"][0] for t in tarix[:3]}]), tarix)
    VIDEO_TARIX[str(uid)] = [r] + tarix[:4]
    while len(VIDEO_TARIX) > 300:
        VIDEO_TARIX.pop(next(iter(VIDEO_TARIX)))
    return r


async def api_slaydshou(request):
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
    except Exception as e:
        shutil.rmtree(papka, ignore_errors=True)
        return xato_javob(e)
    try:
        return web.json_response(await ss_ish(request.app, user, p, papka, audio, rasmlar))
    except Exception:
        log.exception("Video ishi")
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": False, "xato": "Yuklashda xato. Qaytadan urinib ko'ring."})


async def ss_ish(app, user, p, papka, audio, rasmlar, davom=None):
    """Video montaj ishini ochadi -> javob (dict). davom — yangilanishdan oldin boshlangan ishni davom ettirish."""
    def rad_(xato):
        shutil.rmtree(papka, ignore_errors=True)
        return {"ok": False, "xato": xato}
    if TUGAYAPTI["h"]:
        return rad_(TUGAYAPTI_MATN)
    audio_tg = p.get("audio_f") if p.get("audio_f") and hmac.compare_digest(imzo(p["audio_f"]), p.get("audio_s", "")) else None
    # rasm tartibi: {"y": i} — yangi yuklangan, {"f","s"} — oldingi montajdan (Telegram'da saqlangan)
    tartib = [x for x in (p.get("rasm_tartib") or []) if isinstance(x, dict)][:RASM_MAX]
    if not tartib:
        tartib = [{"y": i} for i in range(len(rasmlar))]
    tartib = [x for x in tartib if ("y" in x and 0 <= int(x["y"]) < len(rasmlar)) or imzo_togri(x)]
    if not tartib:
        return rad_("Kamida 1 ta rasm yuklang.")
    if not audio and not audio_tg:
        return rad_("Audio tanlang yoki yuklang.")
    s, nisbat = app["s"], p.get("nisbat", "9:16")
    # ✅ Tayyorlashdan OLDIN tekshiruv: audio, uzunlik, video hajmi (512 MB). Muammo bo'lsa — ish ochilmaydi.
    siqish = bool(p.get("siqish"))
    v_kbps = None
    try:
        a0 = audio or await tg_yukla(s, audio_tg, papka, "audio_tg")
        ma = await M.malumot(a0)
    except Exception:
        shutil.rmtree(papka, ignore_errors=True)
        return {"ok": False, "xato": "Audioni ochib bo'lmadi. Boshqa audio tanlang."}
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
        return {"ok": False, "xato": rad}
    tx = M.video_taxmin(len(tartib), A)
    if siqish:
        v_kbps = M.siqish_bitreyt(A, VIDEO_MAX_MB - 12)
        if not v_kbps:
            shutil.rmtree(papka, ignore_errors=True)
            return {"ok": False, "xato": "Audio juda uzun — siqilgan holatda ham video 512 MB ga sig'maydi."}
    elif tx["yuqori"] > VIDEO_MAX_MB:
        shutil.rmtree(papka, ignore_errors=True)
        return {"ok": False, "kod": "katta", "taxmin": round(tx["yuqori"]),
                                  "xato": f"Video ~{round(tx['yuqori'])} MB bo'ladi — {VIDEO_MAX_MB} MB dan katta bo'lmasligi kerak."}
    elif tx["eng_katta"] > VIDEO_MAX_MB:
        v_kbps = M.siqish_bitreyt(A, VIDEO_MAX_MB - 12)   # kafolat: hech qachon 512 MB dan oshmaydi
    uslub, mavzu = p.get("uslub", "kartochka"), p.get("mavzu", "tasodifiy")

    def jarayon(foiz, matn=""):
        if ish in ISHLAR:
            ISHLAR[ish].update(foiz=int(foiz), bosqich=matn)

    async def ish_fn():
        jarayon(3)
        a = a0
        qulf, olindi = asyncio.Semaphore(5), [0]

        async def ol(i, x):
            async with qulf:
                y = rasmlar[int(x["y"])] if "y" in x else await tg_yukla(s, x["f"], papka, f"eski{i:03d}")
            olindi[0] += 1
            jarayon(3 + 5 * olindi[0] / len(tartib), "Rasmlar tayyorlanmoqda")
            return y
        yollar = list(await asyncio.gather(*(ol(i, x) for i, x in enumerate(tartib))))

        async def manba():
            """Qayta montaj uchun rasmlarni saqlash — video chizilayotgan paytda, uni kuttirmasdan."""
            q3 = asyncio.Semaphore(3)

            async def bir(i, x):
                if "y" not in x:
                    return {"f": x["f"], "s": x["s"]}
                async with q3:
                    return await manba_saqla(s, user["id"], yollar[i], f"rasm{i + 1}.jpg", hujjat=True)
            mb_audio = {"f": audio_tg, "s": imzo(audio_tg)} if audio_tg else await manba_saqla(s, user["id"], a, "audio.mp3")
            mb_rasm = await asyncio.gather(*(bir(i, x) for i, x in enumerate(tartib)))
            if ish in ISHLAR:
                ISHLAR[ish]["manba"] = {"audio": mb_audio, "rasmlar": [r for r in mb_rasm if r],
                                        "nisbat": nisbat, "uslub": uslub, "mavzu": mavzu}
        manba_ishi = asyncio.create_task(manba())
        try:
            return await video_yasa(a, yollar)
        finally:
            try:
                await manba_ishi
            except Exception:
                log.exception("Manba saqlanmadi")

    async def video_yasa(a, yollar):
        rasmlar_ = yollar
        if uslub == "klassik":
            out, info = await M.slaydshou(rasmlar_, a, papka, nisbat)
            qosh = "🎞 Klassik"
        else:
            reja = keyingi_reja(user["id"])
            mavzu_ = reja["fon"][0]
            out, info = await M.kartochkali_slaydshou(rasmlar_, a, papka, nisbat, mavzu_,
                                                      jarayon=lambda p: jarayon(8 + p * 90, "Video chizilmoqda"), v_kbps=v_kbps, reja=reja)
            qosh = info.get("mavzu", "")
        out = nomli_nusxa(out, p.get("nom") or "Tabrik video")
        if ish in ISHLAR:
            ISHLAR[ish]["dur"] = M.vaqt_yoz(info["dur"])
        return out, "video", bezak_sozlama(p.get("sozlama"))["matn"] or VIDEO_MATN

    if davom:
        ish = davom["ish"]
        davom_yoz(ish, "ss", user, p, [("audio", audio)] * bool(audio) + [("rasm", x) for x in rasmlar])
        navbatga(app, user["id"], ish_fn, papka, ish, "video")
        return {"ok": True, "ish": ish}
    kalit = takror_kalit(user["id"], "ss" + json.dumps(p, sort_keys=True), ([audio] if audio else []) + rasmlar)
    eski_ish = takror_bormi(kalit)
    if eski_ish:
        shutil.rmtree(papka, ignore_errors=True)
        return {"ok": True, "navbat": 0, "ish": eski_ish}
    yechildi, qoldi = await olmos_yech(user["id"], "video")
    if yechildi is None:
        shutil.rmtree(papka, ignore_errors=True)
        return olmos_yetmadi("video", qoldi)
    ish = yangi_ish(user["id"], user, p.get("nom") or "Tabrik video", "slaydshou")
    ISHLAR[ish].update(olmos=yechildi, qoldi=qoldi, tur_ol="video", montaj="v")
    TAKROR[kalit] = (ish, time.time())
    davom_yoz(ish, "ss", user, p, [("audio", audio)] * bool(audio) + [("rasm", x) for x in rasmlar])
    navbat = navbatga(app, user["id"], ish_fn, papka, ish, ISHLAR[ish]["tur_ol"])
    buyurtma_xabari(app, user["id"], "video", navbat, ish)
    return {"ok": True, "navbat": navbat, "ish": ish, "balans": qoldi}


async def api_montaj(request):
    papka = tempfile.mkdtemp(prefix="mj_")
    fayllar, maydon, fnom = [], {}, ""
    try:
        reader = await request.multipart()
        async for part in reader:
            if part.filename:
                fnom = fnom or part.filename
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
    if TUGAYAPTI["h"]:
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": False, "xato": TUGAYAPTI_MATN})
    amal = maydon.get("amal")
    ish = yangi_ish(user["id"], user, p.get("nom") or fnom, amal or "audio")
    davom_yoz(ish, "mj", user, {"amal": amal, "p": p}, [("fayl", x) for x in fayllar])
    navbat = navbatga(request.app, user["id"], lambda: oddiy_ish(amal, p, fayllar, papka, request.app, ish), papka, ish,
                      "video" if amal == "format" else "audio")
    return web.json_response({"ok": True, "navbat": navbat, "ish": ish})


async def api_holat(request):
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"ok": False})
    user = tekshir_initdata(d.get("initData", ""))
    if not user:
        return web.json_response({"ok": False, "xato": "Ilovani Telegram bot ichidan oching."})
    javob, soralgan = {}, [x for x in (d.get("ishlar") or [])[:100] if isinstance(x, str)]
    for ish in soralgan:
        r = ISHLAR.get(ish)
        if not r and time.time() - BOSHLANDI < 300:    # bot hozirgina yangilandi: ish eski versiyadan topshirilmoqda
            javob[ish] = {"holat": "ishlanmoqda", "foiz": 3, "bosqich": "Bot yangilandi, montaj davom etmoqda"}
            continue
        if not r or r["uid"] != user["id"]:
            javob[ish] = {"holat": "nomalum"}
            continue
        x = {"holat": r["holat"], "foiz": r.get("foiz", 0), "bosqich": r.get("bosqich", ""), "vt": qolgan_vaqt(r)}
        if r["holat"] == "tayyor":
            x.update(f=r.get("f", ""), turi=r.get("turi"), izoh=r.get("izoh", ""),
                     s=imzo(r["f"]) if r.get("f") else "", manba=r.get("manba"), mb=r.get("mb"), dur=r.get("dur", ""), mid=r.get("mid", []))
            if r.get("katta"):
                x.update(katta=f"/yukla/{r['katta']}", katta_mb=r.get("katta_mb"))
        if r["holat"] == "xato":
            x["xato"] = r.get("xato", "")
        if d.get("hammasi"):
            r["kor"] = 1                               # ilova bu ishni biladi
        javob[ish] = x
    yana = []
    if d.get("hammasi"):                               # ilova bilmaydigan ishlar: chatdan boshlangan, javobi yetib bormagan, boshqa telefonda ochilgan
        yana = [{"i": i, "a": r.get("am") or ("slaydshou" if r.get("montaj") in ("v", "av") else "aiMontaj"), "av": int(r.get("montaj") == "av"),
                 "n": r.get("nom") or "Montaj", "v": int(r["vaqt"] * 1000), "foiz": r.get("foiz", 0), "bq": r.get("bosqich", "")}
                for i, r in list(ISHLAR.items()) if r["uid"] == user["id"] and i not in soralgan
                and (r["holat"] in ("navbat", "ishlanmoqda") or not r.get("kor") and time.time() - r["vaqt"] < 86400)][:50]
    return web.json_response({"ok": True, "ishlar": javob, "yana": yana})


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
    stat, yangi = shaxsiy_stat(user["id"], d.get("eski"))
    if yangi:
        await sarf_saqla()
    return web.json_response({"ok": True, "stat": stat, "balans": await B.balans(user["id"]), "admin": admin(user["id"]),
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
        if maydon.get("narx") and (maydon["narx"] != str(PAKETLAR[i][1]) or maydon.get("jami") != str(PAKETLAR[i][0] + PAKETLAR[i][2])):     # ilova eski narx bilan ochiq qolgan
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


async def egasi_bazasi(uid, qoshiqlar=None):
    """Bot egasining o'z telefonidagi ro'yxatida turib, umumiy bazaga tushmagan (yoki u yerda toifasi yo'q) qo'shiqlar bazaga
    o'tkaziladi. Aks holda ular faqat egasining montajlarida ishlab, boshqa foydalanuvchilarga ko'rinmaydi."""
    if qoshiqlar is None:
        qoshiqlar = (await B.profil_ol(uid)).get("qoshiqlar") or []
    if not qoshiqlar:
        return 0
    bor, n = {x["f"]: x.get("toifa") for x in await B.qoshiq_royxat(5000)}, 0
    for x in qoshiqlar:
        c = str(x.get("c") or "boshqa")
        if x["f"] not in bor:
            await B.qosh(x["f"], str(x.get("n") or "Qo'shiq"), "", c, 0, uid)
            n += 1
        elif bor[x["f"]] in (None, "", "boshqa") and c != "boshqa":
            await B.toifa_qoy(x["f"], c)
            n += 1
    if n:
        log.info("Bot egasining %d ta qo'shig'i umumiy bazaga o'tkazildi", n)
    return n


async def api_sozlama(request):
    """Ilovadagi sozlamalar (avto matn, musiqalar) — bot chatidan boshlangan montajda ham ishlatiladi."""
    d, user = await json_user(request)
    if not user:
        return web.json_response({"ok": False})
    x = d.get("soz") if isinstance(d.get("soz"), dict) else {}
    pr = {"matn": str(x.get("matn") or "")[:5000], "ijrochi": str(x.get("ijrochi") or "")[:60], "fon": str(x.get("fon") or "orta")[:10],
          "qoshiq_max": int(soniya(x.get("qoshiq_max"), 240) or 240), "tozala": bool(x.get("tozala")), "exo": bool(x.get("exo")),
          "bosh": x["bosh"] if imzo_togri(x.get("bosh")) else None, "muqova": x["muqova"] if imzo_togri(x.get("muqova")) else None,
          "fonlar": [{"f": str(y["f"]), "n": str(y.get("n") or "")[:60], "k": str(y.get("k") or "")} for y in (d.get("fonlar") or [])[:60] if isinstance(y, dict) and y.get("f")],
          "qoshiqlar": [{"f": str(y["f"]), "n": str(y.get("n") or "")[:60], "c": str(y.get("c") or "")} for y in (d.get("qoshiqlar") or [])[:150] if isinstance(y, dict) and y.get("f")]}
    try:
        await B.profil_qoy(user["id"], pr)
        if admin(user["id"]):
            await egasi_bazasi(user["id"], pr["qoshiqlar"])
    except Exception:
        log.exception("Sozlama saqlanmadi")
        return web.json_response({"ok": False})
    return web.json_response({"ok": True})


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
        qoshiqlar = [dict(x, s=imzo(x["f"])) for x in await B.qoshiq_royxat(2000)]
    except Exception:
        log.exception("Umumiy ro'yxat")
        return web.json_response({"ok": False})        # bo'sh ro'yxat ko'rsatmaymiz — sahifa qayta so'raydi
    try:
        sherlar_y = await B.sher_yashirin()
    except Exception:
        log.exception("Yashirin she'rlar")
        sherlar_y = []
    return web.json_response({"ok": True, "admin": admin(user["id"]), "admin_bor": bool(ADMIN_IDS), "sherlar_y": sherlar_y,
                              "profil": bool(await B.profil_ol(user["id"])),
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


# ---------------- Zaxira: Postgres bo'lmasa, baza bot egasining chatidagi qadalgan faylda saqlanadi ----------------
# Render har yangilanishda diskni tozalaydi, shuning uchun baza ishga tushishda o'sha fayldan tiklanadi.
ZAXIRA_NOM = "montajchi_zaxira.json"
ZAXIRA_IZOH = ("🗄 Montajchi zaxirasi: qo'shiqlar, fon musiqalar va olmoslar.\n\n"
               "❗️ Bu xabarni o'chirmang, qadoqdan (pin) yechmang va bu chatda boshqa xabarni qadamang. Bot yangilanganda baza shundan tiklanadi.")
ZAX = {"tayyor": False, "mid": None, "son": 0, "vaqt": 0, "xato": ""}


async def zaxira_tikla(s, qoshib=False):
    if not ADMIN_IDS:
        ZAX["xato"] = "ADMIN_IDS qo'yilmagan"
        return
    d = await tg(s, "getChat", chat_id=min(ADMIN_IDS))
    if not d.get("ok"):
        ZAX["xato"] = "bot egasining chati ochilmadi (botga /start yuboring)"
        return
    pm = d["result"].get("pinned_message") or {}
    if (pm.get("document") or {}).get("file_name") == ZAXIRA_NOM:
        papka = tempfile.mkdtemp(prefix="zx_")
        try:
            with open(await tg_yukla(s, pm["document"]["file_id"], papka, "z"), encoding="utf-8") as f:
                z = json.load(f)
        except Exception as e:                    # o'qib bo'lmadi — ustidan yozib yubormaymiz, keyinroq yana urinamiz
            ZAX["xato"] = f"zaxira o'qilmadi: {type(e).__name__}"
            log.exception("Zaxira o'qilmadi")
            return
        finally:
            shutil.rmtree(papka, ignore_errors=True)
        ZAX["mid"] = pm["message_id"]
        tiklandi = await B.zaxira_tikla(z, qoshib)
        log.info("Zaxira: %d qo'shiq, %d fon — %s", len(z.get("qoshiqlar") or []), len(z.get("fonlar") or []),
                 "tiklandi" if tiklandi else "kerak bo'lmadi")
        if tiklandi and not qoshib:
            ZAX["son"] = B.OZGARISH               # hozirgina tiklandi — qayta yuborish shart emas
    ZAX.update(tayyor=True, xato="")


async def zaxira_yubor(s):
    if B.postgresmi() or not ZAX["tayyor"] or ZAX["son"] == B.OZGARISH:
        return
    son, uid = B.OZGARISH, min(ADMIN_IDS)
    fayl = json.dumps(await B.zaxira_ol(), ensure_ascii=False).encode()

    async def yubor(method, maydon, **p):
        form = FormData()
        for k, v in p.items():
            form.add_field(k, v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
        form.add_field(maydon, fayl, filename=ZAXIRA_NOM, content_type="application/json")
        async with s.post(f"{API}/{method}", data=form) as r:
            return await r.json()
    if ZAX["mid"]:
        d = await yubor("editMessageMedia", "zf", chat_id=str(uid), message_id=str(ZAX["mid"]),
                        media={"type": "document", "media": "attach://zf", "caption": ZAXIRA_IZOH})
        if not d.get("ok") and (d.get("error_code") == 429 or d.get("error_code", 0) >= 500):
            ZAX["xato"] = "Telegram band"
            return                                # keyingi aylanishda qayta uriniladi
    if not ZAX["mid"] or not d.get("ok"):
        d = await yubor("sendDocument", "document", chat_id=str(uid), caption=ZAXIRA_IZOH, disable_notification="true")
        if not d.get("ok"):
            ZAX["xato"] = str(d.get("description"))[:120]
            log.warning("Zaxira yuborilmadi: %s", d)
            return
        ZAX["mid"] = d["result"]["message_id"]
        q = await tg(s, "pinChatMessage", chat_id=uid, message_id=ZAX["mid"], disable_notification=True)
        if not q.get("ok"):
            ZAX.update(mid=None, xato="zaxira qadalmadi")
            return
    ZAX.update(son=son, vaqt=time.time(), xato="")


async def zaxira_aylanma(s):
    if B.DB_XATO and ADMIN_IDS:
        await tg(s, "sendMessage", chat_id=min(ADMIN_IDS), text="⚠️ DATABASE_URL ga ulanib bo'lmadi, bot vaqtincha Telegram'dagi "
                 f"zaxira bilan ishlayapti.\nSababi: {B.DB_XATO}\n\nRender → Environment dagi DATABASE_URL ni tekshiring.")
    while not B.postgresmi():
        await asyncio.sleep(5 if ZAX["tayyor"] else 30)
        try:
            if not ZAX["tayyor"]:
                await zaxira_tikla(s, qoshib=True)
            await zaxira_yubor(s)
        except Exception:
            log.exception("Zaxira")


ISH_TURI = {"a": "🎙 Audio", "v": "🎬 Video", "av": "🎞 Audio + video"}


def bosqich_vaqti(rec, matn):
    """Har bir bosqich necha soniya olganini yozib boradi (bot egasi /tafsilot bilan ko'radi)."""
    v = rec.setdefault("_vaqtlar", [])
    if not v or v[-1][0] != matn:
        v.append((matn, time.time()))


def vaqtlar_matn(rec):
    v = rec.get("_vaqtlar") or []
    if not v:
        return ""
    oxir = [t for _, t in v[1:]] + [time.time()]
    q = {}
    for (m, a), b in zip(v, oxir):
        q[m] = q.get(m, 0) + b - a
    t0 = rec.get("_t0") or v[0][1]
    return (f"⏱ Jami {(time.time() - t0) / 60:.1f} daqiqa" + (f", navbatda {(t0 - rec['vaqt']) / 60:.1f} daqiqa" if t0 - rec["vaqt"] > 5 else "") + "\n"
            + "\n".join(f"• {m}: {round(x)} s" for m, x in sorted(q.items(), key=lambda z: -z[1]) if x >= 2))


def ishlar_matn():
    """Bot egasi uchun (/ishlar): hozir kimning qanday montaji bajarilyapti, kim navbatda va oxirgi tugaganlari."""
    def bosh(r):
        kim = r.get("kim") or "Ismi noma'lum"
        return f"{ISH_TURI.get(r.get('montaj'), '🛠 Boshqa ish')} — {kim}\n     ID {r['uid']}"

    def soat(t):
        return time.strftime("%H:%M", time.gmtime(t + 5 * 3600))
    hammasi = sorted(ISHLAR.values(), key=lambda r: r["vaqt"])
    faol = [r for r in hammasi if r.get("holat") not in ("tayyor", "xato")]
    ishda, kut = [r for r in faol if r.get("_t0") and r.get("yolak")], [r for r in faol if not (r.get("_t0") and r.get("yolak"))]
    q = [f"⚙️ Hozir: {len(ishda)} ta ishlayapti, {len(kut)} ta navbatda"]
    for sarlavha, l in (("▶️ Ishlayapti", ishda), ("⏳ Navbatda", kut)):
        if l:
            q += ["", sarlavha]
        for i, r in enumerate(l[:20]):
            daq = int((time.time() - r["vaqt"]) // 60)
            holat = f"{int(r.get('foiz') or 0)}%" + (f" · {r['bosqich']}" if r.get("bosqich") else "")
            q.append(f"{i + 1}. {bosh(r)}\n     {holat} · {f'{daq} daqiqa oldin' if daq else 'hozirgina'} buyurtma bergan")
        if len(l) > 20:
            q.append(f"... yana {len(l) - 20} ta")
    tugagan = [r for r in hammasi if r.get("holat") in ("tayyor", "xato") and r.get("montaj")][-10:][::-1]
    if tugagan:
        q += ["", "🕘 Oxirgi buyurtmalar"]
        q += [f"{'✅' if r['holat'] == 'tayyor' else '❌'} {soat(r['vaqt'])} · {bosh(r)}" + (f" · {r['ketdi']:g} daqiqada" if r.get("ketdi") else "") + (f"\n     Sababi: {str(r.get('xato') or '')[:90]}" if r["holat"] == "xato" else "") for r in tugagan]
    return "\n".join(q)[:4000]


async def baza_holati():
    fonlar, qosh = await B.fon_royxat(), await B.soni()
    fon = len(fonlar)
    tv = await B.tavsiflar()
    eshitdi = sum(1 for x in await B.qoshiq_royxat(2000) if x["f"] in tv)
    if B.postgresmi():
        joy = "✅ Postgres (DATABASE_URL) — doimiy"
    elif ZAX["tayyor"] and not ZAX["xato"]:
        joy = "✅ Telegram zaxirasi (qadalgan fayl)" + (f"\nOxirgi saqlash: {int((time.time() - ZAX['vaqt']) // 60)} daqiqa oldin" if ZAX["vaqt"] else "")
        joy += "\n⏳ Oxirgi o'zgarish hozir saqlanmoqda" if ZAX["son"] != B.OZGARISH else ""
    else:
        joy = f"❌ Saqlanmayapti: {ZAX['xato'] or 'nomaʼlum sabab'}"
    band = " · ".join(f"{n}: {sum(NAVBAT[k].faol.values())}/{JOY[k]} ishlamoqda, {len(NAVBAT[k].kut)} kutmoqda" for k, n in (("audio", "🎙 audio"), ("video", "🎬 video")))
    katta = "✅ chatdan olinadi va chatga to'liq sifatda yuboriladi" if await mt_mijoz() else f"❌ chatdan olinmaydi, tayyori havola bilan beriladi ({_MT['sabab'] or 'nomaʼlum'})"
    sf = ai_sarf()
    ai = "\n\n🤖 AI so'rovlari bugun (13:00 da yangilanadi): " + (", ".join(
        f"{m.replace('gemini-', '')} — {n}" + (" (limit tugagan)" if DAM.get(m, 0) > time.time() else "") for m, n in sorted(sf.items(), key=lambda x: -x[1])) or "0")
    return (f"🗄 Baza holati\n\n🎤 Qo'shiqlar: {qosh} ta (AI tinglab chiqqani: {eshitdi} ta)\n🎼 Fon musiqalar: {fon} ta\n⚡️ Tez montajga tayyorlangani: {len(KESH_ISH['tayyor'] & KESH_ISH.get('baza', set()))}/{fon + qosh}\n{fon_qoida_matn(fonlar)}\n\nSaqlanish joyi: {joy}\n\n📦 Katta fayllar (20 MB dan ortiq): {katta}\n\n⚙️ Server: {CPU:g} CPU, {XOTIRA:.0f} MB\n{band}"
            + ai
            + (f"\n\n⚠️ DATABASE_URL ulanmadi: {B.DB_XATO}" if B.DB_XATO else ""))


# ---------------- Bot yangilanganda ishlar yo'qolmasin ----------------
# Render yangi versiyani ishga tushirgach, eskisini yana ~1 daqiqa ushlab turadi va SIGTERM yuboradi. Shunda eski versiya tugamagan
# ishlarni (fayllari, AI tahlili va tayyor audiosi bilan) bot manzili orqali yangisiga topshiradi. Olmos qayta yechilmaydi.
BOSHLANDI = time.time()
MEN = os.urandom(8).hex()                          # shu nusxaning belgisi: o'ziga o'zi topshirib qo'ymasin
TUGAYAPTI = {"h": False}
TUGAYAPTI_MATN = "Bot hozir yangilanmoqda. 1 daqiqadan keyin qayta urinib ko'ring."


def davom_yoz(ish, tur, user, p, fayllar):
    """Ishni boshqa nusxada qaytadan ochish uchun kerakli narsalar. fayllar: [(vazifasi, yo'l[, nom])]"""
    ISHLAR[ish]["_davom"] = {"tur": tur, "user": {"id": user["id"], "first_name": user.get("first_name", "")}, "p": p, "fayllar": fayllar}


def ichki_imzo(t):
    return hmac.new((TOKEN + "davom").encode(), str(t).encode(), hashlib.sha256).hexdigest()


def ichki_sarlavha():
    t = int(time.time())
    return {"X-Vaqt": str(t), "X-Imzo": ichki_imzo(t)}


def ichki_togri(request):
    t = request.headers.get("X-Vaqt", "")
    return t.isdigit() and abs(time.time() - int(t)) < 300 and hmac.compare_digest(ichki_imzo(t), request.headers.get("X-Imzo", ""))


def _ochiq(r):
    """Ish yozuvining uzatsa bo'ladigan qismi."""
    natija = {}
    for k, v in list(r.items()):
        if k.startswith("_") or k in ("yolak", "oldinda"):
            continue
        try:
            json.dumps(v)
            natija[k] = v
        except (TypeError, ValueError):
            pass
    return natija


def suhbat_holati():
    """Bot chatida boshlangan ishlar (yuborilgan rasmlar, kutilayotgan chek) va tayyor natijalar."""
    tayyor = {i: _ochiq(r) for i, r in list(ISHLAR.items()) if r["holat"] in ("tayyor", "xato") and time.time() - r["vaqt"] < 86400}
    return {"men": MEN, "rasm": {str(k): v for k, v in BOT_RASM.items() if not v.get("ishda")}, "tolov": {str(k): v for k, v in BOT_TOLOV.items()},
            "tayyor": tayyor}


def suhbat_qosh(d):
    for k, v in (d.get("rasm") or {}).items():
        BOT_RASM.setdefault(int(k), v)
    for k, v in (d.get("tolov") or {}).items():
        BOT_TOLOV.setdefault(int(k), v)
    for k, v in (d.get("tayyor") or {}).items():
        ISHLAR.setdefault(k, v)


async def ichki_holat(request):
    """Yangi versiya ishga tushayotganda eskisidan so'raydi. Baza ham shu payt oxirgi marta saqlanadi."""
    if not ichki_togri(request):
        return web.Response(status=403)
    try:
        await asyncio.wait_for(zaxira_yubor(request.app["s"]), 6)
    except Exception:
        log.exception("Yangilanish oldidan zaxira")
    return web.json_response(suhbat_holati())


async def ichki_davom(request):
    """Eski versiya topshirgan tugamagan ishni qabul qilib, davom ettiradi."""
    if not ichki_togri(request):
        return web.Response(status=403)
    papka, meta, yollar = tempfile.mkdtemp(prefix="dv_"), None, {}
    try:
        reader = await request.multipart()
        async for part in reader:
            if part.name == "meta":
                meta = json.loads(await part.text())
                if meta.get("men") == MEN:                 # so'rov hali o'zimizga kelyapti — yangi versiya tayyor emas
                    shutil.rmtree(papka, ignore_errors=True)
                    return web.json_response({"ok": False, "ozim": True})
            elif part.name and part.name[:1] == "f" and part.name[1:].isdigit():
                yol = os.path.join(papka, f"{part.name}_" + re.sub(r"[^\w.-]", "_", os.path.basename(part.filename or "x"))[-60:])
                with open(yol, "wb") as f:
                    while chunk := await part.read_chunk(1 << 16):
                        f.write(chunk)
                yollar[int(part.name[1:])] = yol
        if meta and "holat" in meta:
            suhbat_qosh(meta["holat"])
            shutil.rmtree(papka, ignore_errors=True)
            return web.json_response({"ok": True})
        if not meta or len(yollar) != len(meta["fayllar"]):
            raise ValueError("fayllar to'liq kelmadi")
    except Exception:
        log.exception("Ishni qabul qilish")
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": False})
    ish = meta["ish"]
    if ish in ISHLAR:                                      # takror yuborildi
        shutil.rmtree(papka, ignore_errors=True)
        return web.json_response({"ok": True})
    ISHLAR[ish] = {**meta["rec"], "holat": "navbat", "vaqt": time.time(), "foiz": 2, "bosqich": "Bot yangilandi, montaj davom etmoqda"}
    asyncio.get_running_loop().create_task(davom_et(request.app, meta, [(x[0], yollar[i], x[1]) for i, x in enumerate(meta["fayllar"])], papka))
    return web.json_response({"ok": True})


async def davom_et(app, meta, fayllar, papka):
    ish, user, p = meta["ish"], meta["user"], meta["p"]
    def ol(v):
        return [(y, n) for t, y, n in fayllar if t == v]
    try:
        d = {"ish": ish, "tahlil": meta.get("tahlil"), "audio": next((y for y, _ in ol("tayyor_audio")), None)}
        if meta["tur"] == "ai":
            j = await ai_ish(app, user, p, papka, ol("ovoz"), [y for y, _ in ol("rasm")], davom=d)
        elif meta["tur"] == "ss":
            j = await ss_ish(app, user, p, papka, next((y for y, _ in ol("audio")), None), [y for y, _ in ol("rasm")], davom=d)
        else:
            f = [y for y, _ in ol("fayl")]
            davom_yoz(ish, "mj", user, p, [("fayl", x) for x in f])
            navbatga(app, user["id"], lambda: oddiy_ish(p["amal"], p["p"], f, papka, app, ish), papka, ish, "video" if p["amal"] == "format" else "audio")
            j = {"ok": True}
    except Exception:
        log.exception("Ishni davom ettirish")
        j = {"ok": False, "xato": "Montaj davom ettirilmadi. Qaytadan yuboring."}
    if j.get("ok"):
        log.info("Ish davom ettirildi: %s (%s)", ish, meta["tur"])
        return
    ISHLAR[ish].update(holat="xato", xato=j.get("xato", ""))
    await olmos_qaytar(app["s"], user["id"], ISHLAR[ish])
    await tg(app["s"], "sendMessage", chat_id=user["id"], text=f"❌ {j.get('xato')}")


async def ichki_yubor(app, meta, fayllar, tugash):
    """Yangi versiyaga yuboradi; u hali tayyor bo'lmasa, vaqt tugaguncha qayta urinadi. -> bo'ldimi"""
    while time.monotonic() < tugash - 1:
        ochiq = []
        try:
            form = FormData()
            form.add_field("meta", json.dumps({**meta, "men": MEN}, ensure_ascii=False), content_type="application/json")
            for i, yol in enumerate(fayllar):
                ochiq.append(open(yol, "rb"))
                form.add_field(f"f{i}", ochiq[-1], filename=os.path.basename(yol), content_type="application/octet-stream")
            async with app["s"].post(URL + "/ichki/davom", data=form, headers=ichki_sarlavha(),
                                     timeout=ClientTimeout(total=max(2, tugash - time.monotonic()))) as r:
                if r.status == 200 and (await r.json(content_type=None)).get("ok"):
                    return True
        except Exception as e:
            log.warning("Topshirish: %s %s", type(e).__name__, e)
        finally:
            for f in ochiq:
                f.close()
        await asyncio.sleep(1.5)
    return False


async def topshirish(app):
    """SIGTERM: tugamagan ishlar yangi versiyaga o'tkaziladi. Render 30 soniya beradi — 25 soniyada tugatamiz."""
    TUGAYAPTI["h"] = True
    tugash = time.monotonic() + 25
    ishlar = [(i, r) for i, r in list(ISHLAR.items()) if r["holat"] in ("navbat", "ishlanmoqda") and r.get("_davom")]
    log.info("Bot yangilanmoqda: %d ta tugamagan ish", len(ishlar))
    if not URL:
        return
    # tayyor fayli shu lahzada chatga ketayotganlar tugasin — ikki marta kelib qolmasin
    ketayotgan = [r["_ish"] for _, r in ishlar if r.get("_yuborilmoqda") and r.get("_ish")]
    qolgan = [(i, r) for i, r in ishlar if not r.get("_yuborilmoqda")]
    for _, r in qolgan:
        r["_topshir"] = True
        if r.get("_ish"):
            r["_ish"].cancel()
    qulf = asyncio.Semaphore(4)

    async def bir(ish, r):
        d = r["_davom"]
        fayllar = [(x[0], x[1], x[2] if len(x) > 2 else os.path.basename(x[1])) for x in d["fayllar"]]
        if r.get("_audio") and os.path.exists(r["_audio"]):
            fayllar.append(("tayyor_audio", r["_audio"], "audio.mp3"))
        meta = {"ish": ish, "tur": d["tur"], "user": d["user"], "p": d["p"], "rec": _ochiq(r), "tahlil": r.get("_tahlil"),
                "fayllar": [[t, n] for t, _, n in fayllar]}
        async with qulf:
            boldi = await ichki_yubor(app, meta, [y for _, y, _ in fayllar], tugash - 3)
        if not boldi:                                  # yangi versiya javob bermadi: hech bo'lmasa olmos qaytsin va odam bilsin
            r["_topshir"] = False
            r.update(holat="xato", xato="Bot yangilandi")
            await olmos_qaytar(app["s"], r["uid"], r)
            await tg(app["s"], "sendMessage", chat_id=r["uid"], text="🔄 Bot yangilanayotgani uchun montajingiz to'xtab qoldi. Iltimos, qaytadan yuboring.")
        return boldi

    async def kut():
        if ketayotgan:
            await asyncio.wait(ketayotgan, timeout=max(1, tugash - 4 - time.monotonic()))
        return await ichki_yubor(app, {"holat": suhbat_holati(), "fayllar": []}, [], tugash)
    natija = await asyncio.gather(*(bir(i, r) for i, r in qolgan), kut(), return_exceptions=True)
    n = sum(x is True for x in natija[:-1])
    if qolgan and ADMIN_IDS:
        try:
            await asyncio.wait_for(tg(app["s"], "sendMessage", chat_id=min(ADMIN_IDS), text=f"🔄 Bot yangilandi. {n} ta tugamagan montaj yangi versiyada davom etmoqda."
                                      + (f"\n⚠️ {len(qolgan) - n} tasi o'tmadi, olmosi qaytarildi." if n < len(qolgan) else "")), 3)
        except Exception:
            pass


async def eskidan_ol(app):
    """Ishga tushayotganda (manzil hali eski versiyada) chatda boshlangan suhbatlar va tayyor natijalarni olamiz."""
    if not URL:
        return
    try:
        async with app["s"].get(URL + "/ichki/holat", headers=ichki_sarlavha(), timeout=ClientTimeout(total=10)) as r:
            if r.status == 200:
                suhbat_qosh(await r.json(content_type=None))
    except Exception as e:
        log.info("Eski versiya javob bermadi: %s", type(e).__name__)


async def boshlash(app):
    app["s"] = ClientSession(timeout=ClientTimeout(total=60))
    await eskidan_ol(app)
    app["baza"] = await B.boshlash()
    try:
        await asyncio.wait_for(zaxira_tikla(app["s"]), 60)
    except Exception:
        log.exception("Zaxiradan tiklash")
    try:
        await sarf_tikla()
    except Exception:
        log.exception("AI sarfini tiklash")
    for a in ADMIN_IDS:
        try:
            await egasi_bazasi(a)
        except Exception:
            log.exception("Egasining qo'shiqlari")
    app["tavsif"] = asyncio.get_running_loop().create_task(tavsif_aylanma(app["s"]))
    app["zaxira"] = asyncio.get_running_loop().create_task(zaxira_aylanma(app["s"]))
    app["tozala"] = asyncio.get_running_loop().create_task(katta_tozala(app))
    app["kesh"] = asyncio.get_running_loop().create_task(kesh_aylanma(app))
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
             allowed_updates=["message", "callback_query"], drop_pending_updates=False)     # yangilanish paytida kelganlar yo'qolmaydi
    await tg(s, "setChatMenuButton",
             menu_button={"type": "web_app", "text": "Montajchi", "web_app": {"url": URL + "/"}})
    buyruqlar = [{"command": c, "description": d} for c, d in (
        ("start", "Montajchini ochish"), ("video", "Rasmlardan video montaj"), ("olmos", "💎 Olmos sotib olish"),
        ("hisob", "💎 Hisobim"), ("yuborildi", "Rasmlar yuborib bo'lindi"))]
    await tg(s, "setMyCommands", commands=buyruqlar)
    egasiga = [{"command": c, "description": d} for c, d in (
        ("ishlar", "👑 Hozir kimning montaji bo'lyapti"), ("statistika", "👑 Kunlik montajlar soni"), ("limit", "👑 AI limiti qoldig'i"),
        ("baza", "👑 Baza holati"), ("tafsilot", "👑 Oxirgi montajim tafsiloti"))]
    for a in ADMIN_IDS:                                # bu buyruqlar menyusi faqat bot egasining chatida ko'rinadi
        await tg(s, "setMyCommands", commands=egasiga + buyruqlar, scope={"type": "chat", "chat_id": a})
    await tg(s, "setMyDescription", description=(
        "🎬 Montajchi — videoni qirqish, MP3 ajratish, musiqa qo'shish, format (9:16) "
        "va audio montaj. Boshlash uchun START ni bosing."))
    await tg(s, "setMyShortDescription", short_description="Audio va videolarni tez montaj qiluvchi bot")
    log.info("✅ Montajchi tayyor: %s", URL)


async def tugatish(app):
    app["zaxira"].cancel()
    app["tavsif"].cancel()
    app["kesh"].cancel()
    try:
        await zaxira_yubor(app["s"])              # o'chishdan oldin oxirgi o'zgarishlar ham saqlansin
    except Exception:
        log.exception("Oxirgi zaxira")
    await app["s"].close()
    await B.tugatish()


def main():
    if not TOKEN:
        raise SystemExit("❗ BOT_TOKEN qo'yilmagan (Render → Environment).")
    log.info("ffmpeg: %s | AI: %s | Jamendo: %s", M.FFMPEG,
             " -> ".join([NUTQ_MODEL] + TAHLIL_MODELLAR) if GEMINI_KEY else "yo'q (pauza usuli)", "bor" if JAMENDO_ID else "yo'q")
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
    app.router.add_post("/api/sozlama", api_sozlama)
    app.router.add_post("/api/olmos", api_olmos)
    app.router.add_post("/api/tolov", api_tolov)
    app.router.add_post("/api/umumiy/ozgartir", api_umumiy_ozgartir)
    app.router.add_post("/api/muqova", api_muqova)
    app.router.add_post("/api/bot_rasmlar", api_bot_rasmlar)
    app.router.add_get("/yukla/{nom}", yukla_katta)
    app.router.add_get("/ichki/holat", ichki_holat)
    app.router.add_post("/ichki/davom", ichki_davom)
    app.on_startup.append(boshlash)
    app.on_shutdown.append(topshirish)
    app.on_cleanup.append(tugatish)
    log.info("Server %s-portda ishga tushmoqda…", PORT)
    web.run_app(app, host="0.0.0.0", port=PORT, print=None, shutdown_timeout=1)


if __name__ == "__main__":
    main()
