"""
Kartochkali slaydshou (namunadagidek): chiroyli animatsion fon ustida rasm "kartochka"
(ramka + soya) bo'lib uchib kiradi, sekin kattalashib turadi, keyin aylanib uchib chiqadi.
Fon: gradient + bokeh nurlar + yaltiroq zarralar (har xil mavzular).
Kadrlar Python'da (numpy + OpenCV) chiziladi va to'g'ridan-to'g'ri ffmpeg'ga uzatiladi.
Tezlik: animatsiya davriy — rasmlar takrorlansa, bir aylana faqat bir marta chiziladi va qayta kodlamasdan takrorlanadi.
Alohida, past ustuvorlikdagi jarayonda ishlaydi (python animatsiya.py ish.json) — bot boshqalarga javob berishda davom etadi.
"""
import ctypes
import json
import math
import os
import random
import subprocess
import sys
import zipfile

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

# Rasmli fonlar va oltin ramkalar — bezaklar.zip ichida (fon/*.jpg, ramka/*.png, m.json). Fayl bo'lmasa, yuqoridagi chizma fonlar ishlaydi.
BEZAK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bezaklar.zip")
_OQ, _TILLA = (255, 255, 255), (120, 215, 255)
RASMLI = {
    "siren": [_OQ, (255, 200, 235), _TILLA], "pushtisiren": [_OQ, (255, 200, 235), _TILLA], "dala": [_OQ, (225, 190, 255), _TILLA],
    "sakura": [_OQ, (225, 200, 255), _TILLA], "olma": [_OQ, (225, 200, 255), _TILLA],
    "yogoch": [_OQ, (255, 210, 220), _TILLA], "oltinnur": [_TILLA, (150, 235, 255), _OQ], "pushtigul": [_OQ, (225, 200, 255), _TILLA],
}


def _bezak_rasm(nom, rejim):
    with zipfile.ZipFile(BEZAK) as z:
        im = cv2.imdecode(np.frombuffer(z.read(nom), np.uint8), rejim)
    if im is None:
        raise ValueError(f"Bezak o'qilmadi: {nom}")
    return im


def rasmli_fon(mavzu, W, H):
    im = _bezak_rasm(f"fon/{mavzu}.jpg", cv2.IMREAD_COLOR)
    if W > H:
        im = cv2.rotate(im, cv2.ROTATE_90_COUNTERCLOCKWISE)
    h, w = im.shape[:2]
    k = max(W / w, H / h)
    if k != 1:
        im = cv2.resize(im, (math.ceil(w * k), math.ceil(h * k)), interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_CUBIC)
    y, x = (im.shape[0] - H) // 2, (im.shape[1] - W) // 2
    return im[y:y + H, x:x + W].copy()


