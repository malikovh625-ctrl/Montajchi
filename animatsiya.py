"""
Kartochkali slaydshou (namunadagidek): chiroyli animatsion fon ustida rasm "kartochka"
(ramka + soya) bo'lib uchib kiradi, sekin kattalashib turadi, keyin aylanib uchib chiqadi.
Fon: gradient + bokeh nurlar + yaltiroq zarralar (har xil mavzular).
Kadrlar Python'da (numpy + OpenCV) chiziladi va to'g'ridan-to'g'ri ffmpeg'ga uzatiladi.
"""
import math
import os
import random
import subprocess

import cv2
import numpy as np

# Ranglar BGR. fon: (yuqori, past) gradient, nur: bokeh ranglari, zarra: yaltiroq ranglari, ramka: kartochka ramkalari
MAVZULAR = {
    "oltin":  {"nom": "✨ Oltin kecha",   "fon": ((20, 32, 58), (8, 12, 22)),   "nur": [(60, 170, 255), (90, 200, 255), (40, 120, 220)],
               "zarra": [(80, 215, 255), (150, 235, 255), (255, 255, 255)], "ramka": [(255, 255, 255), (120, 205, 245), (230, 220, 200)]},
    "pushti": {"nom": "🌸 Pushti bayram", "fon": ((120, 40, 150), (60, 18, 70)),  "nur": [(200, 140, 255), (255, 170, 230), (180, 90, 255)],
               "zarra": [(230, 200, 255), (255, 255, 255), (200, 160, 255)], "ramka": [(255, 255, 255), (220, 190, 255), (255, 230, 245)]},
    "tun":    {"nom": "🌙 Tungi osmon",   "fon": ((70, 30, 20), (25, 10, 8)),     "nur": [(255, 180, 120), (255, 140, 160), (230, 200, 140)],
               "zarra": [(255, 255, 255), (255, 230, 200), (180, 230, 255)], "ramka": [(120, 205, 245), (255, 255, 255), (255, 220, 180)]},
    "moviy":  {"nom": "💎 Moviy orzu",    "fon": ((140, 90, 20), (60, 30, 10)),   "nur": [(255, 220, 90), (255, 255, 160), (230, 180, 60)],
               "zarra": [(255, 255, 255), (255, 240, 180), (230, 255, 255)], "ramka": [(255, 255, 255), (230, 210, 60), (255, 240, 200)]},
    "qizil":  {"nom": "🌹 Qizil gul",     "fon": ((40, 20, 110), (14, 6, 40)),    "nur": [(80, 80, 255), (90, 160, 255), (120, 110, 240)],
               "zarra": [(110, 215, 255), (200, 230, 255), (255, 255, 255)], "ramka": [(120, 205, 245), (255, 255, 255), (200, 220, 255)]},
    "yashil": {"nom": "🌿 Yashil bahor",  "fon": ((70, 110, 30), (25, 45, 10)),   "nur": [(140, 230, 200), (120, 220, 255), (160, 255, 220)],
               "zarra": [(200, 255, 230), (255, 255, 255), (130, 230, 255)], "ramka": [(255, 255, 255), (170, 235, 210), (140, 215, 255)]},
}
MAVZU_TARTIB = list(MAVZULAR)


