"""
Kartochkali slaydshou (namunadagidek): chiroyli animatsion fon ustida rasm "kartochka"
(ramka + soya) bo'lib uchib kiradi, sekin kattalashib turadi, keyin aylanib uchib chiqadi.
Fon: gradient + bokeh nurlar + yaltiroq zarralar (har xil mavzular).
Kadrlar Python'da (numpy + OpenCV) chiziladi va to'g'ridan-to'g'ri ffmpeg'ga uzatiladi.
Tezlik: animatsiya davriy — rasmlar takrorlansa, bir aylana faqat bir marta chiziladi va qayta kodlamasdan takrorlanadi.
Alohida, past ustuvorlikdagi jarayonda ishlaydi (python animatsiya.py ish.json) — bot boshqalarga javob berishda davom etadi.
"""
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
            if len(self.kesh) > 3:
                self.kesh.clear()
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


# ---------------------------------------------------------------- asosiy
def _kodlovchi(ffmpeg, W, H, fps, v_kbps, chiqish, kesim):
    """kesim — bo'laklar boshlanadigan kadrlar: har bir slayd alohida fayl bo'lib chiqadi (bitta kodlashda)."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p",
           "-s", f"{W}x{H}", "-r", str(fps), "-i", "-", "-c:v", "libx264", "-preset", PRESET, "-crf", "22",
           "-maxrate", f"{v_kbps}k", "-bufsize", f"{v_kbps * 2}k", "-pix_fmt", "yuv420p", "-g", str(fps * 4),
           "-flags", "+cgop", "-threads", "1", "-x264-params", "rc-lookahead=10:mbtree=1:weightp=1"]
    if kesim:
        cmd += ["-force_key_frames", ",".join(f"{(k - 0.25) / fps:.4f}" for k in kesim), "-f", "segment", "-segment_frames",
                ",".join(map(str, kesim)), "-segment_format", "mp4", "-reset_timestamps", "1"]
    else:
        cmd += ["-f", "segment", "-segment_time", "999999", "-segment_format", "mp4", "-reset_timestamps", "1"]
    cmd.append(chiqish)
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)


PRESET = "superfast"


def render(rasm_yollari, audio, chiqish, A, W, H, mavzu="oltin", fps=24, v_kbps=2500, ffmpeg="ffmpeg",
           tartib=None, D=None, OVERLAP=0.45, jarayon=None):
    """Slaydlar bo'yicha bo'laklar chiziladi, bir xil bo'laklar qayta ishlatiladi, oxirida qayta kodlamasdan ulanadi.
    Bloklovchi funksiya — alohida jarayonda chaqiring."""
    cv2.setNumThreads(1)
    # bitta video — bitta rasmli fon; ramkalar har rasmda almashadi, tartibi har videoda boshqacha
    rasmli = os.path.exists(BEZAK)
    if rasmli:
        mavzu = mavzu if mavzu in RASMLI else random.choice(list(RASMLI))
        ramkalar = Ramkalar()
        r_tartib = random.sample(ramkalar.nomlar, len(ramkalar.nomlar))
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
    davr_sl = None
    if takror and n > 1:
        c = nr * nm // math.gcd(nr, nm)
        c *= max(1, math.ceil(30 * fps / (c * Sf)))                 # juda qisqa aylana zarralarni tezlatib yubormasin
        if c + 2 < n:
            davr_sl = c
    davr = davr_sl * Sf / fps if davr_sl else None
    fonlar = {mv: rasmli_fon(mv, W, H) if rasmli else fon_yasash(mv, W, H, seed=i + 3) for i, mv in enumerate(mavzular)}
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
            if rasmli:
                karta = ramkalar.karta(im, box_w, box_h, r_tartib[q % len(r_tartib)])
            else:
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