class Ramkalar:
    """Oltin ramkalar: burchak va naqshlar buzilmaydi, faqat tekis joylari rasm o'lchamiga qarab cho'ziladi."""

    def __init__(self):
        with zipfile.ZipFile(BEZAK) as z:
            self.m = json.loads(z.read("m.json"))
        self.nomlar, self.kesh = sorted(self.m), {}

    def ol(self, nom, yotiq):
        if (nom, yotiq) not in self.kesh:
            r = _bezak_rasm(f"ramka/{nom}.png", cv2.IMREAD_UNCHANGED).astype(np.float32)
            r[..., :3] *= r[..., 3:] / 255                           # shaffoflikka ko'paytirilgan
            m, bx, by = _bezak_rasm(f"ramka/{nom}_m.png", cv2.IMREAD_GRAYSCALE).astype(np.float32), self.m[nom]["x"], self.m[nom]["y"]
            if yotiq:                                                # yotiq rasmga ramka ham yotqiziladi
                w = r.shape[1]
                r, m = cv2.rotate(r, cv2.ROTATE_90_COUNTERCLOCKWISE), cv2.rotate(m, cv2.ROTATE_90_COUNTERCLOCKWISE)
                bx, by = by, [[w - q, w - p] for p, q in reversed(bx)]
            ys, xs = np.where(m > 127)
            ich = (int(xs.min()), int(ys.min()), m.shape[1] - int(xs.max()) - 1, m.shape[0] - int(ys.max()) - 1)
            self.kesh.clear()                                        # xotira tejaladi: bir vaqtda bitta ramka
            self.kesh[nom, yotiq] = r, m, bx, by, ich
        return self.kesh[nom, yotiq]

    @staticmethod
    def _oq(n, bandlar, s, uzun):
        """Chiqishdagi har bir piksel manbaning qayeridan olinadi (bitta o'q bo'yicha)."""
        jami = sum(q - p for p, q in bandlar)
        chz = (uzun - (n - jami) * s) / jami                         # cho'ziladigan joylarning masshtabi
        man, chiq, x, j = [0.0], [0.0], 0.0, 0
        for p, q in bandlar:
            x += (p - j) * s
            man.append(p); chiq.append(x)
            x += (q - p) * chz
            man.append(q); chiq.append(x)
            j = q
        man.append(n); chiq.append(uzun)
        return np.interp(np.arange(uzun) + 0.5, chiq, man).astype(np.float32) - 0.5

    def karta(self, im, box_w, box_h, nom):
        """Rasm + oltin ramka + soya -> (B*a, G*a, R*a, 255*(1-a)) uint8."""
        h, w = im.shape[:2]
        nis = min(2.4, max(0.42, w / h))                             # juda cho'ziq rasm chetidan ozroq kesiladi
        if w / h > nis:
            c = int(h * nis); im = im[:, (w - c) // 2:(w - c) // 2 + c]
        elif w / h < nis:
            c = int(w / nis); im = im[(h - c) // 3:(h - c) // 3 + c]
        r, m, bx, by, (cl, ct, cr, cb) = self.ol(nom, nis > 1.08)
        fh, fw = m.shape
        s = min(box_w / fw, box_h / fh)
        for _ in range(12):                                          # ramka qalinligi va rasm o'lchami bir-biriga moslashadi
            rh = min(box_h - (ct + cb) * s, (box_w - (cl + cr) * s) / nis)
            tw, th = rh * nis + (cl + cr) * s, rh + (ct + cb) * s
            s = min(tw / fw, th / fh)
        tw, th = int(tw), int(th)
        mx, my = np.meshgrid(self._oq(fw, bx, s, tw), self._oq(fh, by, s, th))
        if s < 0.75:                                                 # kichraytirishda naqsh "arra tishli" bo'lmasin
            b = 0.45 * (1 / s - 1) + 0.2
            r, m = cv2.GaussianBlur(r, (0, 0), b), cv2.GaussianBlur(m, (0, 0), b)
        rr = cv2.remap(r, mx, my, cv2.INTER_CUBIC if s > 1 else cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
        rr = np.clip(rr, 0, 255)
        mm = np.clip(cv2.remap(m, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT) / 255, 0, 1)
        x0, y0 = int(cl * s), int(ct * s)
        x1, y1 = min(tw, math.ceil(tw - cr * s)), min(th, math.ceil(th - cb * s))
        rasm = np.zeros((th, tw, 3), np.float32)
        rasm[y0:y1, x0:x1] = cv2.resize(im, (x1 - x0, y1 - y0), interpolation=cv2.INTER_AREA if im.shape[1] > x1 - x0 else cv2.INTER_CUBIC)
        mm[:y0] = mm[y1:] = 0
        mm[:, :x0] = mm[:, x1:] = 0
        # ramkaning rasm va fonga tushadigan nozik soyasi — oltin chiziqlar ajralib turadi
        ra = rr[..., 3] / 255
        ich_s = cv2.GaussianBlur(np.roll(ra, (3, 2), (0, 1)), (0, 0), 3.0) * 0.45
        rasm *= (1 - ich_s)[..., None]
        pad = int(max(tw, th) * 0.045)
        out = np.zeros((th + 2 * pad, tw + 2 * pad, 4), np.float32)
        a = mm + ra * (1 - mm)
        soya = np.zeros(out.shape[:2], np.float32)
        soya[pad:pad + th, pad:pad + tw] = a
        soya = np.roll(cv2.GaussianBlur(soya, (0, 0), pad * 0.3), (int(pad * 0.3), int(pad * 0.18)), (0, 1)) * 0.55
        out[..., 3] = soya
        q = out[pad:pad + th, pad:pad + tw]
        q[..., :3] = rasm * (mm * (1 - ra))[..., None] + rr[..., :3]
        q[..., 3] = a + q[..., 3] * (1 - a)
        out[..., 3] = 255 * (1 - out[..., 3])
        return np.clip(out + 0.5, 0, 255).astype(np.uint8)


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
    DARAJA = 24                                 # yorqinlik darajalari oldindan tayyorlanadi

    def __init__(self, mavzu, W, H, son, oldi, seed, davr=None):
        """davr (soniya) — shuncha vaqtdan keyin manzara aynan takrorlanadi (choksiz aylana)."""
        rnd = random.Random(seed)
        ranglar = RASMLI.get(mavzu) or MAVZULAR[mavzu]["zarra"]
        self.W, self.H, self.p = W, H, []
        olcham = [1, 2, 2, 3, 4] if oldi else [3, 5, 7]
        self.spr = {}

        def davriy(f):                          # chastotani davrga butun marta sig'adigan qilib yaxlitlaymiz
            return max(1, round(f * davr / math.tau)) * math.tau / davr if davr else f
        for _ in range(son):
            o = rnd.choice(olcham)
            rang = rnd.choice(ranglar)
            yulduz = oldi and o >= 2 and rnd.random() < 0.5
            key = (o, rang, yulduz)
            if key not in self.spr:
                asos = _sprite(o, rang, yulduz)
                self.spr[key] = [np.clip(asos * (i / (self.DARAJA - 1)), 0, 255).astype(np.uint8) for i in range(self.DARAJA)]
            q = dict(x=rnd.uniform(0, W), y=rnd.uniform(0, H), v=rnd.uniform(18, 70) * (1 if oldi else 0.4),
                     sw=rnd.uniform(6, 26), sf=davriy(rnd.uniform(0.2, 0.7)), tf=davriy(rnd.uniform(0.6, 2.2) * 6.28),
                     ph=rnd.uniform(0, 6.28), k=key, kuch=rnd.uniform(0.65, 1.0) * (1 if oldi else 0.5))
            if davr:
                yol = H + 2 * (o * 6 + 1)
                q["v"] = max(1 if oldi else 0, round(q["v"] * davr / yol)) * yol / davr
            self.p.append(q)

    def chiz(self, img, t):
        W, H = self.W, self.H
        for p in self.p:
            yorq = p["kuch"] * (0.35 + 0.65 * (0.5 + 0.5 * math.sin(p["tf"] * t + p["ph"])))
            spr = self.spr[p["k"]][int(yorq * (self.DARAJA - 1) + 0.5)]
            s = spr.shape[0]
            y0 = int((p["y"] + p["v"] * t) % (H + 2 * s) - s)
            x0 = int((p["x"] + p["sw"] * math.sin(p["sf"] * t + p["ph"])) % (W + 2 * s) - s)
            x1, y1 = max(0, x0), max(0, y0)
            x2, y2 = min(W, x0 + s), min(H, y0 + s)
            if x2 <= x1 or y2 <= y1:
                continue
            roi = img[y1:y2, x1:x2]
            img[y1:y2, x1:x2] = cv2.add(roi, spr[y1 - y0:y2 - y0, x1 - x0:x2 - x0])


# ---------------------------------------------------------------- kartochka
def kartochka(rasm_bgr, box_w, box_h, ramka_rang, ramka=None):
    """Rasm + ramka + soya -> (B*a, G*a, R*a, 255*(1-a)) uint8."""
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
    out[..., :3] *= out[..., 3:]                 # rang shaffoflikka ko'paytirilgan, 4-kanal — fonning qoladigan ulushi
    out[..., 3] = 255 * (1 - out[..., 3])
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)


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
        w = cv2.warpAffine(self.k, M, (x2 - x1, y2 - y1), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                           borderValue=(0, 0, 0, 255))
        roi = img[y1:y2, x1:x2]
        rang, qoldiq = cv2.cvtColor(w, cv2.COLOR_BGRA2BGR), cv2.extractChannel(w, 3)
        natija = cv2.add(rang, cv2.multiply(roi, cv2.merge((qoldiq, qoldiq, qoldiq)), scale=1 / 255))
        img[y1:y2, x1:x2] = natija if op >= 0.995 else cv2.addWeighted(natija, op, roi, 1 - op, 0)


# ================================================================ yangi uslub: 6 xil slaydshou, 6 xil effekt, almashadigan fonlar
def _s(p):
    """0..1 -> silliq 0..1"""
    p = min(1.0, max(0.0, p))
    return p * p * (3 - 2 * p)


def _o(p, a, b):
    """p ning [a, b] oralig'idagi ulushi, 0..1"""
    return min(1.0, max(0.0, (p - a) / (b - a)))


def _aral(a, b, p):
    return a + (b - a) * p


def qoy(img, spr, x, y, kuch=1.0):
    """spr (B*a, G*a, R*a, 255*(1-a)) ni chap-yuqori burchagi (x, y) bilan qo'yadi."""
    H, W = img.shape[:2]
    h, w = spr.shape[:2]
    x, y = int(x), int(y)
    x1, y1, x2, y2 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
    if x2 <= x1 or y2 <= y1:
        return
    k, roi = spr[y1 - y:y2 - y, x1 - x:x2 - x], img[y1:y2, x1:x2]
    q = cv2.extractChannel(k, 3)
    n = cv2.add(cv2.cvtColor(k, cv2.COLOR_BGRA2BGR), cv2.multiply(roi, cv2.merge((q, q, q)), scale=1 / 255))
    img[y1:y2, x1:x2] = n if kuch >= 0.99 else cv2.addWeighted(n, kuch, roi, 1 - kuch, 0)


def aylantir(img, spr, cx, cy, ang, s, op=1.0, yor=1.0, bx=0):
    """spr ni markazi (cx, cy) bo'ladigan qilib buradi va kattalashtiradi. yor — yorqinlik, bx — yon tomonga harakat xiraligi (piksel)."""
    if op <= 0.01 or s <= 0.01:
        return
    H, W = img.shape[:2]
    h, w = spr.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2, h / 2), -ang, s)
    M[0, 2] += cx - w / 2
    M[1, 2] += cy - h / 2
    bur = np.array([[0, 0, 1], [w, 0, 1], [0, h, 1], [w, h, 1]], np.float32) @ M.T
    x1, y1 = max(0, int(bur[:, 0].min()) - 2 - bx), max(0, int(bur[:, 1].min()) - 2)
    x2, y2 = min(W, int(bur[:, 0].max()) + 3 + bx), min(H, int(bur[:, 1].max()) + 3)
    if x2 <= x1 or y2 <= y1:
        return
    M[0, 2] -= x1
    M[1, 2] -= y1
    k = cv2.warpAffine(spr, M, (x2 - x1, y2 - y1), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 255))
    if bx > 2:
        k = cv2.blur(k, (bx | 1, 1))
    if yor < 0.99:
        k = cv2.multiply(k, (yor, yor, yor, 1.0))
    qoy(img, k, x1, y1, op)


def premult(im, kuch=1.0):
    """BGRA (oddiy) -> qoy() uchun tayyor ko'rinish."""
    f = im.astype(np.float32)
    a = f[..., 3:] / 255 * kuch
    return np.clip(np.dstack([f[..., :3] * a, 255 * (1 - a)]) + 0.5, 0, 255).astype(np.uint8)