# ---------------------------------------------------------------- fon
def fon_yasash(mavzu, W, H, seed=0):
    m = MAVZULAR[mavzu]
    rnd = np.random.default_rng(seed)
    yuq, past = np.array(m["fon"][0], np.float32), np.array(m["fon"][1], np.float32)
    k = np.linspace(0, 1, H, dtype=np.float32)[:, None, None]
    img = np.repeat((yuq * (1 - k) + past * k), W, axis=1)
    # markazdan yumshoq nur
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    r = np.sqrt(((xx - W * 0.5) / W) ** 2 + ((yy - H * 0.42) / H) ** 2)
    img += (np.clip(1 - r * 1.9, 0, 1) ** 2)[..., None] * (np.array(m["nur"][0], np.float32) * 0.22)
    # bokeh: yumshoq, xira doiralar
    qatlam = np.zeros((H, W, 3), np.float32)
    for _ in range(int(W * H / 14000)):
        x, y = int(rnd.uniform(0, W)), int(rnd.uniform(0, H))
        rad = int(rnd.uniform(0.02, 0.09) * min(W, H))
        rang = np.array(m["nur"][int(rnd.integers(len(m["nur"])))], np.float32) * rnd.uniform(0.18, 0.55)
        cv2.circle(qatlam, (x, y), rad, rang.tolist(), -1, cv2.LINE_AA)
    qatlam = cv2.GaussianBlur(qatlam, (0, 0), min(W, H) * 0.012)
    img = img + qatlam * 0.8
    # mayda tekstura va chetlarni qorong'ilashtirish
    img += rnd.normal(0, 2.2, (H, W, 1)).astype(np.float32)
    vin = np.clip(1.15 - r * 0.9, 0.35, 1)[..., None]
    return np.clip(img * vin, 0, 255).astype(np.uint8)


