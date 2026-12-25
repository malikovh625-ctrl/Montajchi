"""
Botning umumiy (doimiy) bazasi: FAQAT bot egasi (ADMIN_IDS) yuklagan qo'shiqlar va fon musiqalar —
ular hamma foydalanuvchilar uchun. Foydalanuvchilar yuklaganlari esa faqat o'z profilida (Telegram CloudStorage).
DATABASE_URL (Neon Postgres) bo'lsa — doimiy saqlanadi; bo'lmasa — vaqtinchalik JSON fayl
(server qayta ishga tushganda yo'qolishi mumkin).
"""
import asyncio
import json
import logging
import os
import random
import time

log = logging.getLogger("montajchi.baza")


def _db_url(u):
    """Neon'dan nusxa olingan manzilni tozalaydi: psql '...' o'rami, qo'shtirnoq va asyncpg tushunmaydigan channel_binding."""
    import re
    m = re.search(r"postgres(?:ql)?://[^\s'\"]+", u or "")
    if not m:
        return (u or "").strip()
    u = re.sub(r"([?&])channel_binding=[^&]*&?", r"\1", m.group(0))
    return u.rstrip("?&")


DB_URL = _db_url(os.environ.get("DATABASE_URL", ""))
DB_XATO = ""              # Postgres ulanmagan bo'lsa — sababi (bot egasiga ko'rsatiladi)
JSON_FAYL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qoshiqlar.json")
# «ona_ogil» — onaga, o'g'li tomonidan (kimga_kimdan)
TOIFALAR = ["tugilgan", "ona_ogil", "ona_qiz", "dada_ogil", "dada_qiz", "ogil", "qiz", "aka_singil", "aka_uka", "opa_uka", "opa_singil",
            "uka_aka", "uka_opa", "singil_aka", "singil_opa", "amma", "xola", "amaki", "ayol", "erkak", "dost", "dugona",
            "ona", "dada", "aka", "opa", "uka", "singil", "farzand",      # eski toifalar: kim tomonidan ekani ajratilmagan qo'shiqlar
            "boshqa"]

_pool = None
_json = None
_fon = None
FON_FAYL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonlar.json")
ADMINLAR = set()          # server.py o'rnatadi; bo'sh bo'lsa — eski holat (filtrsiz)


def _admin_filtr(x):
    return not ADMINLAR or (x.get("u") in ADMINLAR)


async def boshlash():
    global _pool, _json, DB_XATO
    for urinish in range(4 if DB_URL else 0):        # Neon uxlab qolgan bo'lsa bir necha soniyada uyg'onadi
        try:
            import asyncpg
            _pool = await asyncpg.create_pool(DB_URL, min_size=0, max_size=4, command_timeout=20, timeout=20,
                                              statement_cache_size=0, max_inactive_connection_lifetime=60)
            async with _pool.acquire() as c:
                await c.execute("""
                CREATE TABLE IF NOT EXISTS mj_qoshiqlar(
                    id SERIAL PRIMARY KEY, file_id TEXT UNIQUE NOT NULL, nom TEXT NOT NULL DEFAULT '',
                    ijrochi TEXT NOT NULL DEFAULT '', toifa TEXT NOT NULL DEFAULT 'boshqa',
                    davom INT NOT NULL DEFAULT 0, yuklagan BIGINT, vaqt TIMESTAMPTZ DEFAULT now());
                CREATE INDEX IF NOT EXISTS mj_qoshiqlar_toifa ON mj_qoshiqlar(toifa);
                CREATE TABLE IF NOT EXISTS mj_sher_yashirin(kalit TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS mj_profil(uid BIGINT PRIMARY KEY, j TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS mj_tavsif(file_id TEXT PRIMARY KEY, t TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS mj_olmos(uid BIGINT PRIMARY KEY, balans INT NOT NULL DEFAULT 0);
                ALTER TABLE mj_olmos ADD COLUMN IF NOT EXISTS bepul_a INT NOT NULL DEFAULT 2;
                ALTER TABLE mj_olmos ADD COLUMN IF NOT EXISTS bepul_v INT NOT NULL DEFAULT 1;
                CREATE TABLE IF NOT EXISTS mj_tolovlar(
                    id SERIAL PRIMARY KEY, uid BIGINT NOT NULL, paket INT, olmos INT NOT NULL, narx INT,
                    holat TEXT NOT NULL DEFAULT 'kutilmoqda', chek TEXT, xabarlar JSONB DEFAULT '{}'::jsonb,
                    vaqt TIMESTAMPTZ DEFAULT now(), hal TIMESTAMPTZ);
                CREATE TABLE IF NOT EXISTS mj_fonlar(
                    id SERIAL PRIMARY KEY, file_id TEXT UNIQUE NOT NULL, nom TEXT NOT NULL DEFAULT '',
                    kayfiyat TEXT NOT NULL DEFAULT '', davom INT NOT NULL DEFAULT 0, yuklagan BIGINT,
                    vaqt TIMESTAMPTZ DEFAULT now());""")
            DB_XATO = ""
            log.info("Qo'shiqlar bazasi: Postgres ✔")
            return "postgres"
        except Exception as e:
            log.exception("Postgres ulanmadi (%d-urinish)", urinish + 1)
            DB_XATO = f"{type(e).__name__}: {str(e)[:150]}"
            _pool = None
            await asyncio.sleep(3)
    try:
        with open(JSON_FAYL) as f:
            _json = json.load(f)
    except Exception:
        _json = []
    try:
        with open(FON_FAYL) as f:
            globals()["_fon"] = json.load(f)
    except Exception:
        globals()["_fon"] = []
    log.warning("Qo'shiqlar bazasi: vaqtinchalik fayl (DATABASE_URL qo'yilmagan)")
    return "json"