def _burish(im, ang, sx, sy, o):
    """BGRA rasmni o x o katakka: burish + ikki o'q bo'yicha siqish (3D aylanish taassuroti). Rang shaffoflikka ko'paytirilgan holda olinadi."""
    f = im.astype(np.float32)
    f[..., :3] *= f[..., 3:] / 255
    h, w = im.shape[:2]
    k = o * 0.86 / max(h, w)
    if k < 0.6:
        f = cv2.GaussianBlur(f, (0, 0), 0.42 / k)
    a = math.radians(ang)
    A = np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]]) @ np.diag([k * sx, k * sy])
    M = np.hstack([A, np.array([[o / 2], [o / 2]]) - A @ np.array([[w / 2], [h / 2]])])
    return cv2.warpAffine(f, M, (o, o), flags=cv2.INTER_LINEAR)


def _tay(f, yor=1.0, kuch=1.0):
    return np.clip(np.dstack([f[..., :3] * yor * kuch, 255 - f[..., 3:] * kuch]) + 0.5, 0, 255).astype(np.uint8)


def nur_dog(o, rang, kuch=1.0, yulduz=False):
    """Yumshoq yorug'lik dog'i: markazi oq, chetlari rangli."""
    n = o | 1
    y, x = np.mgrid[0:n, 0:n].astype(np.float32)
    d = np.hypot(x - n // 2, y - n // 2) / (n / 2)
    a = np.clip(1 - d, 0, 1) ** 2.2
    if yulduz:
        a = np.maximum(a * 0.8, np.clip(1 - d, 0, 1) * np.maximum(np.exp(-((x - n // 2) / (n * 0.022 + 0.35)) ** 2), np.exp(-((y - n // 2) / (n * 0.022 + 0.35)) ** 2)))
    a = a[..., None] * kuch
    oq = np.clip(1.25 - d * 2.6, 0, 1)[..., None]
    c = np.array(rang, np.float32) * (1 - oq) + 255 * oq
    return np.clip(np.dstack([c * a, 255 * (1 - a)]) + 0.5, 0, 255).astype(np.uint8)


class Effekt:
    """Fon ustida va rasm oldida uchadigan bezaklar. Vaqt sahna boshidan hisoblanadi, shuning uchun takrorlanganda ham choksiz."""
    TURLAR = ["pushti", "kapalak_nur", "atirgul", "kapalak_rang", "mayin", "lenta"]
    _asos = {}

    def __init__(self, tur, W, H, fon, seed):
        self.tur, self.W, self.H, self.r = tur, W, H, random.Random(seed)
        self.m = min(W, H) / 720
        self.yorug = float(cv2.resize(fon, (32, 32), interpolation=cv2.INTER_AREA).mean()) > 120       # och fonda oq nur ko'rinmaydi — rangliroq qilamiz
        self.barg, self.kap, self.dog = [], [], []
        if tur == "pushti":
            self.barglar(["pushti1", "pushti2"], 48, (18, 42), (70, 135), 1.0)
            self.barglar(["pushti1", "pushti2"], 5, (120, 190), (150, 230), 0.72, xira=True)
        elif tur == "atirgul":
            self.barglar(["qizil1", "qizil2"], 34, (20, 46), (95, 175), 1.0)
            self.barglar(["qizil1", "qizil2"], 4, (110, 160), (190, 260), 0.8, xira=True)
        elif tur == "mayin":
            self.barglar(["mayin", "pushti1"], 30, (22, 46), (38, 80), 0.62)
            self.doglar(26, [(190, 170, 255), (170, 215, 255)], (16, 60), 0.55)
        elif tur == "kapalak_nur":
            self.kapalaklar("qanot_nur", 9, (80, 150), nur=(255, 232, 150) if not self.yorug else (255, 200, 90))
            self.doglar(58, [(255, 225, 120), (255, 245, 205), (150, 225, 255)], (9, 54), 0.9)
        elif tur == "kapalak_rang":
            self.kapalaklar("qanot_rang", 12, (74, 150), nur=None)
            self.doglar(30, [(255, 170, 230), (255, 230, 150), (170, 200, 255)], (8, 26), 0.85)
        else:
            self.doglar(46, [(255, 190, 235), (190, 225, 255), (255, 235, 200)], (8, 30), 0.95)
            self.tolalar = [(self.r.uniform(0, 1), self.r.uniform(-1, 1), self.r.uniform(0.7, 1.3), self.r.uniform(0, 6.28)) for _ in range(34)]

    @classmethod
    def rasm(cls, nom):
        if nom not in cls._asos:
            cls._asos[nom] = _bezak_rasm(f"zarra/{nom}.png", cv2.IMREAD_UNCHANGED)
        return cls._asos[nom]

    def barglar(self, nomlar, son, olcham, tezlik, kuch, xira=False, N=20):
        r, turlar = self.r, []
        N = 14 if xira else N
        for _ in range(3 if xira else 7):                            # bir necha tur barg, har biri aylanib tushishining N ta holati
            o, a0, bur, fz = int(r.uniform(*olcham) * self.m), r.uniform(0, 360), r.choice([-1, 1]) * 360, r.uniform(0, 6.28)
            im, l = self.rasm(r.choice(nomlar)), []
            for i in range(N):
                f = math.tau * i / N
                en = math.cos(f + fz)
                q = _burish(im, a0 + bur * i / N, 0.22 + 0.78 * abs(en), 0.62 + 0.38 * abs(math.cos(f * 2 + fz)), int(o * (1.5 if xira else 1.18)))
                if xira:
                    q = cv2.GaussianBlur(q, (0, 0), o * 0.085)
                l.append(_tay(q, 0.80 + 0.20 * (en > 0) + 0.06 * abs(en), kuch))
            turlar.append(l)
        for i in range(son):
            l = turlar[i % len(turlar)]
            o = l[0].shape[0]
            v = r.uniform(*tezlik) * self.m * (0.7 + 0.6 * o / (olcham[1] * self.m * 1.3))
            self.barg.append(dict(l=l, x=r.uniform(-0.1, 1.1) * self.W, y=r.uniform(0, 1) * (self.H + 2 * o), v=v, yon=r.uniform(-26, 40) * self.m, sw=r.uniform(14, 46) * self.m,
                                  sf=r.uniform(0.6, 1.5), ph=r.uniform(0, 6.28), a=r.uniform(0.35, 0.85), oldi=xira or i % 3 == 0, chet=xira))

    def kapalaklar(self, nom, son, olcham, nur, N=10):
        r, im = self.r, self.rasm(nom)
        for i in range(son):
            o = int(r.uniform(*olcham) * self.m)
            qiya, l = r.uniform(-32, 32), []
            for j in range(N):                                       # qanot qoqish: qanotlar yopilib-ochiladi
                en = 0.22 + 0.78 * (0.5 + 0.5 * math.cos(math.tau * j / N))
                h, w = im.shape[:2]
                T = np.zeros((h + 20, 2 * w, 4), np.uint8)
                bw = max(6, int(w * en))
                q = cv2.resize(im, (bw, h), interpolation=cv2.INTER_AREA)
                T[10:10 + h, w:w + bw] = q
                T[10:10 + h, w - bw:w] = q[:, ::-1]
                cv2.ellipse(T, (w, 10 + int(h * 0.55)), (5, 38), 0, 0, 360, (90, 70, 80, 235) if nur is None else (255, 250, 240, 255), -1, cv2.LINE_AA)
                f = _burish(T, qiya, 1.0, 1.0, int(o * 1.5))
                if nur:                                              # atrofida yumshoq nur
                    g = cv2.GaussianBlur(f[..., 3], (0, 0), o * 0.11) * 0.75
                    ust = f[..., 3:] / 255
                    f = np.dstack([f[..., :3] + (np.array(nur, np.float32) / 255 * g[..., None]) * (1 - ust), f[..., 3:] + g[..., None] * (1 - ust)])
                l.append(_tay(f, 1.0, 0.96))
            burch = r.uniform(0, 6.28)
            self.kap.append(dict(l=l, x=r.uniform(0, 1), y=r.uniform(0, 1), vx=math.cos(burch) * r.uniform(22, 52) * self.m, vy=-r.uniform(18, 62) * self.m,
                                 a1=r.uniform(26, 70) * self.m, f1=r.uniform(0.5, 1.1), a2=r.uniform(18, 46) * self.m, f2=r.uniform(0.9, 1.9), ph=r.uniform(0, 6.28),
                                 q=r.uniform(2.6, 4.2), oldi=i % 3 == 0))

    def doglar(self, son, ranglar, olcham, kuch):
        r, tay = self.r, []
        for i in range(8):
            o = int(r.uniform(*olcham) * self.m) if i % 2 else int(olcham[0] * r.uniform(1, 2.2) * self.m)
            asos = [nur_dog(max(5, o), r.choice(ranglar), kuch * (j + 1) / 8, yulduz=o < 34 * self.m) for j in range(8)]
            tay.append(asos)
        for i in range(son):
            self.dog.append(dict(l=tay[i % 8], x=r.uniform(0, 1), y=r.uniform(0, 1), vy=-r.uniform(6, 34) * self.m, sw=r.uniform(8, 30) * self.m, sf=r.uniform(0.3, 0.9),
                                 tf=r.uniform(1.6, 4.6), ph=r.uniform(0, 6.28), oldi=i % 4 == 0))

    def _joy(self, y, v, t, o):
        L = self.H + 2 * o
        return (y + v * t) % L - o

    def lenta(self, img, t):
        """To'lqinlanib oqadigan ipak nur lentasi."""
        w, h = self.W // 4, self.H // 4
        a = np.zeros((h, w), np.uint8)
        x = np.linspace(-0.05, 1.05, 48)
        bosh = _s(t / 1.8)
        for qayt, asos, amp, tz in ((0, 0.845, 0.075, 0.9), (1, 0.135, 0.060, -0.7)):
            eni = 0.030 + 0.075 * (0.5 + 0.5 * np.sin(x * 4.1 + t * 0.8 + qayt * 2))
            mar = asos + amp * np.sin(x * 5.2 + t * tz + qayt) + amp * 0.45 * np.sin(x * 10.5 - t * tz * 1.4)
            for u, d, k, ph in self.tolalar[qayt::2]:
                y = mar + d * eni * np.cos(x * 6.0 * k + t * 0.9 + ph)
                p = np.stack([x * w, y * h], 1)
                n = max(2, int(len(x) * bosh))
                cv2.polylines(a, [np.round(p[:n] * 16).astype(np.int32)], False, int(70 + 90 * u), 1, cv2.LINE_AA, 4)
        keng = cv2.GaussianBlur(a, (0, 0), 5.0)
        a = cv2.addWeighted(cv2.GaussianBlur(a, (0, 0), 0.9), 1.0, keng, 1.15, 0)
        a = cv2.resize(a, (self.W, self.H), interpolation=cv2.INTER_LINEAR)
        a = cv2.convertScaleAbs(a, alpha=0.86 if self.yorug else 0.72)
        q = cv2.bitwise_not(a)
        rang = (246, 176, 236) if self.yorug else (255, 214, 246)
        ust = cv2.merge([cv2.convertScaleAbs(a, alpha=c / 255) for c in rang])
        cv2.add(ust, cv2.multiply(img, cv2.merge((q, q, q)), scale=1 / 255), dst=img)

    def chiz(self, img, t, oldi, kuch=1.0):
        """oldi=False — rasm orqasidagilari, True — rasm oldidagi ozgina qismi."""
        if kuch <= 0.02:
            return
        W, H = self.W, self.H
        if self.tur == "lenta" and not oldi:
            if kuch >= 0.98:
                self.lenta(img, t)
            else:
                k = img.copy()
                self.lenta(k, t)
                cv2.addWeighted(k, kuch, img, 1 - kuch, 0, dst=img)
        for p in self.dog:
            if p["oldi"] == oldi:
                yor = 0.5 + 0.5 * math.sin(p["tf"] * t + p["ph"])
                s = p["l"][int(yor * 7.99)]
                o = s.shape[0]
                qoy(img, s, p["x"] * W + p["sw"] * math.sin(p["sf"] * t + p["ph"]) - o / 2, self._joy(p["y"] * H, p["vy"], t, o), kuch)
        for p in self.barg:
            if p["oldi"] == oldi:
                o = p["l"][0].shape[0]
                x = (p["x"] + p["yon"] * t + p["sw"] * math.sin(p["sf"] * t + p["ph"]) + o) % (W + 2 * o) - o
                if p["chet"]:                                        # yirik xira barglar yuzni to'smasin — faqat chetlarda
                    x = -0.60 * o + (x % (0.09 * W)) if p["ph"] < math.pi else W - 0.40 * o - (x % (0.09 * W))
                qoy(img, p["l"][int(p["a"] * t * len(p["l"]) + p["ph"] * 9) % len(p["l"])], x, self._joy(p["y"], p["v"], t, o), kuch)
        for p in self.kap:
            if p["oldi"] == oldi:
                o = p["l"][0].shape[0]
                x = (p["x"] * W + p["vx"] * t + p["a1"] * math.sin(p["f1"] * t + p["ph"]) + o) % (W + 2 * o) - o
                y = self._joy(p["y"] * H + p["a2"] * math.sin(p["f2"] * t + p["ph"]), p["vy"], t, o)
                if oldi and 0.2 * W < x + o / 2 < 0.8 * W and 0.16 * H < y + o / 2 < 0.74 * H:
                    continue                                         # rasm o'rtasini (yuzni) to'smaydi
                qoy(img, p["l"][int(p["q"] * t * len(p["l"]) + p["ph"] * 5) % len(p["l"])], x, y, kuch)


def oq_karta(im, bw, bh, burchak=0.05):
    """Oq hoshiyali, burchagi yumaloq kichik surat (uchib keladigan nusxalar uchun)."""
    h, w = im.shape[:2]
    k = min(bw / w, bh / h)
    w, h = max(8, int(w * k)), max(8, int(h * k))
    b, pad = max(4, int(min(w, h) * 0.028)), int(max(w, h) * 0.05) + 6
    W, H = w + 2 * b, h + 2 * b
    n = np.zeros((H, W), np.uint8)
    r_ = int(min(w, h) * burchak)
    cv2.rectangle(n, (r_, 0), (W - 1 - r_, H - 1), 255, -1)
    cv2.rectangle(n, (0, r_), (W - 1, H - 1 - r_), 255, -1)
    for x, y in ((r_, r_), (W - 1 - r_, r_), (r_, H - 1 - r_), (W - 1 - r_, H - 1 - r_)):
        cv2.circle(n, (x, y), r_, 255, -1, cv2.LINE_AA)
    y_ = np.full((H, W, 3), 250, np.uint8)
    y_[b:b + h, b:b + w] = cv2.resize(im, (w, h), interpolation=cv2.INTER_AREA)
    a = np.zeros((H + 2 * pad, W + 2 * pad), np.float32)
    a[pad:pad + H, pad:pad + W] = n / 255
    soya = np.roll(cv2.GaussianBlur(a, (0, 0), pad * 0.32), (int(pad * 0.3), int(pad * 0.15)), (0, 1)) * 0.5
    out = np.zeros((*a.shape, 4), np.float32)
    out[pad:pad + H, pad:pad + W, :3] = y_
    out[..., :3] *= a[..., None]
    out[..., 3] = 255 * (1 - (a + soya * (1 - a)))
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)


class Slayd:
    """Bitta rasm: 12 xil kirishdan biri -> sekin yaqinlashish -> yaqinlashib, qorayib tugash (tugash hamma rasmda bir xil)."""
    YANGI = ["surilish", "tirqish", "suratlar", "kollaj", "shisha", "lentalar"]
    CHIQ = 0.95
    CY = 0.47

    def __init__(self, im, karta, bosh, D, uslub, W, H):
        self.k, self.bosh, self.D, self.W, self.H, self.u = karta, bosh, D, W, H, uslub
        yangi = isinstance(uslub, str)
        self.KIR = min(2.5, (D - self.CHIQ) * 0.62) if yangi else min(0.95, D * 0.35)
        self.im, self.r = im, random.Random(int(bosh * 100) % 9973)
        if yangi:
            h, w = im.shape[:2]
            k = max(W / w, H / h)
            x, y = int((w * k - W) / 2), int((h * k - H) / 3)
            t = cv2.resize(im, (math.ceil(w * k), math.ceil(h * k)), interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_LINEAR)[y:y + H, x:x + W]
            kich = cv2.GaussianBlur(cv2.resize(t, (W // 6, H // 6), interpolation=cv2.INTER_AREA), (0, 0), 2.4)
            xira = cv2.resize(kich, (W, H), interpolation=cv2.INTER_CUBIC)
            if uslub in ("surilish", "lentalar"):                    # oq-qora, yumshoq orqa ko'rinish
                g = cv2.cvtColor(cv2.addWeighted(xira, 0.6, t, 0.4, 0), cv2.COLOR_BGR2GRAY)
                self.orqa = cv2.cvtColor(cv2.convertScaleAbs(g, alpha=0.92, beta=22), cv2.COLOR_GRAY2BGR)
            elif uslub == "shisha":
                self.orqa = cv2.convertScaleAbs(cv2.addWeighted(xira, 0.35, t, 0.65, 0), alpha=0.42)
            else:
                self.orqa = cv2.convertScaleAbs(xira, alpha=0.86)
            if uslub in ("suratlar", "kollaj"):
                self.oq = oq_karta(im, W * 0.50 if H >= W else W * 0.32, H * 0.42 if H >= W else H * 0.55, 0.06 if uslub == "suratlar" else 0.012)
            if uslub == "lentalar":
                self.tay = self.orqa.copy()
                aylantir(self.tay, karta, W / 2, H * self.CY, 0, 0.64)
        self.im = None

    # ---- umumiy holatlar
    def turish(self, tau):
        """Kirishdan keyingi sekin yaqinlashish masshtabi — butun slayd davomida uzluksiz."""
        return 1.0 + 0.055 * _o(tau, self.KIR, self.D)

    def tugash(self, img, tau):
        """1-videodagi tugash: rasm kameraga yaqinlashadi va qorayib yo'qoladi."""
        p = _o(tau, self.D - self.CHIQ, self.D)
        aylantir(img, self.k, self.W / 2, self.H * self.CY, 0, self.turish(tau) * (1 + 0.26 * p * p), 1 - _s(_o(p, 0.40, 0.97)), 1 - 0.62 * _s(_o(p, 0.05, 0.9)))

    def qatlam(self, img, op, x=0):
        """To'liq ekranli orqa ko'rinish (xira/oq-qora). x — surilishi."""
        W, H = self.W, self.H
        if op <= 0.01:
            return
        x = int(x)
        if x >= W or x <= -W:
            return
        a, b = (x, 0) if x >= 0 else (0, -x)
        roi, q = img[:, a:W - b], self.orqa[:, b:W - a]
        img[:, a:W - b] = q if op >= 0.99 else cv2.addWeighted(q, op, roi, 1 - op, 0)

    def oq_nur(self, img, k):
        if k > 0.01:
            cv2.convertScaleAbs(img, dst=img, alpha=1 - k, beta=255 * k)

    # ---- kirishlar (p: 0..1)
    def surilish(self, img, p, tau):
        W, H, cy = self.W, self.H, self.H * self.CY
        e, e0 = _out(_o(p, 0, 0.34)), _out(_o(p - 0.025, 0, 0.34))
        kat = _back(_o(p, 0.68, 1), 1.1)
        self.qatlam(img, 1 - _s(_o(p, 0.68, 0.9)), W * (1 - _out(_o(p, 0.03, 0.40))))
        x = _aral(-0.62 * W, 0.5 * W, e)
        aylantir(img, self.k, x, cy, 0, _aral(0.60 + 0.03 * p, 1, kat), bx=min(90, int(abs(e - e0) * W * 0.9)))
        self.oq_nur(img, 0.82 * _s(_o(p, 0.60, 0.68)) * (1 - _s(_o(p, 0.68, 0.84))))

    def lentalar(self, img, p, tau):
        W, H, cy, N = self.W, self.H, self.H * self.CY, 6
        kat = _back(_o(p, 0.70, 1), 1.1)
        if p < 0.70:
            T = self.tay
            for i in range(N):
                a, b = i * H // N, (i + 1) * H // N
                boshi = (0.0, 0.16, 0.06, 0.22, 0.10, 0.02)[i]
                e = _out(_o(p, boshi, boshi + 0.30))
                if e <= 0:
                    continue
                x = int(W * (1 - e)) * (1 if i % 2 else -1) if e < 0.995 else 0
                a1, b1 = (x, 0) if x >= 0 else (0, -x)
                q = T[a:b, b1:W - a1]
                if q.shape[1] < 2:
                    continue
                if e < 0.995:                                       # harakatda ko'kish qirra va xiralik
                    q = cv2.blur(q, (max(1, int((1 - e) * 120)) | 1, 1))
                    q = cv2.addWeighted(q, 0.80 + 0.20 * e, np.full_like(q, (150, 96, 60)), 0.20 * (1 - e), 0)
                    en = max(2, int(10 * self.H / 1280))
                    img[a:b, a1:W - b1] = q
                    xq = a1 if x > 0 else W - b1 - en
                    img[a:b, max(0, xq):max(0, xq) + en] = (255, 214, 150)
                else:
                    img[a:b] = q
                ch = int(3 * (1 - _s(_o(p, 0.40, 0.66))) + 0.5)
                if ch:
                    img[b - ch:b] = cv2.convertScaleAbs(img[b - ch:b], alpha=0.25)
        else:
            self.qatlam(img, 1 - _s(_o(p, 0.70, 0.92)))
            aylantir(img, self.k, W / 2, cy, 0, _aral(0.64, 1, kat))
        self.oq_nur(img, 0.82 * _s(_o(p, 0.62, 0.70)) * (1 - _s(_o(p, 0.70, 0.86))))

    def tirqish(self, img, p, tau):
        W, H = self.W, self.H
        toliq = img.copy()
        aylantir(toliq, self.k, W / 2, H * self.CY, 0, 1.10 - 0.10 * _s(p))
        self.qatlam(img, _s(_o(p, 0, 0.14)))
        q = _o(p, 0.08, 1)
        L = math.hypot(W, H)
        yar = L * (0.004 * _s(_o(q, 0, 0.12)) + 0.55 * _s(_o(q, 0.14, 1)) ** 1.5)
        b = math.radians(_aral(38, -74, _s(q)))
        u, v = np.array([math.sin(b), -math.cos(b)]), np.array([math.cos(b), math.sin(b)])
        c = np.array([W / 2, H * 0.49])
        nuq = np.array([c + v * yar + u * L, c + v * yar - u * L, c - v * yar - u * L, c - v * yar + u * L])
        uz = L * _s(_o(q, 0, 0.16))                                  # avval ingichka chiziq cho'ziladi
        if q > 0.10:
            mas = np.zeros((H, W), np.uint8)
            cv2.fillConvexPoly(mas, np.round(nuq).astype(np.int32), 255)
            cv2.copyTo(toliq, mas, img)
        en = max(2, int(round(3 * min(W, H) / 720)))
        for z in (1, -1):
            a1, a2 = c + v * yar * z + u * uz, c + v * yar * z - u * uz
            cv2.line(img, tuple(int(i * 16) for i in a1), tuple(int(i * 16) for i in a2), (255, 255, 255), en, cv2.LINE_AA, 4)

    def suratlar(self, img, p, tau):
        W, H, cy = self.W, self.H, self.H * self.CY
        kat = _s(_o(p, 0.72, 1))
        self.qatlam(img, _s(_o(p, 0, 0.12)) * (1 - _s(_o(p, 0.76, 0.98))))
        for a, b, x0, y0, g0, x1, y1, g1 in ((0.06, 0.42, 1.25, 1.10, -40, 0.33, 0.25, 11), (0.18, 0.54, 0.30, 1.40, 38, 0.74, 0.66, -8)):
            e = _back(_o(p, a, b), 0.9)
            if p > a:
                aylantir(img, self.oq, W * _aral(x0, x1, e), H * _aral(y0, y1, e) + 6 * math.sin(tau * 2 + a * 20), _aral(g0, g1, e) + 1.2 * math.sin(tau * 1.7 + b * 9), 1.0,
                         1 - _s(_o(p, 0.76, 0.94)))
        if p > 0.34:
            e = _back(_o(p, 0.34, 0.66), 0.9)
            ox, oy = W * _aral(0.62, 0.5, e), _aral(1.35 * H, cy, e)
            oh, kh = self.oq.shape[0], self.k.shape[0]
            nis = _aral(1.0, kh / oh, kat)                           # kichik surat kattalashib, oltin ramkali rasmga aylanadi
            if kat < 1:
                aylantir(img, self.oq, ox, oy, _aral(-30, 3, e) * (1 - kat), nis, 1)
            if kat > 0.02:
                aylantir(img, self.k, ox, oy, _aral(-30, 3, e) * (1 - kat), nis * oh / kh, _s(_o(kat, 0.05, 0.75)))

    def kollaj(self, img, p, tau):
        W, H, cy = self.W, self.H, self.H * self.CY
        yop = 1 - _s(_o(p, 0.74, 1))
        self.qatlam(img, 0.92 * _s(_o(p, 0, 0.14)) * yop)
        joy = [(0.10, 0.12, -16), (0.86, 0.10, 14), (0.50, 0.02, 5), (0.02, 0.50, 11), (0.98, 0.48, -13), (0.12, 0.88, 15), (0.88, 0.90, -17), (0.48, 0.98, -6)]
        tash = _in(_o(p, 0.72, 1))                                   # oxirida atrofdagilar chetga tarqaladi
        for i, (x, y, g) in enumerate(joy):
            a = 0.03 + 0.045 * i
            if p <= a:
                continue
            e = _out(_o(p, a, a + 0.36))
            dx, dy = x - 0.5, y - 0.5
            u = 1 + 2.1 * (1 - e) + 1.5 * tash
            aylantir(img, self.oq, W * (0.5 + dx * u), H * (0.5 + dy * u), g + (1 - e) * (110 if i % 2 else -110) + 2.5 * p, 0.80, 1)
        if p > 0.16:
            e, kat = _back(_o(p, 0.16, 0.56), 1.0), _back(_o(p, 0.70, 1), 1.0)
            aylantir(img, self.k, W * _aral(-0.55, 0.5, e), cy, _aral(-70, -5, e) * (1 - _s(_o(p, 0.68, 0.95))), _aral(0.60, 1, kat))

    def shisha(self, img, p, tau):
        W, H, cy = self.W, self.H, self.H * self.CY
        self.qatlam(img, _s(_o(p, 0, 0.16)) * (1 - _s(_o(p, 0.60, 0.96))))
        e = _s(_o(p, 0.10, 0.92))
        kh, kw = self.k.shape[:2]
        ang, m = _aral(13, 0, e), _aral(1.20, 1, e)
        aylantir(img, self.k, W / 2, cy, ang, m, _s(_o(p, 0.12, 0.62)))
        for z, kuch in ((1.0, 1.0), (-1.7, 0.55)):                   # ingichka shisha hoshiyalar burilib, joyiga tushadi
            op = _s(_o(p, 0.04, 0.2)) * (1 - _s(_o(p, 0.78, 0.98))) * kuch
            if op < 0.03:
                continue
            q = cv2.boxPoints(((W / 2, cy), (kw * 0.90 * _aral(1.34, 1, e), kh * 0.90 * _aral(1.26, 1, e)), ang * z * 1.3))
            x1, y1 = np.maximum(0, q.min(0).astype(int) - 4)
            x2, y2 = np.minimum((W, H), q.max(0).astype(int) + 5)
            roi = img[y1:y2, x1:x2]
            n = roi.copy()
            cv2.polylines(n, [np.round((q - (x1, y1)) * 16).astype(np.int32)], True, (255, 255, 255), max(2, int(3 * min(W, H) / 720)), cv2.LINE_AA, 4)
            img[y1:y2, x1:x2] = cv2.addWeighted(n, op, roi, 1 - op, 0)

    def chiz(self, img, t):
        tau = t - self.bosh
        if tau < 0 or tau > self.D:
            return
        if tau >= self.D - self.CHIQ:
            return self.tugash(img, tau)
        W, H = self.W, self.H
        if tau >= self.KIR:
            return aylantir(img, self.k, W / 2, H * self.CY, 0, self.turish(tau))
        p = tau / self.KIR
        if isinstance(self.u, str):
            return getattr(self, self.u)(img, p, tau)
        x, y, g, s, op = USLUBLAR[self.u][0]                         # avvalgi 6 xil uchib kirish
        e = _back(p) if op else _out(p)
        aylantir(img, self.k, W * _aral(x, 0.5, e), H * _aral(y, self.CY, e), g * (1 - e), _aral(s, 1, e), 1 if op else min(1, p * 2.2))


def xotira_bosh():
    """Bo'shagan xotirani tizimga qaytaradi — kichik serverda (512 MB) yonma-yon ishlayotgan audio montajlarga joy qoladi."""
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


class Sahna:
    """10-15 soniyalik bo'lak: o'z foni va o'z effekti bilan."""

    def __init__(self, fon, tur, W, H, seed):
        self.fon = fon
        self.ef = Effekt(tur, W, H, fon, seed) if tur else None


def sahna_reja(jami, qadam):
    """Fon va effekt almashadigan lahzalar (soniya): har bir sahna 10-15 s. Imkon bo'lsa, rasm almashayotgan paytga to'g'rilanadi."""
    n = max(1, round(jami / 12.5))
    if n > 1 and jami / n < 10:
        n -= 1
    b = [i * jami / n for i in range(n + 1)]
    for i in range(1, n):
        x = round(b[i] / qadam) * qadam
        if 10 <= x - b[i - 1] <= 15 and 10 <= (b[i + 1] - x) <= 15:
            b[i] = x
    return b[:-1]


def reja_ol(berilgan, hammasi):
    """Berilgan tartibdan faqat borlari, yetishmaganlari oxiriga tasodifiy qo'shiladi."""
    r = [x for x in dict.fromkeys(berilgan or []) if x in hammasi]
    qolgan = [x for x in hammasi if x not in r]
    return r + random.sample(qolgan, len(qolgan))


def ketma_ket(tartib, son, urug):
    """Tartibni kerakli uzunlikka cho'zadi: har aylanada qaytadan aralashadi, bir xili hech qachon yonma-yon kelmaydi (oxiri va boshi ham)."""
    r, g = list(tartib), random.Random(urug)
    while len(r) < son:
        x = g.sample(tartib, len(tartib))
        if len(x) > 1 and x[0] == r[-1]:
            x.append(x.pop(0))
        r += x
    r = r[:son]
    if son > 2 and r[-1] == r[0]:
        r[-1] = next((x for x in tartib if x not in (r[0], r[-2])), r[-1])
    return r


# ---------------------------------------------------------------- asosiy
def _kodlovchi(ffmpeg, W, H, fps, v_kbps, chiqish, kesim):
    """kesim — bo'laklar boshlanadigan kadrlar: har bir slayd alohida fayl bo'lib chiqadi (bitta kodlashda)."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p",
           "-s", f"{W}x{H}", "-r", str(fps), "-i", "-", "-c:v", "libx264", "-preset", PRESET, "-crf", "24",
           "-maxrate", f"{v_kbps}k", "-bufsize", f"{v_kbps * 2}k", "-pix_fmt", "yuv420p", "-g", str(fps * 4),
           "-flags", "+cgop", "-threads", "1", "-x264-params", "rc-lookahead=5:mbtree=1:weightp=1"]
    if kesim:
        cmd += ["-force_key_frames", ",".join(f"{(k - 0.25) / fps:.4f}" for k in kesim), "-f", "segment", "-segment_frames",
                ",".join(map(str, kesim)), "-segment_format", "mp4", "-reset_timestamps", "1"]
    else:
        cmd += ["-f", "segment", "-segment_time", "999999", "-segment_format", "mp4", "-reset_timestamps", "1"]
    cmd.append(chiqish)
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)


PRESET = "veryfast"


def render(rasm_yollari, audio, chiqish, A, W, H, mavzu="oltin", fps=24, v_kbps=2500, ffmpeg="ffmpeg",
           tartib=None, D=None, OVERLAP=0.45, jarayon=None, reja=None):
    """Slaydlar bo'yicha bo'laklar chiziladi, bir xil bo'laklar qayta ishlatiladi, oxirida qayta kodlamasdan ulanadi.
    Bloklovchi funksiya — alohida jarayonda chaqiring."""
    cv2.setNumThreads(1)
    # bitta video — bitta rasmli fon; ramkalar har rasmda almashadi, tartibi har videoda boshqacha
    rasmli = os.path.exists(BEZAK)
    if rasmli:
        mavzu = mavzu if mavzu in RASMLI else random.choice(list(RASMLI))
        ramkalar = Ramkalar()
        r_tartib = random.sample(ramkalar.nomlar, len(ramkalar.nomlar))
        with zipfile.ZipFile(BEZAK) as z:
            bor = set(z.namelist())
        bor_fon = [x for x in RASMLI if f"fon/{x}.jpg" in bor]
        effektli = "zarra/pushti1.png" in bor
        if mavzu not in bor_fon:
            mavzu = random.choice(bor_fon)
    mavzular = [mavzu] if rasmli else MAVZU_TARTIB if mavzu == "aralash" else [mavzu if mavzu in MAVZULAR else "oltin"]
    n, nm = len(tartib), len(mavzular)
    portret = H >= W
    box_w, box_h = (W * 0.84, H * 0.70) if portret else (W * 0.56, H * 0.80)
    for p in rasm_yollari:
        if not os.path.exists(p):
            raise ValueError(f"Rasm topilmadi: {p}")
    jami = int(round(A * fps))
    Sf = max(1, round((D - OVERLAP) * fps)) if n > 1 else jami       # bitta slayd qadami (kadr) — butun son
    if n > 1:
        Sf = min(Sf, (jami - 1) // (n - 1))
    O = OVERLAP
    D0 = Sf / fps + O
    # rasmlar aylanib takrorlansa: necha slayddan keyin hammasi (rasm, uslub, fon, zarralar) aynan qaytadi
    nr = len(rasm_yollari)
    takror = n > nr and all(x == i % nr for i, x in enumerate(tartib))
    if rasmli:
        return _render_yangi(rasm_yollari, audio, chiqish, A, W, H, mavzu, fps, v_kbps, ffmpeg, tartib, n, Sf, D0, jami, takror, ramkalar, r_tartib,
                             bor_fon, effektli, box_w, box_h, jarayon, reja or {})
    davr_sl = None
    if takror and n > 1:
        c = nr * nm // math.gcd(nr, nm)
        c *= max(1, math.ceil(30 * fps / (c * Sf)))                 # juda qisqa aylana zarralarni tezlatib yubormasin
        if c + 2 < n:
            davr_sl = c
    davr = davr_sl * Sf / fps if davr_sl else None
    fonlar = {mv: fon_yasash(mv, W, H, seed=i + 3) for i, mv in enumerate(mavzular)}
    orqa = {mv: Zarralar(mv, W, H, int(W * H / 26000), False, 11 + i, davr) for i, mv in enumerate(mavzular)}
    oldi = {mv: Zarralar(mv, W, H, int(W * H / 14000), True, 29 + i, davr) for i, mv in enumerate(mavzular)}
    kesh = {}                                                        # xotirada bir vaqtda 2 ta kartochka turadi

    def slot_ol(k):
        if k not in kesh:
            for eski in [x for x in kesh if x < k - 1 or x > k]:
                del kesh[eski]
            q = k % davr_sl if davr_sl else k
            mv = mavzular[q % nm]
            im = cv2.imread(rasm_yollari[tartib[k]], cv2.IMREAD_COLOR)
            if im is None:
                raise ValueError(f"Rasm o'qilmadi: {rasm_yollari[tartib[k]]}")
            h0, w0 = im.shape[:2]
            kk = min(1.0, 1600 / max(h0, w0))
            if kk < 1:
                im = cv2.resize(im, (int(w0 * kk), int(h0 * kk)), interpolation=cv2.INTER_AREA)
            karta = kartochka(im, box_w, box_h, MAVZULAR[mv]["ramka"][q % len(MAVZULAR[mv]["ramka"])])
            uzun = D0 if k < n - 1 else A - k * Sf / fps            # oxirgi slayd audio tugaguncha turadi
            kesh[k] = Slot(karta, k * Sf / fps, uzun, q, W, H), mv
        return kesh[k]

    def kadr(f):
        t = f / fps
        k = min(n - 1, f // Sf)
        faol = [x for x in ([slot_ol(k - 1)] if k and t <= (k - 1) * Sf / fps + D0 else []) + [slot_ol(k)]]
        mv = faol[-1][1]
        if len(faol) == 2 and faol[0][1] != mv:                      # aralash mavzuda fon ham silliq almashadi
            p = min(1, (t - faol[-1][0].bosh) / O)
            img = cv2.addWeighted(fonlar[faol[0][1]], 1 - p, fonlar[mv], p, 0)
        else:
            img = fonlar[mv].copy()
        orqa[mv].chiz(img, t)
        for sl, _ in faol:
            sl.chiz(img, t)
        oldi[mv].chiz(img, t)
        q = min(1.0, t / 0.8, (A - t) / 1.6)                         # boshida qorong'ilikdan chiqish, oxirida so'nish
        return cv2.convertScaleAbs(img, alpha=max(0.0, q)) if q < 1 else img

    return _yoz(kadr, n, Sf, jami, davr_sl, W, H, fps, v_kbps, ffmpeg, audio, chiqish, A, jarayon)


def _render_yangi(rasm_yollari, audio, chiqish, A, W, H, mavzu, fps, v_kbps, ffmpeg, tartib, n, Sf, D0, jami, takror, ramkalar, r_tartib,
                  bor_fon, effektli, box_w, box_h, jarayon, reja):
    """12 xil kirish (6 yangi + 6 avvalgi), bir xil tugash, har 10-15 soniyada yangi fon + yangi effekt."""
    qadam, nr = Sf / fps, len(rasm_yollari)
    davr_sl = None
    if takror and n > 1:
        c = nr * max(1, math.ceil(74 / (nr * qadam)))               # bir aylanada 6 ta effektning hammasi ko'rinadi
        if c + 2 < n:
            davr_sl = c
    c = davr_sl or n
    T = c * qadam if davr_sl else A                                  # bir aylana uzunligi
    boshlar = sahna_reja(T, qadam)
    ns = len(boshlar)
    # reja — bot tuzgan tartib (shu odamning oldingi videolarinikiga o'xshamaydi); bo'lmasa tasodifiy
    urug = int(reja.get("urug") or random.randrange(1, 10 ** 6))
    f_tartib = [mavzu] + reja_ol(reja.get("fon"), [x for x in bor_fon if x != mavzu])
    e_tartib = reja_ol(reja.get("ef"), Effekt.TURLAR)
    u_tartib = reja_ol(reja.get("uslub"), Slayd.YANGI + list(range(6)))
    r_tartib = reja_ol(reja.get("ramka"), r_tartib)
    s_fon, s_ef, s_us = (ketma_ket(x, k, urug + j) for j, (x, k) in enumerate(((f_tartib, ns), (e_tartib, ns), (u_tartib, c))))
    QOR = 0.66                                                       # rasm tugaganda sahna qancha qorayadi
    KO = 1.0                                                         # fon va effekt almashishi (soniya)
    kesh, sk = {}, {}

    def sahna_ol(i):
        if i not in sk:
            for x in list(sk):
                if x not in ((i - 1) % ns, i):
                    del sk[x]
            sk[i] = Sahna(rasmli_fon(s_fon[i], W, H), s_ef[i] if effektli else None, W, H, urug * 31 + i)
            Effekt._asos.clear()
            xotira_bosh()
        return sk[i]

    def sahna_vaqt(k, t):
        """-> (sahna raqami, sahna boshlangan vaqt, birinchi sahnami)"""
        asos = (k // c) * T
        i = max(j for j, b in enumerate(boshlar) if b <= t - asos + 1e-6)
        return i, asos + boshlar[i], asos == 0 and i == 0

    def slot_ol(k):
        if k not in kesh:
            for x in [x for x in kesh if x < k - 1 or x > k]:
                del kesh[x]
            q = k % c
            im = cv2.imread(rasm_yollari[tartib[k]], cv2.IMREAD_COLOR)
            if im is None:
                raise ValueError(f"Rasm o'qilmadi: {rasm_yollari[tartib[k]]}")
            h0, w0 = im.shape[:2]
            kk = min(1.0, 1280 / max(h0, w0))
            if kk < 1:
                im = cv2.resize(im, (int(w0 * kk), int(h0 * kk)), interpolation=cv2.INTER_AREA)
            uzun = D0 if k < n - 1 else A - k * qadam
            kart = ramkalar.karta(im, box_w, box_h, r_tartib[q % len(r_tartib)])
            ramkalar.kesh.clear()
            kesh[k] = Slayd(im, kart, k * qadam, uzun, s_us[q], W, H)
            del im, kart
            xotira_bosh()
        return kesh[k]

    def kadr(f):
        t = f / fps
        k = min(n - 1, f // Sf)
        i, sb, birinchi = sahna_vaqt(k, t)
        S, p = sahna_ol(i), (t - sb) / KO
        almash = p < 1 and not birinchi
        if almash:
            E = sahna_ol((i - 1) % ns)
            j = (i - 1) % ns                                         # oldingi sahna qachon boshlangan edi — effekti uzluksiz davom etadi
            eb = sb - ((boshlar[i] - boshlar[j]) % T or T)
            p = _s(p)
            img = cv2.addWeighted(E.fon, 1 - p, S.fon, p, 0)
            if E.ef:
                E.ef.chiz(img, t - eb, False, 1 - p)
                S.ef.chiz(img, t - sb, False, p)
        else:
            img = S.fon.copy()
            if S.ef:
                S.ef.chiz(img, t - sb, False)
        sl = slot_ol(k)
        if k:
            old, tug = slot_ol(k - 1), (k - 1) * qadam + D0          # tugayotgan rasm bilan birga sahna ham biroz qorayadi, keyin yorishadi
            qor = QOR * _s((t - tug + Slayd.CHIQ) / Slayd.CHIQ) if t < tug else QOR * (1 - _s((t - tug) / 0.5))
            if qor > 0.01:
                img = cv2.convertScaleAbs(img, alpha=1 - qor)
            if t <= tug:
                old.chiz(img, t)
        if k < n - 1:                                                # shu slaydning o'z tugashi keyingisi boshlanguncha
            q = QOR * _s((t - (k * qadam + D0) + Slayd.CHIQ) / Slayd.CHIQ)
            if q > 0.01:
                img = cv2.convertScaleAbs(img, alpha=1 - q)
        sl.chiz(img, t)
        if S.ef:
            if almash:
                E.ef.chiz(img, t - eb, True, 1 - p)
            S.ef.chiz(img, t - sb, True, p if almash else 1.0)
        q = min(1.0, t / 0.8, (A - t) / 1.6)                         # boshida qorong'ilikdan chiqish, oxirida so'nish
        return cv2.convertScaleAbs(img, alpha=max(0.0, q)) if q < 1 else img
    return _yoz(kadr, n, Sf, jami, davr_sl, W, H, fps, v_kbps, ffmpeg, audio, chiqish, A, jarayon)


def _yoz(kadr, n, Sf, jami, davr_sl, W, H, fps, v_kbps, ffmpeg, audio, chiqish, A, jarayon):
    # bo'laklar: 0-slayd (boshlanish), 1..davr — aylana, oxirgi 2 slayd (so'nish) — alohida
    reja = []                                                        # har bir slayd qaysi bo'lakdan olinadi
    for k in range(n):
        if davr_sl and davr_sl < k < n - 2:
            reja.append((k - 1) % davr_sl + 1)
        else:
            reja.append(k)
    chizish = sorted(set(reja))
    uzunlik = [(Sf if k < n - 1 else jami - k * Sf) for k in range(n)]
    ish, bitdi = sum(uzunlik[k] for k in chizish), 0
    papka = os.path.dirname(os.path.abspath(chiqish))
    kesim, j = [], 0
    for k in chizish[:-1]:
        j += uzunlik[k]
        kesim.append(j)
    pr = _kodlovchi(ffmpeg, W, H, fps, v_kbps, os.path.join(papka, "bl%04d.mp4"), kesim)
    try:
        for k in chizish:
            for f in range(k * Sf, k * Sf + uzunlik[k]):
                pr.stdin.write(cv2.cvtColor(kadr(f), cv2.COLOR_BGR2YUV_I420).data)
                bitdi += 1
                if jarayon and bitdi % 24 == 0:
                    jarayon(bitdi / ish * 0.97)
        pr.stdin.close()
    except BrokenPipeError:
        pass
    err = pr.stderr.read().decode("utf-8", "ignore")
    if pr.wait() != 0:
        raise RuntimeError(err[-400:])
    fayl = {k: f"bl{i:04d}.mp4" for i, k in enumerate(chizish)}
    royxat = os.path.join(papka, "bl.txt")
    with open(royxat, "w") as f:
        f.writelines(f"file '{fayl[reja[k]]}'\nduration {uzunlik[k] / fps:.6f}\n" for k in range(n))
    x = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", royxat, "-i", audio,
                        "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-af", f"afade=t=out:st={max(0, A - 1.8):.3f}:d=1.8",
                        "-c:a", "aac", "-b:a", "160k", "-t", f"{A:.3f}",
                        "-movflags", "+faststart", chiqish], stderr=subprocess.PIPE)
    if x.returncode != 0:
        raise RuntimeError(x.stderr.decode("utf-8", "ignore")[-400:])
    for y in fayl.values():
        os.remove(os.path.join(papka, y))
    return chiqish


if __name__ == "__main__":
    with open(sys.argv[1]) as fl:
        P = json.load(fl)
    try:
        render(**P, jarayon=lambda u: print(f"{u:.4f}", flush=True))
    except Exception as e:
        print(str(e)[-300:] or type(e).__name__, file=sys.stderr)
        sys.exit(1)