# ---------------------------------------------------------------- zarralar
def _sprite(o, rang, yulduz):
    s = o * 6 + 1
    a = np.zeros((s, s), np.float32)
    c = s // 2
    cv2.circle(a, (c, c), max(1, o // 2), 1.0, -1, cv2.LINE_AA)
    a = cv2.GaussianBlur(a, (0, 0), max(0.8, o * 0.55))
    if yulduz:                                  # 4 nurli yulduzcha
        cv2.line(a, (c - o * 3 + 1, c), (c + o * 3 - 1, c), 0.9, 1, cv2.LINE_AA)
        cv2.line(a, (c, c - o * 3 + 1), (c, c + o * 3 - 1), 0.9, 1, cv2.LINE_AA)
        a = cv2.GaussianBlur(a, (3, 3), 0.6)
    a = a / max(a.max(), 1e-6)
    return (a[..., None] * np.array(rang, np.float32)[None, None, :])


class Zarralar:
    def __init__(self, mavzu, W, H, son, oldi, seed):
        rnd = random.Random(seed)
        m = MAVZULAR[mavzu]
        self.W, self.H, self.p = W, H, []
        olcham = [1, 2, 2, 3, 4] if oldi else [3, 5, 7]
        self.spr = {}
        for _ in range(son):
            o = rnd.choice(olcham)
            rang = rnd.choice(m["zarra"])
            yulduz = oldi and o >= 2 and rnd.random() < 0.5
            key = (o, rang, yulduz)
            if key not in self.spr:
                self.spr[key] = _sprite(o, rang, yulduz)
            self.p.append(dict(x=rnd.uniform(0, W), y=rnd.uniform(0, H), v=rnd.uniform(18, 70) * (1 if oldi else 0.4),
                               sw=rnd.uniform(6, 26), sf=rnd.uniform(0.2, 0.7), tf=rnd.uniform(0.6, 2.2),
                               ph=rnd.uniform(0, 6.28), k=key, kuch=rnd.uniform(0.65, 1.0) * (1 if oldi else 0.5)))

    def chiz(self, img, t):
        W, H = self.W, self.H
        for p in self.p:
            spr = self.spr[p["k"]]
            s = spr.shape[0]
            y = (p["y"] + p["v"] * t) % (H + 2 * s) - s
            x = (p["x"] + p["sw"] * math.sin(p["sf"] * t + p["ph"])) % (W + 2 * s) - s
            yorq = p["kuch"] * (0.35 + 0.65 * (0.5 + 0.5 * math.sin(p["tf"] * t * 6.28 + p["ph"])))
            x0, y0 = int(x), int(y)
            x1, y1 = max(0, x0), max(0, y0)
            x2, y2 = min(W, x0 + s), min(H, y0 + s)
            if x2 <= x1 or y2 <= y1:
                continue
            roi = img[y1:y2, x1:x2]
            add = spr[y1 - y0:y2 - y0, x1 - x0:x2 - x0] * yorq
            np.minimum(roi.astype(np.float32) + add, 255, out=add)
            img[y1:y2, x1:x2] = add.astype(np.uint8)


# ---------------------------------------------------------------- kartochka
def kartochka(rasm_bgr, box_w, box_h, ramka_rang, ramka=None):
    """Rasm + ramka + soya -> BGRA (premultiplied emas), markazi (cx, cy)."""
    h, w = rasm_bgr.shape[:2]
    ramka = ramka or max(8, int(min(box_w, box_h) * 0.022))
    k = min((box_w - 2 * ramka) / w, (box_h - 2 * ramka) / h)
    rw, rh = max(2, int(w * k)), max(2, int(h * k))
    r = cv2.resize(rasm_bgr, (rw, rh), interpolation=cv2.INTER_AREA)
    cw, ch = rw + 2 * ramka, rh + 2 * ramka
    pad = int(max(cw, ch) * 0.07)
    W2, H2 = cw + 2 * pad, ch + 2 * pad
    out = np.zeros((H2, W2, 4), np.float32)
    # soya
    soya = np.zeros((H2, W2), np.float32)
    dx, dy = int(pad * 0.25), int(pad * 0.45)
    soya[pad + dy:pad + dy + ch, pad + dx:pad + dx + cw] = 1
    soya = cv2.GaussianBlur(soya, (0, 0), pad * 0.4) * 0.6
    out[..., 3] = soya
    # ramka va rasm
    out[pad:pad + ch, pad:pad + cw, :3] = ramka_rang
    out[pad:pad + ch, pad:pad + cw, 3] = 1
    out[pad + ramka:pad + ramka + rh, pad + ramka:pad + ramka + rw, :3] = r
    out[..., 3] *= 255
    return np.clip(out, 0, 255).astype(np.uint8)


def _back(t, s=1.45):
    t -= 1
    return 1 + (s + 1) * t ** 3 + s * t ** 2


def _out(t):
    return 1 - (1 - t) ** 3


def _in(t):
    return t ** 3


# kirish/chiqish uslublari: (dan, ga) — (x, y nisbiy, burchak, masshtab, shaffoflik)
USLUBLAR = [
    ((-0.25, 1.30, -18, 0.55, 1), (1.30, -0.30, 16, 0.60, 1)),   # pastki-chapdan -> yuqori-o'ngga
    ((1.25, -0.30, 16, 0.55, 1), (-0.30, 1.30, -14, 0.60, 1)),   # yuqori-o'ngdan -> pastki-chapga
    ((0.50, 0.47, -8, 0.15, 0), (0.50, 0.47, 6, 1.30, 0)),       # markazdan "pop" -> kattalashib so'nadi
    ((-0.65, 0.47, -12, 0.80, 1), (1.65, 0.47, 12, 0.80, 1)),    # chapdan -> o'ngga
    ((0.50, -0.60, 8, 0.80, 1), (0.50, 1.65, -10, 0.80, 1)),     # yuqoridan tushadi -> pastga ketadi
    ((1.65, 0.47, 12, 0.80, 1), (-0.65, 0.47, -12, 0.80, 1)),    # o'ngdan -> chapga
]


class Slot:
    def __init__(self, karta, bosh, D, uslub, W, H, KIR=0.95, CHIQ=0.8):
        self.k, self.bosh, self.D, self.u = karta, bosh, D, USLUBLAR[uslub % len(USLUBLAR)]
        self.W, self.H, self.KIR, self.CHIQ = W, H, KIR, CHIQ
        self.ch, self.cw = karta.shape[:2]
        self.tebr = random.Random(uslub * 7 + 1).uniform(-1, 1)

    def holat(self, t):
        tau = t - self.bosh
        if tau < 0 or tau > self.D:
            return None
        W, H = self.W, self.H
        jim_s = 1.0 + 0.045 * min(1, max(0, tau - self.KIR) / max(0.1, self.D - self.KIR - self.CHIQ))
        jim_a = 0.8 * self.tebr * math.sin(tau * 0.9)
        jim = (0.5, 0.47, jim_a, jim_s, 1)
        if tau < self.KIR:
            p = tau / self.KIR
            a, b, e = self.u[0], jim, _back(p) if self.u[0][4] else _out(p)
        elif tau > self.D - self.CHIQ:
            p = (tau - (self.D - self.CHIQ)) / self.CHIQ
            a, b, e = jim, self.u[1], _in(p)
        else:
            a, b, e = jim, jim, 0
        x, y, ang, s, op = [a[i] + (b[i] - a[i]) * e for i in range(5)]
        if tau < self.KIR and self.u[0][4] == 0:
            op = min(1, p * 2.2)
        if tau > self.D - self.CHIQ and self.u[1][4] == 0:
            op = 1 - p
        return x * W, y * H, ang, max(0.05, s), max(0, min(1, op))

    def chiz(self, img, t):
        h = self.holat(t)
        if not h:
            return
        cx, cy, ang, s, op = h
        if op <= 0.01:
            return
        M = cv2.getRotationMatrix2D((self.cw / 2, self.ch / 2), -ang, s)
        M[0, 2] += cx - self.cw / 2
        M[1, 2] += cy - self.ch / 2
        bur = np.array([[0, 0, 1], [self.cw, 0, 1], [0, self.ch, 1], [self.cw, self.ch, 1]], np.float32) @ M.T
        x1, y1 = max(0, int(bur[:, 0].min()) - 2), max(0, int(bur[:, 1].min()) - 2)
        x2, y2 = min(self.W, int(bur[:, 0].max()) + 3), min(self.H, int(bur[:, 1].max()) + 3)
        if x2 <= x1 or y2 <= y1:
            return
        M[0, 2] -= x1
        M[1, 2] -= y1
        w = cv2.warpAffine(self.k, M, (x2 - x1, y2 - y1), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
        a2 = w[..., 3].astype(np.float32) * (op / 255.0)
        roi = img[y1:y2, x1:x2]
        img[y1:y2, x1:x2] = cv2.blendLinear(np.ascontiguousarray(w[..., :3]), roi, a2, 1.0 - a2)


# ---------------------------------------------------------------- asosiy
def render(rasm_yollari, audio, chiqish, A, W, H, mavzu="oltin", fps=24, v_kbps=2500, ffmpeg="ffmpeg",
           tartib=None, D=None, OVERLAP=0.45, jarayon=None):
    """Kadrlarni chizib ffmpeg'ga uzatadi. Bloklovchi funksiya — alohida oqimda chaqiring."""
    mavzular = MAVZU_TARTIB if mavzu == "aralash" else [mavzu if mavzu in MAVZULAR else "oltin"]
    n = len(tartib)
    portret = H >= W
    box_w, box_h = (W * 0.84, H * 0.70) if portret else (W * 0.56, H * 0.80)
    # Xotira tejash: rasmlar oldindan yuklanmaydi. Har bir kartochka faqat ekranga chiqishidan oldin
    # yasaladi va ekrandan ketgach o'chiriladi — 150 ta rasm bo'lsa ham xotirada 2-3 tasi turadi.
    for p in rasm_yollari:
        if not os.path.exists(p):
            raise ValueError(f"Rasm topilmadi: {p}")
    fonlar = {mv: fon_yasash(mv, W, H, seed=i + 3) for i, mv in enumerate(mavzular)}
    orqa = {mv: Zarralar(mv, W, H, int(W * H / 26000), False, 11 + i) for i, mv in enumerate(mavzular)}
    oldi = {mv: Zarralar(mv, W, H, int(W * H / 14000), True, 29 + i) for i, mv in enumerate(mavzular)}
    rejalar = []
    for k, idx in enumerate(tartib):
        mv = mavzular[k % len(mavzular)]
        rang = MAVZULAR[mv]["ramka"][k % len(MAVZULAR[mv]["ramka"])]
        rejalar.append({"k": k, "idx": idx, "rang": rang, "mv": mv, "bosh": k * (D - OVERLAP), "sl": None, "tugadi": False})

    def slot_ol(r):
        if r["sl"] is None:
            im = cv2.imread(rasm_yollari[r["idx"]], cv2.IMREAD_COLOR)
            if im is None:
                raise ValueError(f"Rasm o'qilmadi: {rasm_yollari[r['idx']]}")
            h0, w0 = im.shape[:2]
            kk = min(1.0, 1600 / max(h0, w0))
            if kk < 1:
                im = cv2.resize(im, (int(w0 * kk), int(h0 * kk)), interpolation=cv2.INTER_AREA)
            r["sl"] = Slot(kartochka(im, box_w, box_h, r["rang"]), r["bosh"], D, r["k"], W, H)
            del im
        return r["sl"]

    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
           "-s", f"{W}x{H}", "-r", str(fps), "-i", "-", "-i", audio, "-map", "0:v", "-map", "1:a",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", f"{v_kbps}k", "-bufsize", f"{v_kbps * 2}k",
           "-pix_fmt", "yuv420p", "-g", str(fps * 4), "-threads", "2",
           "-af", f"afade=t=out:st={max(0, A - 1.8):.3f}:d=1.8", "-c:a", "aac", "-b:a", f"{160 if A <= 240 else (128 if A <= 480 else 96)}k",
           "-t", f"{A:.3f}", "-movflags", "+faststart", chiqish]
    pr = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    jami = int(round(A * fps))
    try:
        for f in range(jami):
            t = f / fps
            # fon: aralash mavzuda kartochkalar almashganda fon ham silliq almashadi
            faol = []
            for r in rejalar:
                if r["tugadi"]:
                    continue
                if t > r["bosh"] + D:
                    r["sl"], r["tugadi"] = None, True      # ekrandan ketdi — xotiradan o'chiramiz
                elif r["bosh"] <= t:
                    faol.append((slot_ol(r), r["mv"]))
                else:
                    break
            if len(mavzular) == 1 or not faol:
                mv0 = faol[-1][1] if faol else mavzular[0]
                img = fonlar[mv0].copy()
                orqa[mv0].chiz(img, t)
            else:
                if len(faol) >= 2 and faol[0][1] != faol[-1][1]:
                    a_sl = faol[-1][0]
                    p = min(1, (t - a_sl.bosh) / OVERLAP) if OVERLAP else 1
                    img = cv2.addWeighted(fonlar[faol[0][1]], 1 - p, fonlar[faol[-1][1]], p, 0)
                else:
                    img = fonlar[faol[-1][1]].copy()
                orqa[faol[-1][1]].chiz(img, t)
            for sl, _ in faol:
                sl.chiz(img, t)
            oldi[faol[-1][1] if faol else mavzular[0]].chiz(img, t)
            # boshida qorong'ilikdan chiqish, oxirida so'nish
            k = min(1.0, t / 0.8, (A - t) / 1.6)
            if k < 1:
                img = (img.astype(np.float32) * max(0.0, k)).astype(np.uint8)
            pr.stdin.write(img.tobytes())
            if jarayon and f % 24 == 0:
                jarayon(f / jami)
        pr.stdin.close()
        err = pr.stderr.read().decode("utf-8", "ignore")
        kod = pr.wait()
    except BrokenPipeError:
        err = pr.stderr.read().decode("utf-8", "ignore")
        kod = pr.wait() or 1
    if kod != 0:
        raise RuntimeError(err[-400:])
    return chiqish