OZGARISH = 0              # har o'zgarishda oshadi — server.py shunga qarab Telegram'dagi zaxirani yangilaydi


def _ozgardi():
    global OZGARISH
    OZGARISH += 1


def postgresmi():
    return _pool is not None


async def zaxira_ol():
    """Vaqtinchalik fayldagi butun baza (Postgres bo'lmaganda) — bitta lug'at."""
    return {"v": 1, "vaqt": time.time(), "qoshiqlar": _json or [], "fonlar": _fon or [], "olmos": _ol_yukla(),
            "sher": await sher_yashirin(), "tavsif": _tv_yukla(), "profil": _pr_yukla()}


async def zaxira_tikla(d, qoshib=False):
    """Zaxiradan tiklash. Baza bo'sh bo'lmasa tegilmaydi; qoshib=True — yetishmaganlari qo'shiladi. -> tiklandimi"""
    global _json, _fon, _ol
    ol = d.get("olmos") or {}
    if _pool:
        return await _pg_tikla(d, ol)
    o = _ol_yukla()
    if (_json or _fon or o["balans"] or o["tolovlar"] or o.get("bepul")) and not qoshib:
        return False
    for bor, yangi in ((_json, d.get("qoshiqlar") or []), (_fon, d.get("fonlar") or [])):
        f = {x["f"] for x in bor}
        bor[:0] = [x for x in yangi if x.get("f") and x["f"] not in f]
    for k in ("balans", "bepul"):
        o[k] = {**(ol.get(k) or {}), **(o.get(k) or {})}
    idlar = {t["id"] for t in o["tolovlar"]}
    o["tolovlar"] = [t for t in ol.get("tolovlar") or [] if t["id"] not in idlar] + o["tolovlar"]
    if d.get("sher"):
        await sher_yashir(d["sher"])
    for f, m in (d.get("tavsif") or {}).items():
        _tv_yukla().setdefault(f, m)
    for u, x in (d.get("profil") or {}).items():
        _pr_yukla().setdefault(u, x)
    _json_yoz(); _fon_yoz(); _ol_yoz()
    return True


