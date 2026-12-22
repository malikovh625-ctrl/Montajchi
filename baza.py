"""
Umumiy qo'shiqlar bazasi: bot egasi va foydalanuvchilar yuklagan qo'shiqlar.
DATABASE_URL (Neon Postgres) bo'lsa — doimiy saqlanadi; bo'lmasa — vaqtinchalik JSON fayl
(server qayta ishga tushganda yo'qolishi mumkin).
"""
import json
import logging
import os
import random
import time

log = logging.getLogger("montajchi.baza")
DB_URL = os.environ.get("DATABASE_URL", "").strip()
JSON_FAYL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qoshiqlar.json")
TOIFALAR = ["tugilgan", "ona", "dada", "dost", "amma", "amaki", "ayol", "erkak", "farzand", "aka", "uka", "boshqa"]

_pool = None
_json = None


async def boshlash():
    global _pool, _json
    if DB_URL:
        try:
            import asyncpg
            _pool = await asyncpg.create_pool(DB_URL, min_size=1, max_size=4, command_timeout=20)
            async with _pool.acquire() as c:
                await c.execute("""
                CREATE TABLE IF NOT EXISTS mj_qoshiqlar(
                    id SERIAL PRIMARY KEY, file_id TEXT UNIQUE NOT NULL, nom TEXT NOT NULL DEFAULT '',
                    ijrochi TEXT NOT NULL DEFAULT '', toifa TEXT NOT NULL DEFAULT 'boshqa',
                    davom INT NOT NULL DEFAULT 0, yuklagan BIGINT, vaqt TIMESTAMPTZ DEFAULT now());
                CREATE INDEX IF NOT EXISTS mj_qoshiqlar_toifa ON mj_qoshiqlar(toifa);""")
            log.info("Qo'shiqlar bazasi: Postgres ✔")
            return "postgres"
        except Exception:
            log.exception("Postgres ulanmadi — vaqtinchalik faylga o'tamiz")
            _pool = None
    try:
        with open(JSON_FAYL) as f:
            _json = json.load(f)
    except Exception:
        _json = []
    log.warning("Qo'shiqlar bazasi: vaqtinchalik fayl (DATABASE_URL qo'yilmagan)")
    return "json"


def _json_yoz():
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


async def toifadan(toifa, son=1):
    """Toifadan tasodifiy qo'shiq(lar)."""
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("SELECT file_id f, nom n, ijrochi i, toifa t, davom d FROM mj_qoshiqlar "
                                 "WHERE toifa=$1 ORDER BY random() LIMIT $2", _toifa(toifa), son)
        return [_yoz(r) for r in rows]
    l = [x for x in _json if x["t"] == toifa]
    random.shuffle(l)
    return [_yoz(x) for x in l[:son]]


async def izla(q, son=15):
    q = (q or "").strip()
    if not q:
        return []
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("""SELECT file_id f, nom n, ijrochi i, toifa t, davom d FROM mj_qoshiqlar
                                    WHERE (ijrochi || ' ' || nom) ILIKE $1 OR (nom || ' ' || ijrochi) ILIKE $1
                                    ORDER BY vaqt DESC LIMIT $2""", "%" + "%".join(q.split()) + "%", son)
        return [_yoz(r) for r in rows]
    sozlar = q.lower().split()
    l = [x for x in _json if all(s in (x["i"] + " " + x["n"]).lower() for s in sozlar)]
    return [_yoz(x) for x in l[-son:][::-1]]


async def statistika():
    if _pool:
        async with _pool.acquire() as c:
            rows = await c.fetch("SELECT toifa, count(*) n FROM mj_qoshiqlar GROUP BY toifa")
        return {r["toifa"]: r["n"] for r in rows}
    st = {}
    for x in _json:
        st[x["t"]] = st.get(x["t"], 0) + 1
    return st


async def tugatish():
    if _pool:
        await _pool.close()