async def _pg_tikla(d, ol):
    """Postgres endi ulangan va hali bo'm-bo'sh bo'lsa — zaxiradagi hamma narsa unga ko'chiriladi."""
    from datetime import datetime, timezone

    def v(x):
        return datetime.fromtimestamp(x or time.time(), timezone.utc)
    async with _pool.acquire() as c:
        async with c.transaction():
            if await c.fetchval("SELECT (SELECT count(*) FROM mj_qoshiqlar)+(SELECT count(*) FROM mj_fonlar)"
                                "+(SELECT count(*) FROM mj_olmos)+(SELECT count(*) FROM mj_tolovlar)"):
                return False
            for x in d.get("qoshiqlar") or []:
                await c.execute("INSERT INTO mj_qoshiqlar(file_id, nom, ijrochi, toifa, davom, yuklagan, vaqt) "
                                "VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING",
                                x["f"], x.get("n", ""), x.get("i", ""), _toifa(x.get("t")), int(x.get("d") or 0), x.get("u"), v(x.get("v")))
            for x in d.get("fonlar") or []:
                await c.execute("INSERT INTO mj_fonlar(file_id, nom, kayfiyat, davom, yuklagan, vaqt) "
                                "VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING",
                                x["f"], x.get("n", ""), x.get("k", ""), int(x.get("d") or 0), x.get("u"), v(x.get("v")))
            bal, bep = ol.get("balans") or {}, ol.get("bepul") or {}
            for u in set(bal) | set(bep):
                b = bep.get(u) or BEPUL
                await c.execute("INSERT INTO mj_olmos(uid, balans, bepul_a, bepul_v) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING",
                                int(u), int(bal.get(u, 0)), int(b["audio"]), int(b["video"]))
            for t in ol.get("tolovlar") or []:
                await c.execute("INSERT INTO mj_tolovlar(id, uid, paket, olmos, narx, holat, chek, xabarlar, vaqt) "
                                "VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9) ON CONFLICT DO NOTHING",
                                t["id"], t["uid"], t.get("paket"), t["olmos"], t.get("narx"), t["holat"], t.get("chek"),
                                json.dumps(t.get("xabarlar") or {}), v(t.get("vaqt")))
            if ol.get("tolovlar"):
                await c.execute("SELECT setval(pg_get_serial_sequence('mj_tolovlar','id'), (SELECT max(id) FROM mj_tolovlar))")
            for k in d.get("sher") or []:
                await c.execute("INSERT INTO mj_sher_yashirin(kalit) VALUES($1) ON CONFLICT DO NOTHING", k)
            for f, m in (d.get("tavsif") or {}).items():
                await c.execute("INSERT INTO mj_tavsif(file_id, t) VALUES($1,$2) ON CONFLICT DO NOTHING", f, m)
            for u, x in (d.get("profil") or {}).items():
                await c.execute("INSERT INTO mj_profil(uid, j) VALUES($1,$2) ON CONFLICT DO NOTHING", int(u), json.dumps(x, ensure_ascii=False))
    return True


def _json_yoz():
    _ozgardi()
    try:
        with open(JSON_FAYL, "w") as f:
            json.dump(_json, f, ensure_ascii=False)
    except Exception:
        log.exception("JSON yozilmadi")


def _toifa(t):
    return t if t in TOIFALAR else "boshqa"


async def qosh(file_id, nom="", ijrochi="", toifa="boshqa", davom=0, yuklagan=None):
    toifa = _toifa(toifa)
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("""INSERT INTO mj_qoshiqlar(file_id, nom, ijrochi, toifa, davom, yuklagan)
                               VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(file_id) DO UPDATE
                               SET nom=EXCLUDED.nom, ijrochi=EXCLUDED.ijrochi,
                                   toifa=CASE WHEN EXCLUDED.toifa='boshqa' THEN mj_qoshiqlar.toifa ELSE EXCLUDED.toifa END""",
                            file_id, nom[:120], ijrochi[:120], toifa, int(davom or 0), yuklagan)
        return
    for x in _json:
        if x["f"] == file_id:
            x.update(n=nom or x["n"], i=ijrochi or x["i"], t=toifa if toifa != "boshqa" else x["t"])
            break
    else:
        _json.append({"f": file_id, "n": nom[:120], "i": ijrochi[:120], "t": toifa, "d": int(davom or 0),
                      "u": yuklagan, "v": time.time()})
    _json_yoz()


async def toifa_qoy(file_id, toifa):
    toifa = _toifa(toifa)
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("UPDATE mj_qoshiqlar SET toifa=$2 WHERE file_id=$1", file_id, toifa)
        return
    for x in _json:
        if x["f"] == file_id:
            x["t"] = toifa
    _json_yoz()


def _yoz(r):
    return {"f": r["f"], "nom": r["n"], "ijrochi": r["i"], "toifa": r["t"], "d": r["d"]}


# ---------- Qo'shiqlar tavsifi: AI har bir qo'shiqni bir marta tinglab, nima haqida ekanini yozib qo'yadi ----------
TAVSIF_FAYL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tavsif.json")
_tv = None


def _tv_yukla():
    global _tv
    if _tv is None:
        try:
            with open(TAVSIF_FAYL) as f:
                _tv = json.load(f)
        except Exception:
            _tv = {}
    return _tv


async def tavsif_qoy(file_id, matn):
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("INSERT INTO mj_tavsif(file_id, t) VALUES($1,$2) ON CONFLICT(file_id) DO UPDATE SET t=EXCLUDED.t", file_id, matn)
        return
    _tv_yukla()[file_id] = matn
    try:
        with open(TAVSIF_FAYL, "w") as f:
            json.dump(_tv, f, ensure_ascii=False)
    except Exception:
        log.exception("Tavsif yozilmadi")
    _ozgardi()


# ---------- Foydalanuvchi sozlamalari (avto matn, musiqalari) — bot chatidan montaj qilganda kerak ----------
PROFIL_FAYL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profil.json")
_pr = None


def _pr_yukla():
    global _pr
    if _pr is None:
        try:
            with open(PROFIL_FAYL) as f:
                _pr = json.load(f)
        except Exception:
            _pr = {}
    return _pr


async def profil_qoy(uid, d):
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("INSERT INTO mj_profil(uid, j) VALUES($1,$2) ON CONFLICT(uid) DO UPDATE SET j=EXCLUDED.j", int(uid), json.dumps(d, ensure_ascii=False))
        return
    if _pr_yukla().get(str(uid)) == d:
        return
    _pr[str(uid)] = d
    try:
        with open(PROFIL_FAYL, "w") as f:
            json.dump(_pr, f, ensure_ascii=False)
    except Exception:
        log.exception("Profil yozilmadi")
    _ozgardi()


async def profil_ol(uid):
    try:
        if _pool:
            async with _pool.acquire() as c:
                x = await c.fetchval("SELECT j FROM mj_profil WHERE uid=$1", int(uid))
            return json.loads(x) if x else {}
        return dict(_pr_yukla().get(str(uid)) or {})
    except Exception:
        log.exception("Profil o'qilmadi")
        return {}


async def tavsiflar():
    """{file_id: tavsif}"""
    if _pool:
        async with _pool.acquire() as c:
            return {r["file_id"]: r["t"] for r in await c.fetch("SELECT file_id, t FROM mj_tavsif")}
    return dict(_tv_yukla())


async def toifadan(toifa, son=1):
    """Toifadan tasodifiy qo'shiq(lar)."""
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("SELECT file_id f, nom n, ijrochi i, toifa t, davom d FROM mj_qoshiqlar "
                                 "WHERE toifa=$1 AND ($3::bigint[] IS NULL OR yuklagan = ANY($3)) ORDER BY random() LIMIT $2",
                                 _toifa(toifa), son, _adm())
        return [_yoz(r) for r in rows]
    l = [x for x in _json if x["t"] == toifa and _admin_filtr(x)]
    random.shuffle(l)
    return [_yoz(x) for x in l[:son]]


KIRILL = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяўқғҳ",
                  ["a", "b", "v", "g", "d", "e", "yo", "j", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u",
                   "f", "x", "ts", "ch", "sh", "sh", "", "i", "", "e", "yu", "ya", "o", "q", "g", "h"]))


def normal(matn):
    """Qidiruv uchun: kichik harf, kirill -> lotin, tutuq belgilari va belgilar olib tashlanadi."""
    import re
    m = "".join(KIRILL.get(ch, ch) for ch in (matn or "").lower())
    m = re.sub(r"[ʻʼ’‘`'´]", "", m)
    m = re.sub(r"[^a-z0-9 ]+", " ", m)
    return " ".join(m.split())


def _mos(soz, tokenlar, matn):
    import difflib
    if soz in matn:
        return 1.0
    eng = max((difflib.SequenceMatcher(None, soz, t).ratio() for t in tokenlar), default=0)
    return eng if eng >= 0.78 else 0


async def izla(q, son=15):
    """Qo'shiqchi yoki nom bo'yicha 'aqlli' qidiruv: kirill/lotin, tutuq belgilari va kichik xatolarni kechiradi."""
    sozlar = [s for s in normal(q).split() if len(s) >= 2]
    if not sozlar:
        return []
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("SELECT file_id f, nom n, ijrochi i, toifa t, davom d FROM mj_qoshiqlar "
                                 "WHERE ($1::bigint[] IS NULL OR yuklagan = ANY($1)) ORDER BY vaqt DESC LIMIT 20000", _adm())
        hammasi = [dict(r) for r in rows]
    else:
        hammasi = [x for x in reversed(_json) if _admin_filtr(x)]
    baho = []
    for x in hammasi:
        matn = normal(f"{x['i']} {x['n']}")
        tok = matn.split()
        b = [_mos(s, tok, matn) for s in sozlar]
        if all(b):
            baho.append((sum(b) / len(b), x))
        elif len(sozlar) > 1 and sum(1 for v in b if v) >= max(1, len(sozlar) - 1):
            baho.append((sum(b) / len(b) * 0.7, x))
    baho.sort(key=lambda z: -z[0])
    return [_yoz(x) for _, x in baho[:son]]


async def soni():
    if _pool:
        async with _pool.acquire() as c:
            return await c.fetchval("SELECT count(*) FROM mj_qoshiqlar WHERE ($1::bigint[] IS NULL OR yuklagan = ANY($1))", _adm())
    return len([x for x in _json if _admin_filtr(x)])


async def statistika():
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("SELECT toifa, count(*) n FROM mj_qoshiqlar GROUP BY toifa")
        return {r["toifa"]: r["n"] for r in rows}
    st = {}
    for x in _json:
        st[x["t"]] = st.get(x["t"], 0) + 1
    return st


def _adm():
    return sorted(ADMINLAR) if ADMINLAR else None


async def qoshiq_royxat(son=500):
    """Bot egasining qo'shiqlari (umumiy ro'yxat)."""
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("SELECT file_id f, nom n, ijrochi i, toifa t, davom d FROM mj_qoshiqlar "
                                 "WHERE ($2::bigint[] IS NULL OR yuklagan = ANY($2)) ORDER BY vaqt DESC LIMIT $1", son, _adm())
        return [_yoz(r) for r in rows]
    return [_yoz(x) for x in list(reversed(_json)) if _admin_filtr(x)][:son]


async def qoshiq_ochir(file_id):
    global _json
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("DELETE FROM mj_qoshiqlar WHERE file_id=$1", file_id)
        return
    _json = [x for x in _json if x["f"] != file_id]
    _json_yoz()


# ---------- Umumiy fon musiqalar (bot egasi yuklaydi, hamma ishlatadi) ----------
def _fon_yoz():
    _ozgardi()
    try:
        with open(FON_FAYL, "w") as f:
            json.dump(_fon, f, ensure_ascii=False)
    except Exception:
        log.exception("Fon JSON yozilmadi")


async def fon_qosh(file_id, nom="", kayfiyat="", davom=0, yuklagan=None):
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("""INSERT INTO mj_fonlar(file_id, nom, kayfiyat, davom, yuklagan) VALUES($1,$2,$3,$4,$5)
                               ON CONFLICT(file_id) DO UPDATE SET nom=EXCLUDED.nom,
                               kayfiyat=CASE WHEN EXCLUDED.kayfiyat='' THEN mj_fonlar.kayfiyat ELSE EXCLUDED.kayfiyat END""",
                            file_id, nom[:120], kayfiyat or "", int(davom or 0), yuklagan)
        return
    for x in _fon:
        if x["f"] == file_id:
            x.update(n=nom or x["n"], k=kayfiyat or x.get("k", ""))
            break
    else:
        _fon.append({"f": file_id, "n": nom[:120], "k": kayfiyat or "", "d": int(davom or 0), "u": yuklagan, "v": time.time()})
    _fon_yoz()


async def fon_royxat():
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("SELECT file_id f, nom n, kayfiyat k, davom d FROM mj_fonlar ORDER BY vaqt DESC LIMIT 1000")
        return [dict(r) for r in rows]
    return [{"f": x["f"], "n": x["n"], "k": x.get("k", ""), "d": x.get("d", 0)} for x in reversed(_fon)]


async def fon_kayfiyat(file_id, kayfiyat):
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("UPDATE mj_fonlar SET kayfiyat=$2 WHERE file_id=$1", file_id, kayfiyat)
        return
    for x in _fon:
        if x["f"] == file_id:
            x["k"] = kayfiyat
    _fon_yoz()


async def fon_ochir(file_id):
    global _fon
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("DELETE FROM mj_fonlar WHERE file_id=$1", file_id)
        return
    _fon = [x for x in _fon if x["f"] != file_id]
    _fon_yoz()


# ---------- 📜 Bot egasi o'chirgan tayyor she'rlar ----------
SHER_FAYL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sher_yashirin.json")


async def sher_yashirin():
    if _pool:
        async with _pool.acquire() as c:
            return [r["kalit"] for r in await c.fetch("SELECT kalit FROM mj_sher_yashirin")]
    try:
        with open(SHER_FAYL) as f:
            return json.load(f)
    except Exception:
        return []


async def sher_yashir(kalitlar, ochir=True):
    if _pool:
        async with _pool.acquire() as c:
            if ochir:
                await c.executemany("INSERT INTO mj_sher_yashirin(kalit) VALUES($1) ON CONFLICT DO NOTHING", [(k,) for k in kalitlar])
            else:
                await c.execute("DELETE FROM mj_sher_yashirin WHERE kalit = ANY($1::text[])", kalitlar)
        return
    bor = set(await sher_yashirin())
    bor = bor | set(kalitlar) if ochir else bor - set(kalitlar)
    with open(SHER_FAYL, "w") as f:
        json.dump(sorted(bor), f, ensure_ascii=False)
    _ozgardi()


# ---------- 💎 Olmoslar: balans va to'lovlar ----------
OLMOS_FAYL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "olmos.json")
_ol = None


def _ol_yukla():
    global _ol
    if _ol is None:
        try:
            with open(OLMOS_FAYL) as f:
                _ol = json.load(f)
        except Exception:
            _ol = {"balans": {}, "tolovlar": []}
    return _ol


def _ol_yoz():
    _ozgardi()
    try:
        with open(OLMOS_FAYL, "w") as f:
            json.dump(_ol, f, ensure_ascii=False)
    except Exception:
        log.exception("Olmos JSON yozilmadi")


async def balans(uid):
    if _pool:
        async with _pool.acquire() as c:
            return int(await c.fetchval("SELECT balans FROM mj_olmos WHERE uid=$1", int(uid)) or 0)
    return int(_ol_yukla()["balans"].get(str(uid), 0))


async def balans_qosh(uid, n):
    """Balansga n olmos qo'shadi (manfiy bo'lsa — ayiradi, 0 dan pastga tushmaydi) -> yangi balans."""
    if _pool:
        async with _pool.acquire() as c:
            return int(await c.fetchval(
                "INSERT INTO mj_olmos(uid, balans) VALUES($1, GREATEST($2, 0)) "
                "ON CONFLICT(uid) DO UPDATE SET balans=GREATEST(mj_olmos.balans + $2, 0) RETURNING balans", int(uid), int(n)))
    d = _ol_yukla()["balans"]
    d[str(uid)] = max(0, int(d.get(str(uid), 0)) + int(n))
    _ol_yoz()
    return d[str(uid)]


BEPUL = {"audio": 2, "video": 1}      # har bir profilga bepul montajlar


async def bepul(uid):
    """Qolgan bepul montajlar -> {"audio": n, "video": m}."""
    if _pool:
        async with _pool.acquire() as c:
            r = await c.fetchrow("SELECT bepul_a, bepul_v FROM mj_olmos WHERE uid=$1", int(uid))
        return {"audio": r["bepul_a"], "video": r["bepul_v"]} if r else dict(BEPUL)
    b = _ol_yukla().setdefault("bepul", {}).get(str(uid))
    return dict(b) if b else dict(BEPUL)


async def bepul_ishlat(uid, tur, n=1):
    """Bepul montajdan foydalanadi (n=-1 — qaytaradi). Muvaffaqiyatli bo'lsa True."""
    ust = "bepul_a" if tur == "audio" else "bepul_v"
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("INSERT INTO mj_olmos(uid) VALUES($1) ON CONFLICT(uid) DO NOTHING", int(uid))
            v = await c.fetchval(f"UPDATE mj_olmos SET {ust}={ust}-$2 WHERE uid=$1 AND {ust}-$2 >= 0 "
                                 f"AND {ust}-$2 <= $3 RETURNING {ust}", int(uid), n, BEPUL[tur])
            return v is not None
    d = _ol_yukla().setdefault("bepul", {})
    b = d.setdefault(str(uid), dict(BEPUL))
    if not (0 <= b[tur] - n <= BEPUL[tur]):
        return False
    b[tur] -= n
    _ol_yoz()
    return True


async def balans_yech(uid, n):
    """Yetarli bo'lsa n olmosni yechadi -> yangi balans; yetmasa None (hech narsa yechilmaydi)."""
    if _pool:
        async with _pool.acquire() as c:
            v = await c.fetchval("UPDATE mj_olmos SET balans=balans-$2 WHERE uid=$1 AND balans>=$2 RETURNING balans",
                                 int(uid), int(n))
            return None if v is None else int(v)
    d = _ol_yukla()["balans"]
    b = int(d.get(str(uid), 0))
    if b < n:
        return None
    d[str(uid)] = b - n
    _ol_yoz()
    return d[str(uid)]


async def tolov_qosh(uid, paket, olmos, narx, chek):
    if _pool:
        async with _pool.acquire() as c:
            return int(await c.fetchval("INSERT INTO mj_tolovlar(uid, paket, olmos, narx, chek) VALUES($1,$2,$3,$4,$5) RETURNING id",
                                        int(uid), paket, olmos, narx, chek))
    d = _ol_yukla()
    i = max([t["id"] for t in d["tolovlar"]] or [0]) + 1
    d["tolovlar"].append({"id": i, "uid": int(uid), "paket": paket, "olmos": olmos, "narx": narx, "chek": chek,
                          "holat": "kutilmoqda", "xabarlar": {}, "vaqt": time.time()})
    _ol_yoz()
    return i


async def tolov_xabar(tid, xabarlar):
    """To'lovga bog'liq Telegram xabarlari (admin xabarlari, foydalanuvchining kutish xabari)."""
    if _pool:
        async with _pool.acquire() as c:
            await c.execute("UPDATE mj_tolovlar SET xabarlar = xabarlar || $2::jsonb WHERE id=$1", int(tid), json.dumps(xabarlar))
        return
    for t in _ol_yukla()["tolovlar"]:
        if t["id"] == int(tid):
            t["xabarlar"].update(xabarlar)
    _ol_yoz()


def _tl(r):
    r = dict(r)
    if isinstance(r.get("xabarlar"), str):
        r["xabarlar"] = json.loads(r["xabarlar"] or "{}")
    for k in ("vaqt", "hal"):
        if hasattr(r.get(k), "timestamp"):
            r[k] = r[k].timestamp()
    return r


async def tolov_ol(tid):
    if _pool:
        async with _pool.acquire() as c:
            r = await c.fetchrow("SELECT * FROM mj_tolovlar WHERE id=$1", int(tid))
        return _tl(r) if r else None
    return next((dict(t) for t in _ol_yukla()["tolovlar"] if t["id"] == int(tid)), None)


async def tolov_hal(tid, holat):
    """Kutilayotgan to'lovni 'qabul' yoki 'rad' qiladi. Faqat BIR marta ishlaydi: qaytadan bosilsa None.
    Qabul bo'lsa olmoslar balansga qo'shiladi. -> (to'lov, yangi balans)"""
    if _pool:
        async with _pool.acquire() as c:
            async with c.transaction():
                r = await c.fetchrow("UPDATE mj_tolovlar SET holat=$2, hal=now() WHERE id=$1 AND holat='kutilmoqda' RETURNING *",
                                     int(tid), holat)
                if not r:
                    return None, None
                b = None
                if holat == "qabul":
                    b = int(await c.fetchval(
                        "INSERT INTO mj_olmos(uid, balans) VALUES($1,$2) ON CONFLICT(uid) DO UPDATE "
                        "SET balans=mj_olmos.balans+$2 RETURNING balans", r["uid"], r["olmos"]))
                return _tl(r), b
    for t in _ol_yukla()["tolovlar"]:
        if t["id"] == int(tid):
            if t["holat"] != "kutilmoqda":
                return None, None
            t["holat"], t["hal"] = holat, time.time()
            _ol_yoz()
            b = await balans_qosh(t["uid"], t["olmos"]) if holat == "qabul" else None
            return dict(t), b
    return None, None


async def tolovlar(uid, son=5):
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("SELECT * FROM mj_tolovlar WHERE uid=$1 ORDER BY id DESC LIMIT $2", int(uid), son)
        return [_tl(r) for r in rows]
    return [dict(t) for t in reversed(_ol_yukla()["tolovlar"]) if t["uid"] == int(uid)][:son]


async def tugatish():
    if _pool:
        await _pool.close()
