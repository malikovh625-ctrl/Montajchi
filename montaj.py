"""ffmpeg bilan montaj amallari (faqat standart kutubxona)."""
import asyncio
import contextvars
import hashlib
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys


def ffmpeg_yoli():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


log = logging.getLogger("montajchi")
FFMPEG = ffmpeg_yoli()
X264 = ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]


class MontajXato(Exception):
    pass


def server_kuchi():
    """Serverga ajratilgan protsessor (0.5, 1, 2 ...) va xotira (MB). Tarif oshirilsa bot buni o'zi sezadi."""
    def oqi(*yollar):
        for y in yollar:
            try:
                with open(y) as f:
                    return f.read().split()
            except OSError:
                pass
        return []
    cpu, xotira = float(os.cpu_count() or 1), 0.0
    q = oqi("/sys/fs/cgroup/cpu.max")
    if len(q) == 2 and q[0] != "max":
        cpu = int(q[0]) / int(q[1])
    else:
        a, b = oqi("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"), oqi("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if a and b and int(a[0]) > 0:
            cpu = int(a[0]) / int(b[0])
        else:
            cpu = float(os.environ.get("RENDER_CPU_COUNT") or (0.5 if os.environ.get("RENDER") else cpu))     # chegara ko'rinmasa — ehtiyotkor
    m = oqi("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if m and m[0].isdigit() and int(m[0]) < 1 << 40:
        xotira = int(m[0]) / 1048576
    return round(cpu, 2), xotira or (512 if os.environ.get("RENDER") else 2048)


# audio montajning og'ir (aralashtirish) qismi protsessor soniga qarab — xotira va protsessor yetishi uchun
OGIR = asyncio.Semaphore(max(1, int(server_kuchi()[0])))
ISHLOV = asyncio.Semaphore(max(2, int(server_kuchi()[0])))      # ovozga studiya ishlovi: AI kutilayotganda bajariladi


def past(n):
    """Jarayon ustuvorligi: bot javoblari > audio (5) > video (15). Shunda uzoq ish boshqalarni sekinlatmaydi."""
    def f():
        try:
            os.nice(n)
        except OSError:
            pass
    return f


def vaqt(s):
    """'1:05', '01:02:03', '75', '12.5' -> soniya (float). Bo'sh -> None."""
    s = (s or "").strip().replace(",", ".")
    if not s:
        return None
    if not re.fullmatch(r"\d+(\.\d+)?(:\d+(\.\d+)?){0,2}", s):
        raise MontajXato(f"Vaqt noto'g'ri yozilgan: {s} (misol: 1:25)")
    sek = 0.0
    for q in s.split(":"):
        sek = sek * 60 + float(q)
    return sek


USTUVOR = contextvars.ContextVar("ustuvor", default=5)      # fondagi tayyorgarlik 19 bilan ishlaydi: montajlarga xalaqit bermaydi


async def ishga(args, timeout=900):
    p = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-y", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, preexec_fn=past(USTUVOR.get()))
    try:
        _, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise MontajXato("Ishlov berish juda uzoq davom etdi. Qisqaroq fayl yuboring.")
    return p.returncode, err.decode("utf-8", "ignore")


async def ishga_jarayon(args, jami_sek, cb, timeout=3600):
    """ffmpeg'ni ishga tushiradi va 'time=' bo'yicha bajarilish ulushini (0..1) cb ga beradi."""
    p = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-y", *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, preexec_fn=past(5))
    oxirgi, bufer = b"", []

    async def oqi():
        nonlocal oxirgi
        while True:
            chunk = await p.stderr.read(4096)
            if not chunk:
                break
            bufer.append(chunk)
            oxirgi = (oxirgi + chunk)[-400:]
            m = re.findall(rb"time=(\d+):(\d+):(\d+\.\d+)", oxirgi)
            if m and jami_sek > 0:
                h, mi, se = m[-1]
                try:
                    cb(min(1.0, (int(h) * 3600 + int(mi) * 60 + float(se)) / jami_sek))
                except Exception:
                    pass
    try:
        await asyncio.wait_for(asyncio.gather(oqi(), p.wait()), timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise MontajXato("Ishlov berish juda uzoq davom etdi.")
    return p.returncode, b"".join(bufer).decode("utf-8", "ignore")


async def malumot(path):
    """Davomiylik va oqimlar haqida ma'lumot."""
    _, err = await ishga(["-i", path], timeout=60)
    d = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", err)
    dur = int(d[1]) * 3600 + int(d[2]) * 60 + float(d[3]) if d else 0.0
    # mp3 muqovasi (mjpeg/png rasm) videoga hisoblanmasin
    vids = re.findall(r"Stream #.*Video: (\w+)", err)
    video = any(v not in ("mjpeg", "png") for v in vids)
    audio = bool(re.search(r"Stream #.*Audio:", err))
    if not d and not video and not audio:
        raise MontajXato("Fayl o'qilmadi. Video yoki audio fayl yuboring.")
    wh = re.search(r"Stream #.*Video: (?!mjpeg|png)\w+.*?, (\d{2,5})x(\d{2,5})", err)
    return {"dur": dur, "video": video, "audio": audio,
            "w": int(wh[1]) if wh else 0, "h": int(wh[2]) if wh else 0}


async def bajar(args, chiqish):
    kod, err = await ishga(args)
    if kod != 0 or not os.path.exists(chiqish) or os.path.getsize(chiqish) == 0:
        oxir = "\n".join(err.strip().splitlines()[-3:])
        raise MontajXato("Montaj bajarilmadi.\n" + oxir[-300:])
    return chiqish


# ---------------- Amallar ----------------
async def qirqish(kirish, chiqish_papka, boshi, oxiri):
    m = await malumot(kirish)
    b, o = vaqt(boshi) or 0.0, vaqt(oxiri)
    if o is None or o > m["dur"] > 0:
        o = m["dur"] or None
    if o is not None and o <= b:
        raise MontajXato("Tugash vaqti boshlanish vaqtidan katta bo'lishi kerak.")
    vaqtlar = ["-ss", f"{b:.3f}"] + (["-to", f"{o:.3f}"] if o else [])
    if m["video"]:
        out = os.path.join(chiqish_papka, "qirqilgan.mp4")
        args = ["-i", kirish, *vaqtlar, "-map", "0:v:0", "-map", "0:a:0?", *X264, "-crf", "23",
                "-c:a", "aac", "-b:a", "160k", out]
        return await bajar(args, out), "video"
    out = os.path.join(chiqish_papka, "qirqilgan.mp3")
    args = ["-i", kirish, *vaqtlar, "-vn", "-c:a", "libmp3lame", "-b:a", "192k", out]
    return await bajar(args, out), "audio"


async def mp3(kirish, chiqish_papka, sifat="192"):
    m = await malumot(kirish)
    if not m["audio"]:
        raise MontajXato("Bu videoda ovoz yo'q.")
    sifat = sifat if sifat in ("128", "192", "320") else "192"
    out = os.path.join(chiqish_papka, "audio.mp3")
    args = ["-i", kirish, "-vn", "-c:a", "libmp3lame", "-b:a", f"{sifat}k", out]
    return await bajar(args, out), "audio"


async def musiqa(video, audio, chiqish_papka, rejim="aralash", musiqa_baland=60, asl_baland=100):
    mv = await malumot(video)
    ma = await malumot(audio)
    if not mv["video"]:
        raise MontajXato("Birinchi fayl video bo'lishi kerak.")
    if not ma["audio"]:
        raise MontajXato("Ikkinchi fayl audio (musiqa) bo'lishi kerak.")
    mvol = max(0, min(int(musiqa_baland), 200)) / 100
    avol = max(0, min(int(asl_baland), 200)) / 100
    out = os.path.join(chiqish_papka, "musiqali.mp4")
    kir = ["-i", video, "-stream_loop", "-1", "-i", audio]
    if rejim == "aralash" and mv["audio"]:
        fg = (f"[0:a]volume={avol}[a0];[1:a]volume={mvol}[a1];"
              f"[a0][a1]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]")
        args = [*kir, "-filter_complex", fg, "-map", "0:v:0", "-map", "[a]"]
    else:
        args = [*kir, "-filter_complex", f"[1:a]volume={mvol}[a]", "-map", "0:v:0", "-map", "[a]"]
    args += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", f"{mv['dur']:.3f}",
             "-movflags", "+faststart", out]
    return await bajar(args, out), "video"


OLCHAM = {"9:16": (720, 1280), "1:1": (1080, 1080), "16:9": (1280, 720)}
SIFAT = {"yuqori": 23, "orta": 28, "past": 32}


async def format_siqish(kirish, chiqish_papka, nisbat="asl", joylash="kesish", sifat="orta"):
    m = await malumot(kirish)
    if not m["video"]:
        raise MontajXato("Video fayl yuboring.")
    crf = SIFAT.get(sifat, 28)
    if nisbat in OLCHAM:
        w, h = OLCHAM[nisbat]
        if joylash == "fon":  # orqa fonda xira nusxa, o'rtada to'liq video
            vf = (f"split[a][b];[a]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                  f"boxblur=20:2[bg];[b]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
                  f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")
        elif joylash == "qora":
            vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                  f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1")
        else:
            vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"
    else:
        vf = ("scale=w=min(1280\\,iw):h=min(1280\\,ih):force_original_aspect_ratio=decrease,"
              "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1")
    out = os.path.join(chiqish_papka, "format.mp4")
    args = ["-i", kirish, "-filter_complex", f"[0:v:0]{vf}[v]", "-map", "[v]", "-map", "0:a:0?",
            *X264, "-crf", str(crf), "-c:a", "aac", "-b:a", "128k", out]
    return await bajar(args, out), "video"


async def audio_montaj(fayllar, chiqish_papka, baland=100, fade_in=0, fade_out=0, tezlik=100):
    if not fayllar:
        raise MontajXato("Kamida bitta audio fayl yuboring.")
    dur = 0.0
    for f in fayllar:
        mi = await malumot(f)
        if not mi["audio"]:
            raise MontajXato(f"{os.path.basename(f)} faylida ovoz yo'q.")
        dur += mi["dur"]
    t = max(50, min(int(tezlik), 200)) / 100
    dur = dur / t
    fi = max(0.0, float(fade_in or 0))
    fo = max(0.0, float(fade_out or 0))
    n = len(fayllar)
    # har bir faylni bir xil formatga keltirib, ketma-ket ulaymiz
    qism = "".join(f"[{i}:a:0]aresample=44100,aformat=channel_layouts=stereo[s{i}];" for i in range(n))
    fg = qism + "".join(f"[s{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1"
    fg += f",volume={max(0, min(int(baland), 300)) / 100}"
    if t != 1:
        fg += f",atempo={t}"
    if fi > 0:
        fg += f",afade=t=in:st=0:d={fi}"
    if fo > 0 and dur > fo:
        fg += f",afade=t=out:st={dur - fo:.3f}:d={fo}"
    fg += "[a]"
    out = os.path.join(chiqish_papka, "montaj.mp3")
    args = []
    for f in fayllar:
        args += ["-i", f]
    args += ["-filter_complex", fg, "-map", "[a]", "-c:a", "libmp3lame", "-b:a", "192k", out]
    return await bajar(args, out), "audio"


# =====================================================================
#  AI TABRIK MONTAJI: ovozni 3 qismga ajratib, har biriga alohida fon
#  musiqa qo'yadi va oxirida qo'shiq ulaydi.
# =====================================================================
async def pauzalar(path, shovqin_db=None, min_sek=0.35):
    """Ovozdagi jimlik joylari: [(boshi, oxiri), ...]. Chegara ovoz balandligiga moslanadi."""
    if shovqin_db is None:
        _, e = await ishga(["-i", path, "-af", "volumedetect", "-f", "null", "-"], timeout=300)
        mv = re.search(r"mean_volume: (-?\d+\.?\d*) dB", e)
        shovqin_db = max(-55.0, min(-22.0, (float(mv[1]) if mv else -20.0) - 16))
    _, err = await ishga(["-i", path, "-af", f"silencedetect=noise={shovqin_db}dB:d={min_sek}",
                          "-f", "null", "-"], timeout=300)
    boshlar = [float(x) for x in re.findall(r"silence_start: (-?\d+\.?\d*)", err)]
    oxirlar = [float(x) for x in re.findall(r"silence_end: (\d+\.?\d*)", err)]
    pz = [(max(0.0, b), o) for b, o in zip(boshlar, oxirlar)]
    return [p for p in pz if p[1] - p[0] < 30]   # butun fayl "jim" deb topilsa — e'tiborsiz


def oddiy_chegaralar(dur, pz):
    """AI ishlamasa: tanishuv va 2-qism tugashini eng uzun pauzalardan topadi."""
    def eng_uzun(a, b):
        nomzod = [p for p in pz if a * dur <= (p[0] + p[1]) / 2 <= b * dur]
        if not nomzod:
            return None
        p = max(nomzod, key=lambda p: p[1] - p[0])
        return (p[0] + p[1]) / 2
    t1 = eng_uzun(0.08, 0.38) or dur * 0.22
    t2 = eng_uzun(max(0.42, t1 / dur + 0.1), 0.85) or dur * 0.62
    return t1, t2


async def pcm_oqi(path):
    """Ovozni 16 kHz mono raqamlarga aylantiradi (numpy int16)."""
    import numpy as np
    xom = path + ".pcm"
    kod, _ = await ishga(["-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", xom], timeout=300)
    if kod != 0:
        raise MontajXato("Ovozni o'qib bo'lmadi.")
    x = np.fromfile(xom, dtype=np.int16)
    os.remove(xom)
    return x


def _kuch(pcm, qadam=320):
    """Har 20 ms uchun ovoz balandligi (dB)."""
    import numpy as np
    n = len(pcm) // qadam
    e = np.empty(n)
    for i in range(0, n, 3000):                    # 1 daqiqadan: tez va xotirani kam oladi
        x = pcm[i * qadam:min(n, i + 3000) * qadam].astype(np.float32).reshape(-1, qadam)
        e[i:i + 3000] = 20 * np.log10(np.sqrt((x * x).mean(axis=1)) + 1)
    return e


def bolaklar(pcm):
    """Nutqni pauzalardan 1.2-9 soniyalik bo'laklarga ajratadi: [(boshi, oxiri), ...]. Shovqinga o'zi moslashadi."""
    import numpy as np
    e = _kuch(pcm)
    if len(e) < 60:
        return [(0.0, len(pcm) / 16000)]
    e = np.convolve(e, np.ones(5) / 5, "same")
    past, baland = np.percentile(e, 8), np.percentile(e, 90)
    jim = e < past + (baland - past) * 0.3
    bl, i, n = [], 0, len(e)
    while i < n:                                   # nutqli bo'laklar (0.24 s dan qisqa jimlik — bo'lak ichida)
        if jim[i]:
            i += 1
            continue
        k = o = i
        while k < n and k - o < 12:
            if not jim[k]:
                o = k
            k += 1
        bl.append([i, o + 1]); i = k
    natija = []
    for a, o in bl:                                # uzun bo'lak — eng sokin joyidan bo'linadi
        while o - a > 450:
            c = a + 150 + int(np.argmin(e[a + 150:a + 450]))
            natija.append([a, c]); a = c
        natija.append([a, o])
    birga = []
    for x in natija:                               # juda qisqasi — oldingisiga
        if birga and (x[1] - x[0] < 60 or birga[-1][1] - birga[-1][0] < 60) and x[1] - birga[-1][0] <= 450 and x[0] - birga[-1][1] < 40:
            birga[-1][1] = x[1]
        else:
            birga.append(x)
    return [(max(0, a - 4) * 0.02, min(n, o + 4) * 0.02) for a, o in birga] or [(0.0, n * 0.02)]


def wav_bolak(pcm, a, o):
    import io
    import wave
    f = io.BytesIO()
    with wave.open(f, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(pcm[int(a * 16000):int(o * 16000)].tobytes())
    return f.getvalue()


def yolak_qosh(manba, jami, sifat, out, jarayon=None):
    """Tayyor yo'laklarni [(pcm fayl, boshlanish soniyasi, balandlik)] 2 soniyadan bo'laklab qo'shadi va MP3 qiladi.
    Xotira tabrik uzunligiga bog'liq emas (ffmpeg'ning amix filtri uzun montajda yuzlab MB yig'ib qo'yardi)."""
    import numpy as np
    SR, B = 44100, 88200
    n = int(round(jami * SR))
    ochiq = [(open(f, "rb"), int(round(t * SR)), bal, os.path.getsize(f) // 4) for f, t, bal in manba]
    p = subprocess.Popen([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-",
                          "-af", "alimiter=limit=0.89:level=disabled", "-c:a", "libmp3lame", "-b:a", sifat, out],
                         stdin=subprocess.PIPE, stderr=subprocess.PIPE, preexec_fn=past(5))
    try:
        for a in range(0, n, B):
            m = min(B, n - a)
            x = np.zeros((m, 2), np.float32)
            for f, bosh, bal, uzun in ochiq:
                i, k = max(a, bosh), min(a + m, bosh + uzun)
                if k > i:
                    f.seek((i - bosh) * 4)
                    x[i - a:k - a] += np.frombuffer(f.read((k - i) * 4), np.int16).reshape(-1, 2).astype(np.float32) * (bal / 32768)
            p.stdin.write(x.tobytes())
            if jarayon and (a // B) % 15 == 0:
                jarayon(a / n)
        p.stdin.close()
    except BrokenPipeError:
        pass
    finally:
        for f in ochiq:
            f[0].close()
    err = p.stderr.read().decode("utf-8", "ignore")
    if p.wait() != 0:
        raise RuntimeError(err[-200:])


# ---------------- Ovozga studiya ishlovi ----------------
# Namuna: professional montajchi qilgan tabrikning o'lchovi. Pastki tovushlar to'laroq, 2-3 kHz (quloqqa qattiq joyi) yumshoqroq,
# yuqorisi tiniq; balandlik ~ -13 LUFS, cho'qqilar cheklangan. Yozuvning o'z tembri ham o'lchanib, namunaga yaqinlashtiriladi.
STUDIYA_LUFS = -13.5
TEMBR = [  # (chastota chegarasi dan, gacha, namuna yozuvning spektri dB, tuzatish dB: siqishdan keyin montajchinikidek chiqadigan qilib o'lchangan)
    (60, 90, -14.1, -0.4), (90, 130, -15.4, 0.0), (130, 190, -3.0, 0.0), (190, 280, 8.0, 0.3), (280, 400, 2.4, 0.0), (400, 570, 5.0, 0.2),
    (570, 800, 3.6, 0.4), (800, 1150, -2.1, 0.0), (1150, 1650, -4.0, -1.4), (1650, 2350, -2.4, -3.9), (2350, 3350, -7.6, -4.5),
    (3350, 4800, -16.4, -2.7), (4800, 6800, -25.0, 0.0), (6800, 9700, -30.5, 1.8), (9700, 13500, -30.4, 1.6), (13500, 18000, -36.3, 1.2)]


def ovoz_tahlil(pcm_fayl, SR=44100):
    """Nutqning balandligi (dB), pauzadagi shovqin (dB) va tembri (TEMBR oraliqlari bo'yicha dB)."""
    import numpy as np
    x = np.memmap(pcm_fayl, np.int16, "r")
    N = 4096
    m = len(x) // N
    e = np.array([float((x[i * N:(i + 1) * N].astype(np.float32) ** 2).mean()) for i in range(m)]) / 32768 ** 2 + 1e-12
    bor = e[e > 1e-9]                                  # butunlay raqamli jimlik hisobga olinmaydi
    if len(bor) < 10:
        return None
    kuchli = np.where(e > np.percentile(bor, 95) / 100)[0]
    jim = e[e < np.percentile(bor, 95) / 1000]
    qadam = max(1, len(kuchli) // 1500)
    oyna, S = np.hanning(N), np.zeros(N // 2 + 1)
    for i in kuchli[::qadam]:
        S += np.abs(np.fft.rfft(x[i * N:(i + 1) * N] / 32768 * oyna)) ** 2
    f = np.fft.rfftfreq(N, 1 / SR)
    t = [10 * float(np.log10(S[(f >= a) & (f < b)].mean() + 1e-12)) for a, b, *_ in TEMBR]
    orta = sum(t[5:10]) / 5
    shovqin = 10 * float(np.log10(np.median(jim))) if len(jim) >= 5 else 10 * float(np.log10(np.percentile(bor, 3)))
    return 10 * float(np.log10(np.percentile(bor, 80))), shovqin, [v - orta for v in t]


def tembr_filtri(tembr, toza=True):
    """Yozuv tembridan namunadagi tembrga olib boradigan ekvalayzer."""
    nuqta = []
    for (a, b, namuna, odam), v in zip(TEMBR, tembr):
        farq = namuna - v
        if a < 350:                                    # pastki tovushlar har kimda har xil (erkak, ayol) — ozgina tuzatiladi
            g = odam + max(-2.5, min(2.5, 0.25 * farq))
        else:
            g = odam + max(-5.0, min(5.0 if toza or a < 4800 else 0.0, 0.6 * farq))
        nuqta.append(f"entry({(a * b) ** 0.5:.0f},{max(-6.0, min(8.0 if toza else 4.0, g)):.1f})")
    return "firequalizer=gain_entry='" + ";".join(nuqta) + "':delay=0.02:zero_phase=on"


def shovqin_tozala(kirish, chiqish, eng_past=0.3, pauza=0.0, SR=44100):
    """Doimiy shovqinni (xona, shamollatkich, telefon) bijirlatmasdan pasaytiradi. kirish/chiqish — s16 mono PCM.
    Har chastotaning shovqini jim joylardan o'lchanadi; pasaytirish kadrlararo silliqlanadi va eng_past dan tushmaydi — qoldiq shovqin
    tekis, tabiiy qoladi. pauza — uzun pauzalarda qo'shimcha ohista pasayish (0..1, 0 — yo'q)."""
    import numpy as np
    x = np.memmap(kirish, np.int16, "r")
    N, H = 2048, 512
    w = np.sqrt(np.hanning(N + 1)[:N]).astype(np.float32)
    n = max(0, (len(x) - N) // H + 1)
    if n < 40:
        return False

    def spektr(a, b):
        q = np.lib.stride_tricks.sliding_window_view(np.asarray(x[a * H:(b - 1) * H + N], np.float32), N)[::H] * w
        return np.fft.rfft(q, axis=1).astype(np.complex64)
    f = np.fft.rfftfreq(N, 1 / SR)
    b_ = (f > 200) & (f < 5000)
    e = np.empty(n, np.float32)
    for a in range(0, n, 256):
        e[a:a + 256] = 10 * np.log10((np.abs(spektr(a, min(n, a + 256))[:, b_]) ** 2).sum(1) + 1)
    bor = e[e > 20]                                    # raqamli jimlik emas
    if len(bor) < 40:
        return False
    jim = np.where((e > 20) & (e <= np.percentile(bor, 12)))[0]
    S, k_ = np.zeros(len(f)), 0
    for i in jim[:: max(1, len(jim) // 600)]:
        S += np.abs(spektr(i, i + 1)[0]) ** 2; k_ += 1
    S = np.convolve(np.pad(S / k_, 2, "edge"), np.ones(5) / 5, "valid") * 1.25 + 1
    # pauza egri chizig'i: nutq tugab 0.35 s o'tgach ohista pasayadi, nutqdan sal oldin ochiladi (so'z boshini kesmaydi)
    past = None
    if pauza:
        nutq = e > (np.percentile(bor, 90) + np.percentile(bor, 12)) / 2 - 6
        ochiq = np.convolve(nutq, np.ones(2 * int(0.35 * SR / H) + 1), "same") > 0
        o = np.hanning(2 * int(0.22 * SR / H) + 3); past = 1 - pauza * (1 - np.convolve(np.pad(ochiq.astype(float), len(o) // 2, "edge"), o / o.sum(), "valid"))
    G0, oldin, dum = np.ones(len(f), np.float32), np.zeros(len(f), np.float32), np.zeros(N - H, np.float32)
    ys = np.ones(9) / 9
    with open(chiqish, "wb") as c:
        for a in range(0, n, 256):
            X = spektr(a, min(n, a + 256))
            P = (np.abs(X) ** 2 / S).astype(np.float32)                 # signal/shovqin nisbati
            for i in range(len(X)):
                ksi = 0.97 * oldin + 0.03 * np.maximum(P[i] - 1, 0)      # oldingi kadrga tayanib silliq baholanadi: bijirlash chiqmaydi
                ksi = np.maximum(ksi, 0.25 * np.maximum(np.convolve(P[i], ys, "same") - 1.6, 0))      # nutq boshlanganda darrov ochiladi
                g = np.maximum(ksi / (1 + ksi), eng_past)
                oldin = g * g * P[i]
                g = np.convolve(np.pad(g, 2, "edge"), np.ones(5) / 5, "valid")
                G0 = np.where(g > G0, 0.35 * G0 + 0.65 * g, 0.85 * G0 + 0.15 * g)
                X[i] *= G0 * (past[a + i] if past is not None else 1)
            Y = np.fft.irfft(X, N, axis=1).astype(np.float32) * w
            y = np.zeros(len(X) * H + N - H, np.float32)
            y[:N - H] = dum
            for i in range(len(X)):
                y[i * H:i * H + N] += Y[i]
            dum = y[len(X) * H:].copy()
            c.write(np.clip(y[:len(X) * H] / 2, -32767, 32767).astype(np.int16).tobytes())       # oyna^2 yig'indisi (4 marta qoplash) = 2
        c.write(np.clip(dum / 2, -32767, 32767).astype(np.int16).tobytes())
    return True


async def studiya(ovoz, papka, fmt, sher=False):
    """Ovozni professional tabrikdek qiladi -> (tayyorlangan fayl, yakuniy filtr). Bo'lmasa (None, filtr) — asl ovoz ishlatiladi."""
    try:
        xom, tayyor = os.path.join(papka, "studiya.pcm"), os.path.join(papka, "studiya.wav")
        kod, _ = await ishga(["-i", ovoz, "-vn", "-ac", "1", "-ar", "44100", "-f", "s16le", xom])
        t = await asyncio.to_thread(ovoz_tahlil, xom) if kod == 0 else None
        manba = ["-i", ovoz]
        if t and (t[0] - t[1] < 38 or sher):           # shovqin haqiqatan bor bo'lsagina, o'lchab va silliq tozalanadi
            sof = os.path.join(papka, "sof.pcm")
            if await asyncio.to_thread(shovqin_tozala, xom, sof, 0.28 if t[0] - t[1] < 28 else 0.4, 0.4 if sher else 0.0):
                manba = ["-f", "s16le", "-ar", "44100", "-ac", "1", "-i", sof]
        if os.path.exists(xom):
            os.remove(xom)
        if t:
            daraja, shovqin, tembr = t
            snr = daraja - shovqin
            z = [fmt, "highpass=f=65"]
            z.append(tembr_filtri(tembr, snr >= 38))
            if sher:                                   # she'r o'qish: iliqroq ovoz, yumshoq «s/sh»
                z += ["equalizer=f=220:t=q:w=0.8:g=1.8", "equalizer=f=3000:t=q:w=1:g=-1", "deesser=i=0.3:m=0.5:f=0.5"]
            z.append(f"volume={max(-20.0, min(40.0, -20 - daraja)):.2f}dB")
            z += [
                  "acompressor=threshold=-19dB:ratio=2:attack=8:release=140:knee=6"]
            _, err = await ishga(manba + ["-vn", "-af", ",".join(z) + ",ebur128=framelog=quiet", "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", tayyor])
            if manba[0] == "-f":
                os.remove(manba[-1])
            i = re.search(r"I:\s+(-?[\d.]+) LUFS", err[err.rfind("Summary:"):])
            if i and float(i[1]) > -60 and os.path.exists(tayyor):
                log.info("Studiya: nutq %.1f dB, shovqin %.1f dB, tembr %s, I=%s", daraja, shovqin, [round(v, 1) for v in tembr], i[1])
                return tayyor, f"{fmt},atrim=start=0.024,asetpts=PTS-STARTPTS,volume={max(-20.0, min(20.0, STUDIYA_LUFS - float(i[1]))):.2f}dB,alimiter=limit=0.84:attack=4:release=70:level=disabled"
    except Exception:
        log.exception("Studiya ishlovi")
    I, choqqi = await balandlik(ovoz, fmt)
    return None, f"{fmt},volume={max(-20.0, min(24.0, STUDIYA_LUFS - I)) if I is not None else 0.0:.2f}dB,alimiter=limit=0.84:attack=4:release=70:level=disabled"


# «Exo va nafislik»: ovozning o'zi tiniq qoladi, zal aks-sadosi va so'nib boruvchi exo esa alohida yo'lak bo'lib ostidan qo'shiladi.
EXO_KUCH = 0.34                          # aks-sado balandligi ovozga nisbatan (~ -9 dB)


def exo_zal(SR=44100, exo_bor=True):
    """Katta zal aks-sadosi (2.2 s) + chap-o'ngdan almashib so'nadigan 3 ta exo -> impuls (n, 2)."""
    import numpy as np
    n, g = int(2.4 * SR), np.random.default_rng(7)
    t = np.arange(n) / SR
    chast = np.fft.rfftfreq(n, 1 / SR)
    zal = np.zeros((n, 2))
    for k in range(2):
        for a, o, rt in ((180, 900, 2.2), (900, 3000, 1.9), (3000, 7500, 1.1)):      # yuqori tovushlar tezroq so'nadi — tabiiy zal
            q = np.fft.rfft(g.standard_normal(n))
            q[(chast < a) | (chast >= o)] = 0
            zal[:, k] += np.fft.irfft(q, n) * 10 ** (-3 * t / rt)
    kirish = np.clip((t - 0.028) / 0.03, 0, 1)                                        # so'z avval toza eshitiladi, aks-sado sal keyin
    zal *= kirish[:, None]
    zal /= np.sqrt((zal ** 2).sum(0))
    exo = np.zeros((n, 2))
    for vaqt_, bal, chap, ong in ((0.30, 1.0, 1.0, 0.55), (0.60, 0.5, 0.55, 1.0), (0.90, 0.25, 1.0, 0.55)):
        m = int(0.004 * SR)                                                           # yumshoq (keskin emas) qaytish
        x = np.hanning(m); x /= np.sqrt((x ** 2).sum()) * 3.2
        i = int(vaqt_ * SR)
        exo[i:i + m, 0] += x * bal * chap
        exo[i:i + m, 1] += x * bal * ong
    return (zal * 0.8 + (exo if exo_bor else 0)).astype(np.float32)


def exo_yolak(ovoz_pcm, chiqish, exo_bor=True, kuch=None):
    """Tayyor ovoz yo'lagidan (s16 stereo) faqat aks-sado yo'lagini yasaydi -> qo'shiladigan balandlik. Bo'laklab ishlaydi: xotira kam ketadi."""
    import numpy as np
    zal = exo_zal(exo_bor=exo_bor)
    Z, N = len(zal), 1 << 18
    H = N - Z + 1
    q = np.fft.rfft(zal, N, axis=0)
    chast = np.fft.rfftfreq(N, 1 / 44100)
    q *= ((1 / (1 + (160 / np.maximum(chast, 1)) ** 4)) * (1 / (1 + (chast / 6500) ** 4)))[:, None]     # guldurak va vishillash qaytmasin
    q = q.astype(np.complex64)                        # yarim aniqlik yetarli va ikki barobar tez
    dum, quruq, ho_l, soni = np.zeros((Z - 1, 2), np.float32), 0.0, 0.0, 0
    with open(ovoz_pcm, "rb") as f, open(chiqish, "wb") as o:
        while True:
            x = np.frombuffer(f.read(H * 4), np.int16).reshape(-1, 2).astype(np.float32).mean(1)
            if not len(x):
                break
            y = np.fft.irfft(np.fft.rfft(x, N)[:, None] * q, N, axis=0)
            y[:Z - 1] += dum
            dum = y[len(x):len(x) + Z - 1].copy()
            y = y[:len(x)] * 0.5
            quruq += float((x.astype(np.float64) ** 2).sum()); ho_l += float((y ** 2).sum()) / 2; soni += len(x)
            o.write(np.clip(y, -32767, 32767).astype(np.int16).tobytes())
        o.write(np.clip(dum * 0.5, -32767, 32767).astype(np.int16).tobytes())
    return (kuch or EXO_KUCH) * min(4.0, (quruq / ho_l) ** 0.5) if ho_l > 0 else 0.0


def gap_boshlari(pcm):
    """Kamida 0.25 s jimlikdan keyin nutq boshlangan lahzalar (soniya)."""
    import numpy as np
    e = _kuch(pcm)
    if len(e) < 60:
        return []
    e = np.convolve(e, np.ones(3) / 3, "same")
    past, baland = np.percentile(e, 8), np.percentile(e, 90)
    nutq, natija, jim = e >= past + (baland - past) * 0.35, [], 99
    for i, x in enumerate(nutq):
        if x and jim >= 12:
            natija.append(i * 0.02)
        jim = 0 if x else jim + 1
    return natija


def vaqt_surilishi(gaplar, boshlar):
    """Matndagi gap boshlari ovozdagi haqiqiy boshlanishlardan qancha surilgan (nutq modeli vaqtni kech/erta beradi). Ishonchsiz bo'lsa — 0."""
    import numpy as np
    if len(gaplar) < 5 or len(boshlar) < 5:
        return 0.0
    g, b = np.array(gaplar), np.array(boshlar)

    def mos(d):
        return float(np.clip(1 - np.abs(g[:, None] + d - b[None, :]).min(1) / 0.2, 0, 1).sum())
    nol = mos(0.0)
    d = max(np.arange(-2.0, 2.01, 0.05), key=lambda x: mos(x) - abs(x) * 0.02 * len(g))
    return round(float(d), 2) if abs(d) >= 0.1 and mos(d) >= 0.5 * len(g) and mos(d) > nol * 1.4 + 0.5 else 0.0


async def musiqa_kirishi(path):
    """Musiqa to'liq yangray boshlaydigan joy (soniya): 2- va 3-musiqa sokin kirishidan emas, to'liq chalinadigan joyidan boshlanadi."""
    import numpy as np
    qisqa = path + ".bosh.wav"
    kod, _ = await ishga(["-t", "75", "-i", path, "-vn", "-ac", "1", "-ar", "16000", qisqa], timeout=120)
    if kod != 0:
        return 0.0
    e = _kuch(await pcm_oqi(qisqa))
    os.remove(qisqa)
    if len(e) < 1000:
        return 0.0
    e = 10 * np.log10(np.convolve(10 ** (e / 10), np.ones(25) / 25, "valid"))      # 0.5 soniyalik o'rtacha balandlik
    keyin = np.convolve(e, np.ones(300) / 300, "valid")            # keyingi 6 soniyaning o'rtachasi
    m = np.percentile(e, 60)
    yetdi = np.where((e[:len(keyin)] >= m - 5) & (keyin >= m - 5))[0]
    t = float(yetdi[0]) * 0.02 if len(yetdi) else 0.0
    return round(t, 2) if 0.3 < t <= 45 else 0.0


def nutq_boshi(pcm, t, keyingi=None):
    """Matndagi so'z vaqti pauza ustiga tushib qolgan bo'lsa (nutq modeli so'zni pauzadan boshlab cho'zib yuboradi), so'z haqiqatda
    yangraydigan lahzani topadi. Musiqa pauza boshida emas, aynan yangi gap oldidan almashishi uchun."""
    import numpy as np
    e = _kuch(pcm)
    if len(e) < 100:
        return t
    e = np.convolve(e, np.ones(3) / 3, "same")
    chegara = np.percentile(e, 90) - 17                # nutq balandligidan 17 dB past — nafas, shovqin, aks-sado
    nutq = e >= chegara
    i = min(int(t * 50), len(e) - 10)
    if nutq[i:i + 10].mean() >= 0.5:                   # shu lahzada chindan gapirilyapti
        return t
    for k in range(i, min(len(e) - 10, i + 200)):      # keyingi 4 soniyada nutq boshlanadigan joy
        if nutq[k] and nutq[k:k + 10].mean() >= 0.6:
            # matndagi keyingi so'zdan ham o'tib ketgan bo'lsa — bu pauza emas, sekin aytilgan so'z: joyi o'zgarmaydi
            return max(t, k * 0.02) if keyingi is None or k * 0.02 <= keyingi + 0.3 else t
    return t


def almashish(pcm, oldingi_oxiri, soz_boshi, keyingi=None):
    """Musiqa almashadigan aniq lahza: oldingi so'z tugagan, yangi qismning birinchi so'zi hali boshlanmagan joy."""
    import numpy as np
    h = _kuch(pcm)
    if len(h) >= 100:
        h = np.convolve(h, np.ones(3) / 3, "same")
        nutq = h >= np.percentile(h, 90) - 17

        def gap(t, kech):
            """Ovozning o'zidan: t yaqinida jimlikdan keyin nutq boshlangan eng yaqin lahza (matn vaqti sal xato bo'lsa ham aniq joy)."""
            i = max(6, int(max(oldingi_oxiri - 0.1, t - 0.6) * 50))
            b = [k for k in range(i, min(len(h) - 8, int((t + kech) * 50)))
                 if nutq[k] and not nutq[k - 5:k].any() and nutq[k:k + 8].mean() >= 0.6]
            return max(0.0, min(b, key=lambda k: abs(k * 0.02 - t)) * 0.02 - 0.06) if b else None
        x = gap(soz_boshi, 0.2)
        if x is None:
            soz_boshi = nutq_boshi(pcm, soz_boshi, keyingi)
            x = gap(soz_boshi, 0.35)
        if x is not None:
            return x
    quyi, yuqori = max(oldingi_oxiri - 0.1, soz_boshi - 0.6, 0.0), soz_boshi + 0.1
    i, k = int(quyi * 50), int(yuqori * 50) + 1
    e = _kuch(pcm[i * 320:k * 320])
    if len(e) < 3:
        return soz_boshi
    e = np.convolve(np.pad(e, 1, "edge"), np.ones(3) / 3, "valid")
    jim = np.where(e <= e.min() + 4)[0]            # sokin joylarning so'zga eng yaqini
    return max(0.0, min(soz_boshi, (i + int(jim[-1])) * 0.02 - 0.15) if len(jim) > 8 else (i + int(np.argmin(e))) * 0.02)


async def balandlik(path, filtr):
    """O'rtacha balandlik (LUFS) va eng baland nuqta (dBFS) -> (I, cho'qqi) yoki (None, None)."""
    _, err = await ishga(["-i", path, "-vn", "-af", filtr + ",ebur128=peak=true:framelog=quiet", "-f", "null", "-"], timeout=300)
    x = err[err.rfind("Summary:"):] if "Summary:" in err else ""
    i, c = re.search(r"I:\s+(-?[\d.]+) LUFS", x), re.search(r"Peak:\s+(-?[\d.]+) dBFS", x)
    return (float(i[1]), float(c[1])) if i and c and float(i[1]) > -60 else (None, None)


# Fon musiqa butun tabrik davomida bir tekis, ovozdan ~17 dB past («orta»),
# gapirilganda ham, pauzada ham o'zgarmaydi (pasayib-ko'tarilmaydi).
# Musiqaning past joylari ko'tariladi (12 dB gacha): butun qism davomida bir xil, to'liq eshitilib turadi.
TEKIS = "dynaudnorm=f=500:g=15:p=0.9:m=4:r=0.12"
SOZ_FON = {"past": 0.1, "orta": 0.14, "baland": 0.2}


async def ai_tabrik(ovoz, musiqalar, qoshiq, papka, chegara_fn=None, qoshiq_max=240, jarayon=None, sozlama=None, boshlangich=None):
    """
    boshlangich — boshlang'ich musiqa: tabrikdan (va uning musiqali kirishidan) oldin to'liq chalinadi
    ovoz       — yozilgan tabrik (audio yoki video)
    musiqalar  — async fn(toifa, qism turlari) -> (fayllar, har bir qismga fayl raqami) yoki tayyor ro'yxat: [0] — tanishuv uchun (kayfiyatli), qolganlari keyingi qismlarga navbat bilan
    qoshiq     — qo'shiq fayli, None, yoki async fn(toifa, tahlil) -> (fayl, nom) — AI aniqlagan toifa bo'yicha tanlash
    chegara_fn — async (ovoz_path, dur, jarayon) -> {"qismlar": [{tur, bosh}], izoh, toifa} | None (vaqtlar aniq, so'z chegarasida)
    jarayon    — fn(foiz, matn) — bajarilish foizi
    sozlama    — {"fon": past|orta|baland, "qoshiq_max": soniya, "exo": bool}
    """
    soz = sozlama or {}
    j = jarayon or (lambda f, m: None)
    qoshiq_max = int(soz.get("qoshiq_max") or qoshiq_max)
    m = await malumot(ovoz)
    if not m["audio"]:
        raise MontajXato("Yuklangan faylda ovoz yo'q.")
    dur = m["dur"]
    if dur < 6:
        raise MontajXato("Ovoz juda qisqa. Kamida 6 soniyalik tabrik yuklang.")
    if not musiqalar:
        raise MontajXato("Avval «Mening profilim → Fon musiqalarim» bo'limiga fon musiqa yuklang.")
    fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    async def ishlov_fn():
        async with ISHLOV:
            return await studiya(ovoz, papka, fmt)
    ishlov = asyncio.create_task(ishlov_fn())      # AI kutilayotgan paytda ovozga ishlov beriladi
    izoh, usul, toifa, t = "", "pauza", "", None
    chegaralar, turlar = [], ["tabrik"]
    if chegara_fn:
        j(12, "Sun'iy intellekt ovozni tinglamoqda")
        try:
            t = await chegara_fn(ovoz, dur, j)
        except Exception:
            log.exception("AI tahlil")
        usul = "ai" if t else "xato"
        if t:
            izoh, toifa = t.get("izoh", ""), t.get("toifa", "")
            turlar = [t["qismlar"][0]["tur"]]
            for q in t["qismlar"][1:]:
                chegaralar.append(q["bosh"]); turlar.append(q["tur"])
    if not t and dur >= 12:                        # AI yo'q yoki javob bermadi: bitta musiqa qolmasin — eng uzun pauzalardan 3 qismga
        j(12, "Ovozdagi pauzalar aniqlanmoqda")
        chegaralar, turlar = list(oddiy_chegaralar(dur, await pauzalar(ovoz))), ["tanishuv", "tabrik", "tilak"]

    # nutq haqiqatda tugaydigan lahza (yozuv oxiridagi jimlik hisobga olinmaydi)
    tugash = dur
    try:
        tugash = min(dur, (await asyncio.to_thread(bolaklar, await pcm_oqi(ovoz)))[-1][1])
        soz_oxiri = float((t or {}).get("nutq_oxiri") or 0)
        if soz_oxiri and 1.5 < tugash - soz_oxiri < 5:  # so'zdan sal keyingi tovush — shovqin yoki tugma ovozi (ko'p bo'lsa — nutq, kesmaymiz)
            tugash = min(dur, soz_oxiri + 0.2)
    except Exception:
        log.exception("Nutq oxiri")

    q_nom = ""
    if callable(qoshiq):
        j(38, "Mos qo'shiq tanlanmoqda")
        qoshiq, q_nom = await qoshiq(toifa, t or {})

    # Ovozdan oldin ~5 s faqat musiqa; qo'shiq esa tabrik tugashidan 1.5 s oldin ovoz ustiga kiradi
    L, TAIL, X = 5.0, 1.2, 1.0            # musiqali kirish, oxirgi dum, musiqalar ustma-ust o'tishi (soniya)
    USTIDAN = 1.5                          # qo'shiq oxirgi so'zlardan shuncha soniya oldin, ovoz ustiga kiradi
    q_bosh = L + max(1.0, tugash - USTIDAN)
    oxir = (L + tugash + 0.4) if qoshiq else dur + L + TAIL
    nuqtalar = [0.0] + [c + L for c in chegaralar] + [oxir]
    qismlar = [(nuqtalar[i], nuqtalar[i + 1]) for i in range(len(nuqtalar) - 1)]
    N = len(qismlar)
    # har bir qismga musiqa: 1-qism — kayfiyatli (ro'yxat boshida), qolganlari navbat bilan, yonma-yon takrorlanmasin
    if callable(musiqalar):                # musiqa har bir qism turi va tabrik kimga atalganiga qarab tanlanadi
        j(43, "Fon musiqalar tanlanmoqda")
        musiqalar, tanlov = await musiqalar(toifa, [turlar[i] if i < len(turlar) else "tabrik" for i in range(N)])
    else:
        tanlov = [0]
        qolgan = list(range(1, len(musiqalar))) or [0]
        for i in range(1, N):
            k = qolgan[(i - 1) % len(qolgan)]
            if k == tanlov[-1] and len(musiqalar) > 1:
                k = next(x for x in range(len(musiqalar)) if x != tanlov[-1])
            tanlov.append(k)

    # musiqalar boshidagi/oxiridagi jimlikni olib tashlaymiz — o'tishda "teshik" qolmasin
    j(45, "Fon musiqalar tayyorlanmoqda")
    tozalar, tayyor = {}, {}                           # tayyor — oldindan tekislab qo'yilganlari
    for k in sorted(set(tanlov)):
        tayyor[k] = kesh_ol(musiqalar[k], "fon")
        tozalar[k] = tayyor[k][0] if tayyor[k] else await jimlikni_kes(musiqalar[k], os.path.join(papka, f"toza{k}.m4a"))
    sokin = {}
    for k in sorted(set(tanlov[1:])):
        if tayyor[k]:
            sokin[k] = tayyor[k][1]["kirish"]
            continue
        try:
            sokin[k] = await musiqa_kirishi(tozalar[k])
        except Exception:
            log.exception("Musiqa kirishi")
    q_dur = 0.0
    if qoshiq:
        q_tayyor = kesh_ol(qoshiq, "qoshiq", qoshiq_max)
        if q_tayyor:
            qoshiq, q_dur = q_tayyor[0], q_tayyor[1]["dur"]
        else:
            qoshiq = await jimlikni_kes(qoshiq, os.path.join(papka, "toza_q.m4a"), max_sek=qoshiq_max)
            q_dur = (await malumot(qoshiq))["dur"] or qoshiq_max
    b_dur = 0.0
    if boshlangich:
        boshlangich = await jimlikni_kes(boshlangich, os.path.join(papka, "toza_b.m4a"))
        b_dur = (await malumot(boshlangich))["dur"] or 0.0
        if b_dur < 1:
            raise MontajXato("Boshlang'ich musiqa juda qisqa yoki bo'sh. Sozlamalarda boshqasini yuklang.")

    j(47, "Ovozga studiya ishlovi berilmoqda")
    ishlangan, filtr0 = await ishlov
    moslik = 10 ** ((STUDIYA_LUFS + 16) / 20)          # musiqa va qo'shiq ovoz balandligiga moslanadi
    # Har bir yo'lak alohida, birin-ketin tayyorlanadi va diskda turadi: [(ffmpeg kirishi, filtr, boshlanishi, balandligi)]
    yolaklar = [(["-i", ishlangan or ovoz], filtr0, L, 1.0)]
    G = round(SOZ_FON.get(soz.get("fon"), SOZ_FON["orta"]) * moslik, 4)       # musiqa balandligi: butun davomida bir tekis
    for i, (a, b) in enumerate(qismlar):
        # keyingi musiqa aynan chegarada (oldingi qismning oxirgi so'zidan keyin) kiradi, oldingisi shu payt so'nadi
        oxirgi = i == N - 1
        bosh = max(0.0, a - 0.08) if i else a     # aynan birinchi so'z bilan birga: erta ham, kech ham emas
        m0 = sokin.get(tanlov[i], 0.0) if i else 0.0
        uzun = (b + (0 if oxirgi else X)) - bosh
        fo = (min(uzun, oxir - q_bosh) if qoshiq else 2.5) if oxirgi else X     # qo'shiq kirganda fon so'nadi
        yolaklar.append((["-stream_loop", "-1", "-i", tozalar[tanlov[i]]],
                         f"{fmt},{'' if tayyor[tanlov[i]] else KESH_FILTR['fon']() + ',aresample=44100,'}atrim={m0:.3f}:{m0 + uzun:.3f},asetpts=PTS-STARTPTS,"
                         f"afade=t=in:st=0:d={0.15 if i else 1.5}:curve=qsin,afade=t=out:st={max(0.0, uzun - fo):.3f}:d={fo:.3f}:curve=qsin", bosh, G))
    if qoshiq:
        # oxirgi so'zlar eshitilib turishi uchun qo'shiq pastroq kirib, ovoz tugagach to'liq kuchiga chiqadi
        yolaklar.append((["-i", qoshiq], f"{fmt},{'' if q_tayyor else KESH_FILTR['qoshiq']() + ',aresample=44100,'}volume={moslik:.3f},atrim=0:{q_dur:.3f},"
                         f"asetpts=PTS-STARTPTS,afade=t=out:st={max(0.0, q_dur - 3):.3f}:d=3,"
                         f"volume='if(lt(t,{USTIDAN}),0.4,min(1,0.4+(t-{USTIDAN})*0.75))':eval=frame", q_bosh, 1.0))
    out = os.path.join(papka, "tabrik_montaj.mp3")
    jami = q_bosh + q_dur if qoshiq else oxir
    sifat = "256k" if jami + b_dur < 590 else "192k"      # fayl 20 MB dan oshmasin — kattasini bot keyin o'qiy olmaydi
    j(50, "Musiqalar ovozga qo'shilmoqda")
    if OGIR.locked():
        j(49, "Boshqa montaj tugashi kutilmoqda")
    async with OGIR:
        manba = []
        for i, (kirish_, filtr, boshi, bal) in enumerate(yolaklar):
            j(50 + int(28 * i / len(yolaklar)), "Musiqalar ovozga qo'shilmoqda")
            xom = os.path.join(papka, f"yolak{i}.pcm")
            kod, err = await ishga(kirish_ + ["-vn", "-af", filtr, "-ar", "44100", "-ac", "2", "-f", "s16le", xom])
            if kod != 0 or not os.path.exists(xom):
                raise MontajXato("Montaj bajarilmadi.\n" + "\n".join(err.strip().splitlines()[-3:])[-300:])
            manba.append((xom, boshi, bal))
            if i == 0 and ishlangan:
                os.remove(ishlangan)                   # diskda joy band qilmasin
            if i == 0 and soz.get("exo"):
                j(52, "Ovozga exo va nafislik berilmoqda")
                try:
                    aks = os.path.join(papka, "exo.pcm")
                    manba.append((aks, boshi, await asyncio.to_thread(exo_yolak, xom, aks)))
                except Exception:                      # exo chiqmasa ham montaj to'xtamasin
                    log.exception("Exo")
        try:
            await asyncio.to_thread(yolak_qosh, manba, jami, sifat, out, lambda p: j(78 + int(p * 17), "Musiqalar ovozga qo'shilmoqda"))
        except Exception as e:
            log.exception("Aralashtirish")
            raise MontajXato("Montaj bajarilmadi. " + str(e)[-200:])
        finally:
            for x in manba:
                os.remove(x[0])
    B = 0.0                                # tabrik montaji boshlanadigan vaqt
    if boshlangich:
        # xotira tejash uchun alohida o'tishda: musiqa ohista tugaydi, montaj qayta siqilmasdan ortidan ulanadi
        j(95, "Boshlang'ich musiqa ulanmoqda")
        b_mp3, royxat, birga = (os.path.join(papka, x) for x in ("bosh_q.mp3", "bosh_r.txt", "tabrik_birga.mp3"))
        fo = min(1.5, b_dur / 3)
        kod, err = await ishga(["-i", boshlangich, "-vn", "-af", f"loudnorm=I=-14:TP=-1.5:LRA=11,aresample=44100,afade=t=out:st={b_dur - fo:.3f}:d={fo:.3f}",
                                "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", sifat, "-map_metadata", "-1", b_mp3], timeout=600)
        if kod == 0:
            with open(royxat, "w") as f:
                f.write("file 'bosh_q.mp3'\nfile 'tabrik_montaj.mp3'\n")
            kod, err = await ishga(["-f", "concat", "-safe", "0", "-i", royxat, "-c", "copy", birga], timeout=300)
        if kod != 0 or not os.path.exists(birga):
            raise MontajXato("Boshlang'ich musiqani ulab bo'lmadi. Sozlamalarda boshqasini yuklab ko'ring.")
        os.replace(birga, out)
        B = b_dur
    j(96, "Tayyor fayl yuborilmoqda")
    info_q = [{"tur": turlar[i] if i < len(turlar) else "tabrik", "bosh": B + a, "oxir": B + min(b, dur + L), "mus": tanlov[i]}
              for i, (a, b) in enumerate(qismlar)]
    return out, {"L": L, "qismlar": info_q, "dur": dur, "usul": usul, "izoh": izoh, "qoshiq": bool(qoshiq),
                 "toifa": toifa, "q_nom": q_nom, **{k: (t or {}).get(k) for k in ("sher_izoh", "matn", "model")}}


# ---------------- Shirali ovoz (tajribali boshlovchi uslubi) ----------------
# Bot egasi tanlagan namuna: nafas va ortiqcha pauzalar olinadi, tembr boshlovchinikiga keltiriladi, yuqori tiniqlik tiklanadi.
SH_HZ = [63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600, 2000, 2500, 3150, 4000, 5000, 6300, 8000, 10000, 12500]
SH_NISHON = [-16, -3.5, 4, 5.5, 4.5, 5, 5.5, 3.5, 3.5, 3, 1, -0.5, -1.5, -2, -1, -2, -3.5, -5, -5.5, -8, -10, -13, -15, -18.5]     # dB, 400-3000 Hz ga nisbatan


def matn_qatorlari(matn):
    """She'r matni -> [(bo'g'inlar soni, bandning nechanchi qatori)]: bo'sh qator yangi bandni boshlaydi."""
    natija, joy = [], 0
    for q in str(matn or "").replace("\r", "").split("\n"):
        n = len(re.findall(r"[aeiouаеёиоуўэюяы]", q.lower()))
        if n < 2:                                      # bo'sh qator, raqam, yulduzcha
            joy = 0 if not q.strip() else joy
            continue
        natija.append((n, joy))
        joy += 1
    return natija


def _matnga_moslash(qat, chok, nutq_yig):
    """Matndagi N qatorni ovozdagi choklarga (pauza yoki so'z orasi) eng mos taqsimlaydi -> chok raqamlari yoki None.
    chok: [(oldingisi tugagan kadr, keyingisi boshlangan kadr)]; nutq_yig[k] — k-kadrgacha sof nutq (kadr)."""
    N, C = len(qat), len(chok)
    jami, bogin = float(nutq_yig[-1]), sum(n for n, _ in qat)
    if N < 2 or C < N - 1 or not 2.2 <= bogin / (jami / 100) <= 8:
        return None                                    # matn boshqa she'rniki yoki to'liq o'qilmagan
    joy = [0.0] + [float(nutq_yig[a]) for a, _ in chok] + [jami]
    kut = [jami * n / bogin for n, _ in qat]
    oldin = {0: (0.0, ())}
    for i in range(N):
        yangi = {}
        for j, (narx, yol) in oldin.items():
            for k in ([C + 1] if i == N - 1 else range(j + 1, C + 1)):
                h = (joy[k] - joy[j]) / kut[i]
                if h > 1.9:
                    if i < N - 1:
                        break
                    continue
                if h < 0.5:
                    continue
                pauza = 0.0 if k == C + 1 else min(60, chok[k - 1][1] - chok[k - 1][0]) / 100
                v = narx + 5 * (h - 1) ** 2 - 2.2 * pauza
                if k not in yangi or v < yangi[k][0]:
                    yangi[k] = (v, yol + (k - 1,))
        oldin = yangi
    if C + 1 not in oldin:
        return None
    return oldin[C + 1][1][:-1]


def sher_qatorlari(x, SR=44100, matn=None):
    """O'qilgan yozuv -> qatorlar [(boshi, oxiri)] soniyada. Nafas, chertki va shitirlash qator deb olinmaydi."""
    import numpy as np
    D, N = SR // 100, 2048
    n = max(0, (len(x) - N) // D)
    if n < 60:
        return []
    e, ohang, oyna = np.empty(n), np.empty(n), np.hanning(N)
    aw = np.fft.irfft(np.abs(np.fft.rfft(oyna, 4096)) ** 2)
    kech = np.arange(SR // 400, SR // 70)
    mos = aw[0] / aw[kech]
    for a in range(0, n, 256):                         # har 10 ms: balandlik va ohangdorlik (unli tovush bormi)
        k = np.arange(a, min(n, a + 256))
        y = np.asarray(x[k[0] * D:k[-1] * D + N], np.float32) / 32768
        y = np.lib.stride_tricks.sliding_window_view(y, N)[::D][:len(k)]
        e[k] = 10 * np.log10((y[:, N // 2 - D:N // 2 + D] ** 2).mean(1) + 1e-10)
        c = np.fft.irfft(np.abs(np.fft.rfft(y * oyna, 4096)) ** 2)
        ohang[k] = (c[:, kech] * mos).max(1) / (c[:, 0] + 1e-9)
    e = np.convolve(e, np.ones(3) / 3, "same")
    bal = np.percentile(e[e > np.percentile(e, 50)], 80)
    yug, l, saq, oldin = [], [], [], None              # yug — orasida 0.07 s ham jimlik yo'q bo'laklar
    for i in np.flatnonzero(e > bal - 24):
        if yug and i - yug[-1][1] < 7:
            yug[-1][1] = i + 1
        else:
            yug.append([i, i + 1])
    for a, b in yug:
        # so'z yo'qolishidan ko'ra nafas qolgani yaxshi: faqat aniq nafas/chertki tashlanadi (unlisi yo'q, qisqa, atrofi jim)
        unli, uz = (ohang[a:b] > 0.7).sum() >= 3, b - a
        portlash = oldin is not None and a - oldin <= 16 and 5 <= uz <= 20            # so'z oxiridagi «k, q, t»
        if not (unli or portlash or uz > 65 or (uz > 20 and np.median(e[a:b]) > bal - 8)):
            continue
        saq.append([a, b])
        if l and a - l[-1][1] < 18:
            l[-1][1] = b
        else:
            l.append([a, b])
        oldin = b if unli or uz > 65 else None
    l = [q for q in l if (ohang[q[0]:q[1]] > 0.7).sum() >= 5 and (e[q[0]:q[1]] > bal - 14).sum() >= 8]
    if not l:
        return []
    # so'z oralari: pauzasiz o'qilganda ham qator shu yerdan bo'linadi (ovoz ikki yonidan keskin past joy)
    saq = [q for q in saq if l[0][0] <= q[0] and q[1] <= l[-1][1]]
    atom = []
    for a, b in saq:
        bosh = a
        for m in range(a + 25, b - 25):
            if e[m] < bal - 11 and m - bosh >= 25 and e[m] == e[m - 6:m + 7].min() and e[m - 14:m].max() > e[m] + 9 and e[m + 1:m + 15].max() > e[m] + 9:
                atom.append([bosh, m])
                bosh = m + 1
        atom.append([bosh, b])
    chok = [(p[1], q[0]) for p, q in zip(atom, atom[1:])]
    nutq_yig = np.zeros(n + 1)
    for a, b in atom:
        nutq_yig[a:b] = 1
    nutq_yig = np.concatenate([[0], np.cumsum(nutq_yig)])
    mos = _matnga_moslash(matn, chok, nutq_yig) if matn else None
    if mos is not None:
        ch = [atom[0][0]] + [chok[c][1] for c in mos]
        l = [[a, b] for a, b in zip(ch, [chok[c][0] for c in mos] + [atom[-1][1]])]
    else:
        while len(l) > 1:                              # qisqa bo'lak (bitta so'z) — yonidagi yaqinroq qatorning davomi
            uz = [b - a for a, b in l]
            i = min(range(len(l)), key=lambda q: uz[q])
            chap = l[i][0] - l[i - 1][1] if i else 1e9
            ong = l[i + 1][0] - l[i][1] if i < len(l) - 1 else 1e9
            k = i if ong <= chap else i - 1
            if uz[i] >= 110 or min(chap, ong) > 90 or l[k + 1][1] - l[k][0] > 480:
                break
            l[k:k + 2] = [[l[k][0], l[k + 1][1]]]
        orta, q = float(np.median([b - a for a, b in l])), 0
        orta = min(orta, 330.0) if len(l) > 2 else 260.0
        while q < len(l):                              # qo'shilib ketgan ikki qator o'rtasidagi eng uzun to'xtashdan ajratiladi
            a, b = l[q]
            ich = [(d - c, c, d) for c, d in chok if a + 0.33 * (b - a) < c and d < b - 0.33 * (b - a)]
            if b - a > max(1.65 * orta, 330) and ich:
                yaxshi = max(ich, key=lambda z: min(z[0], 25) - 40 * abs((z[1] + z[2]) / 2 - (a + b) / 2) / (b - a))
                if yaxshi[0] >= 3 or b - a > 2 * orta:
                    l[q:q + 1] = [[a, yaxshi[1]], [yaxshi[2], b]]
                    continue
            q += 1
    natija = []
    for q, (a, b) in enumerate(l):                     # chetlari: yumshoq boshlanish va so'nish kesilib qolmasin
        chek0, chek1 = (l[q - 1][1] + 4 if q else 0), (l[q + 1][0] - 4 if q < len(l) - 1 else n)
        tor0, tor1 = q and a - l[q - 1][1] < 12, q < len(l) - 1 and l[q + 1][0] - b < 12       # pauzasiz chok: qo'shni so'z kirib qolmasin
        while a > chek0 and l[q][0] - a < 8 and e[a - 1] > bal - 36:
            a -= 1
        while b < chek1 and b - l[q][1] < 14 and e[b] > bal - 36:
            b += 1
        siljish = N / 2 / SR                           # kadr o'rtasining vaqti
        natija.append((float(max(0.0, a / 100 + siljish - (0.005 if tor0 else 0.04))), float(min(len(x) / SR, b / 100 + siljish + (0.005 if tor1 else 0.05)))))
    for i in range(1, len(natija)):                    # qo'shni qatorlar ustma-ust tushib, tovush ikki marta eshitilmasin
        if natija[i][0] < natija[i - 1][1]:
            o = (natija[i][0] + natija[i - 1][1]) / 2
            natija[i - 1], natija[i] = (natija[i - 1][0], o), (o, natija[i][1])
    return natija


def _sh_filtr(y, fn, SR=44100):
    import numpy as np
    N = len(y) + 4096
    N = 1 << int(np.ceil(np.log2(N)))
    return np.fft.irfft(np.fft.rfft(y, N) * fn(np.fft.rfftfreq(N, 1 / SR)), N)[:len(y)].astype(np.float32)


def oqish_tezligi(x, qat, SR=44100):
    """Bir soniyada nechta bo'g'in o'qilgani: unlilar cho'qqilari sanaladi (pauzalar hisobga olinmaydi)."""
    import numpy as np
    D, son, vaqt = SR // 100, 0, 0.0
    for a, b in qat:
        y = _sh_filtr(np.asarray(x[int(a * SR):int(b * SR)], np.float32) / 32768, lambda q: 1 / np.sqrt(1 + (250 / np.maximum(q, 1)) ** 8) / np.sqrt(1 + (q / 2600) ** 8))
        e = 10 * np.log10((y[:len(y) // D * D].reshape(-1, D) ** 2).mean(1) + 1e-9)
        g = np.exp(-0.5 * (np.arange(-6, 7) / 2.4) ** 2)
        e = np.convolve(np.pad(e, 6, "edge"), g / g.sum(), "valid")
        chek, past, chq = e.max() - 20, e[0], None
        for v in e:                                    # cho'qqi: oldidagi va keyingi chuqurlikdan kamida 2 dB baland
            if chq is None:
                past = min(past, v)
                if v > past + 2:
                    chq = v
            elif v > chq:
                chq = v
            elif v < chq - 2:
                son += chq > chek
                chq, past = None, v
        son += chq is not None and chq > chek
        nutq = np.flatnonzero(e > chek - 6)
        vaqt += (nutq[-1] - nutq[0] + 1) / 100 if len(nutq) else 0
    return son / vaqt if vaqt else 0.0


SH_TEZ, SH_ENG = 3.85, 0.8               # shundan tez o'qilsa sekinlashtiriladi; ko'pi bilan 1/0.8 = 1.25 barobar (undan ortig'i sun'iy eshitiladi)


def sirgaluvchi(y, SR=44100):
    """«S», «sh», «z» tovushlarini aniq qiladi: har biri unlilarga nisbatan o'z darajasiga keltiriladi, boshqa tovushlarga tegilmaydi."""
    import numpy as np
    D = 220
    m = len(y) // D
    if m < 20:
        return y
    yuq = _sh_filtr(y, lambda q: 1 / np.sqrt(1 + (4000 / np.maximum(q, 1)) ** 12) / np.sqrt(1 + (q / 11000) ** 10))
    past = _sh_filtr(y, lambda q: 1 / np.sqrt(1 + (100 / np.maximum(q, 1)) ** 8) / np.sqrt(1 + (q / 3500) ** 12))
    k = np.ones(5) / 5
    h, l = (np.convolve(10 * np.log10((q[:m * D].reshape(-1, D) ** 2).mean(1) + 1e-10), k, "same") for q in (yuq, past))
    unli = np.percentile(l, 85)
    bor, farq = h > unli - 34, h - l
    s_ = bor & (farq > -6)                             # s, sh, ch: yuqori tovush ustun
    z_ = bor & ~s_ & (farq > -17) & (l > unli - 26) & (l < unli - 1.5)        # z, j: ostida ovoz ham bor
    g = np.zeros(m)
    for tur, nishon, ko_p, kam in ((s_, SH_S, 11.0, -5.0), (z_, SH_Z, 9.0, 0.0)):
        i = np.flatnonzero(tur)
        for q in (np.split(i, np.flatnonzero(np.diff(i) > 3) + 1) if len(i) else []):
            if len(q) >= 5:                            # 25 ms dan qisqasi — chertki yoki portlash
                g[q[0]:q[-1] + 1] = np.clip(nishon - (h[q].max() - unli), kam, ko_p)
    if not g.any():
        return y
    g = np.convolve(g, np.hanning(7) / np.hanning(7).sum(), "same")
    return y + yuq * (10 ** (np.interp(np.arange(len(y)), np.arange(m) * D + D / 2, g) / 20) - 1).astype(np.float32)


SH_S, SH_Z = -5.5, -5.0                  # unlilarga nisbatan dB (siqishdan oldin)


def juft_qatorlar(qat, matn=None):
    """Qaysi qatorlardan keyin juftlik tugaydi (aks-sado va uzunroq pauza joyi) -> raqamlar to'plami."""
    if matn and len(matn) == len(qat):
        oxirgi = [i == len(matn) - 1 or matn[i + 1][1] == 0 for i in range(len(matn))]
        return {i for i, (_, joy) in enumerate(matn) if joy % 2 == 1 or oxirgi[i]}
    uz, son, natija = sorted(b - a for a, b in qat)[len(qat) // 2], 0, set()
    for i, (a, b) in enumerate(qat):
        k = max(1, min(3, round((b - a) / uz)))         # ajratib bo'lmagan ikki qator ikkita deb sanaladi
        if (son + k) // 2 > son // 2 or i == len(qat) - 1:
            natija.add(i)
        son += k
    return natija


def shirali_ovoz(sof, chiqish, snr, matn=None, SR=44100):
    """Tozalangan mono PCM -> boshlovchi uslubidagi ovoz (mono PCM, qatorlari ketma-ket) va qatorlarning yangi joyi."""
    import numpy as np
    x = np.memmap(sof, np.int16, "r")
    qat = sher_qatorlari(x, matn=matn)
    if not qat:
        return None
    juft = juft_qatorlar(qat, matn)
    band = {i for i in range(len(qat) - 1) if matn and len(matn) == len(qat) and matn[i + 1][1] == 0}
    N, S = 4096, np.zeros(2049)
    oyna, f = np.hanning(N), np.fft.rfftfreq(N, 1 / SR)
    orta, spek = (f > 300) & (f < 4000), []
    kadr = [k for a, b in qat for k in range(int(a * SR), int(b * SR) - N, 2048)]
    for k in kadr[:: max(1, len(kadr) // 1200)]:
        spek.append((np.abs(np.fft.rfft(x[k:k + N] / 32768 * oyna)) ** 2).astype(np.float32))
    spek = np.array(spek)
    if len(spek) < 8:
        return None
    kuch = spek[:, orta].sum(1)
    S = spek[kuch > np.percentile(kuch, 60)].mean(0)
    u = np.array([10 * np.log10(S[(f >= c / 1.122) & (f < c * 1.122)].sum() + 1e-14) for c in SH_HZ])
    u -= u[[i for i, c in enumerate(SH_HZ) if 400 <= c <= 3000]].mean()
    d = np.array(SH_NISHON) - u
    yuq = 10.0 if snr >= 34 else 7.0 if snr >= 26 else 4.0                 # shovqinli yozuvda yuqorini ko'p ko'tarish vishillatadi
    for i, c in enumerate(SH_HZ):
        d[i] = max(-9.0, min(d[i], (0.0 if u[i] < -14 else 3.5) if c < 180 else yuq if c > 3500 else min(8.0, yuq + 2)))     # ayol ovozida past tovush yo'q — gulduratilmaydi
    d = np.convolve(np.pad(d, 1, "edge"), [0.22, 0.56, 0.22], "valid")
    lg, dd = np.log([20, 45] + SH_HZ + [16000, 22050]), np.concatenate([[-30, -12], d, [d[-1] - 6, -20]])
    ekv = lambda q: 10 ** (np.interp(np.log(np.maximum(q, 20)), lg, dd) / 20)
    oraliq_f = lambda a, b: (lambda q: 1 / np.sqrt(1 + (a / np.maximum(q, 1)) ** 8) / np.sqrt(1 + (q / b) ** 8))
    daraja, ol = [], lambda q: _sh_filtr(np.asarray(x[int(q[0] * SR):int(q[1] * SR)], np.float32) / 32768, ekv)
    for q in qat:
        y = ol(q)
        daraja.append(float(np.sqrt((y[np.abs(y) > 0.05 * np.abs(y).max()] ** 2).mean())))
    med, joy, t = float(np.median(daraja)), [], 0.0
    with open(chiqish, "wb") as o:
        for i, r in enumerate(daraja):
            y = sirgaluvchi(ol(qat[i])) * (0.11 / med) * min(1.6, max(0.6, (med / r) ** 0.6))          # qatorlar balandligi bir-biriga yaqinlashadi
            m = _sh_filtr(y, oraliq_f(2800, 6500))                                    # telefon yozmagan yuqori tiniqlik o'rtasidan tiklanadi
            h = _sh_filtr(np.tanh(m * 9) * np.abs(m) ** 0.4, oraliq_f(6500, 14500))
            y = y + h * (0.17 if snr >= 26 else 0.09) * float(np.sqrt((m ** 2).mean() / ((h ** 2).mean() + 1e-12)))
            y = 0.75 * y + 0.25 * np.tanh(2.6 * y + 0.25) / 2.2                   # iliqlik
            y = _sh_filtr(y, lambda q: 1 / np.sqrt(1 + (75 / np.maximum(q, 1)) ** 6))
            tor = i < len(qat) - 1 and qat[i + 1][0] - qat[i][1] < 0.06
            f1, f2 = int((0.012 if i and qat[i][0] - qat[i - 1][1] < 0.06 else 0.03) * SR), min(len(y) // 3, int((0.035 if tor else 0.09) * SR))
            y[:f1] *= np.linspace(0, 1, f1); y[-f2:] *= np.linspace(1, 0, f2)
            o.write((np.clip(y, -1, 1) * 32767).astype(np.int16).tobytes())
            joy.append((t, t + len(y) / SR))
            t += len(y) / SR
            if i < len(qat) - 1:                       # har qatordan keyin yengil, juftlikdan keyin sal uzunroq pauza; bandlar orasi kengroq
                oraliq = qat[i + 1][0] - qat[i][1]
                oraliq = 1.1 if oraliq > 1.5 or i in band else max(0.7 if i in juft else 0.5, min(0.9, oraliq))
                o.write(b"\0\0" * int(oraliq * SR))
                t += int(oraliq * SR) / SR
    return joy, oqish_tezligi(x, qat), juft


def qator_aksi(ovoz_pcm, chiqish, qat, juft, dum, SR=44100):
    """Har 2 qatorning oxirgi so'ziga so'nib boruvchi aks-sado (alohida stereo yo'lak). Keyingi qator boshlansa, pasayadi."""
    import numpy as np
    v = np.memmap(ovoz_pcm, np.int16, "r").reshape(-1, 2)
    N = len(v) + int(dum * SR)
    o = np.memmap(chiqish, np.int16, "w+", shape=(N, 2))
    joylar = sorted(juft)
    G, kech = int(4.2 * SR), int(0.55 * SR)
    for i in joylar:
        a, b = qat[i]
        i1 = min(len(v), int(b * SR))
        y = np.asarray(v[max(int(a * SR), i1 - int(1.15 * SR)):i1], np.float32).mean(1)
        D = SR // 50
        if len(y) < D * 20:
            continue
        e = np.convolve((y[:len(y) // D * D].reshape(-1, D) ** 2).mean(1), np.ones(3) / 3, "same")
        q = e[:max(1, len(e) - 25)]
        y = y[int(q.argmin()) * D:]                    # oxirgi so'z: undan oldingi eng jim joydan
        f1 = min(len(y) // 2, int(0.08 * SR))
        y[:f1] *= np.linspace(0, 1, f1)
        y = _sh_filtr(y, lambda q: 1 / np.sqrt(1 + (300 / np.maximum(q, 1)) ** 2) / np.sqrt(1 + (q / 3800) ** 2))
        s0 = i1 - len(y)
        z = np.zeros((min(N - s0, len(y) + G), 2), np.float32)
        for n in range(1, 6):
            p = n * kech
            m = min(len(y), len(z) - p)
            if m > 0:
                z[p:p + m, n % 2] += y[:m] * 0.5 * 0.6 ** (n - 1)
                z[p:p + m, 1 - n % 2] += y[:m] * 0.2 * 0.6 ** (n - 1)
        g = np.ones(len(z) // 441 + 2, np.float32)
        for a2, b2 in qat[i + 1:]:
            g[max(0, int((a2 * SR - s0) / 441) - 5):max(0, int((b2 * SR - s0) / 441))] = 0.38
        g = np.convolve(np.pad(g, 6, "edge"), np.ones(13) / 13, "valid")
        z *= np.interp(np.arange(len(z)), np.arange(len(g)) * 441, g)[:, None]
        so = int(0.3 * SR)
        if len(z) > so:
            z[-so:] *= np.linspace(1, 0, so)[:, None]
        o[s0:s0 + len(z)] = np.clip(o[s0:s0 + len(z)] + z, -32767, 32767).astype(np.int16)
    o.flush()
    return len(joylar)


async def shirali(toza, papka, matn=None):
    """Yozuv -> (tayyor mono WAV, yakuniy filtr, qatorlar) yoki None (bo'lmasa odatdagi studiya ishlovi ishlatiladi)."""
    try:
        xom, sof, bir = (os.path.join(papka, n) for n in ("sh_xom.pcm", "sh_sof.pcm", "sh_bir.pcm"))
        kod, _ = await ishga(["-i", toza, "-ac", "1", "-ar", "44100", "-f", "s16le", xom])
        t = await asyncio.to_thread(ovoz_tahlil, xom) if kod == 0 else None
        if not t:
            return None
        snr = t[0] - t[1]
        if not await asyncio.to_thread(shovqin_tozala, xom, sof, 0.28 if snr < 28 else 0.4, 0.3):
            sof = xom
        natija = await asyncio.to_thread(shirali_ovoz, sof, bir, snr, matn)
        if not natija:
            return None
        joy, tez, juft = natija
        sekin = max(SH_ENG, min(1.0, (SH_TEZ / tez) ** 1.25)) if tez else 1.0
        sekin = 1.0 if sekin > 0.96 else sekin
        joy = [(float(a / sekin), float(b / sekin)) for a, b in joy]
        out = os.path.join(papka, "shirali.wav")
        zanjir = ("[0]" + (f"atempo={sekin:.4f}," if sekin < 1 else "") + "agate=threshold=0.012:ratio=2.2:attack=6:release=160:range=0.18,asplit[a][b];"
                  "[a]acompressor=threshold=-21dB:ratio=3:attack=9:release=110:knee=6:makeup=1.6[a1];"
                  "[b]acompressor=threshold=-34dB:ratio=9:attack=2:release=80:makeup=5[b1];"
                  "[a1][b1]amix=inputs=2:weights='1 0.38':normalize=0,equalizer=f=150:t=q:w=0.8:g=1.2,equalizer=f=3000:t=q:w=1.2:g=1,"
                  "ebur128=framelog=quiet[o]")
        kod, err = await ishga(["-f", "s16le", "-ar", "44100", "-ac", "1", "-i", bir, "-filter_complex", zanjir, "-map", "[o]", "-ar", "44100", "-c:a", "pcm_s16le", out])
        i = re.search(r"I:\s+(-?[\d.]+) LUFS", err[err.rfind("Summary:"):])
        if kod != 0 or not i or float(i[1]) < -60:
            log.error("Shirali ovoz: %s", err[-300:])
            return None
        log.info("Shirali ovoz: %d qator, shovqindan farqi %.0f dB, %.1f bo'g'in/s, sekinlashtirish %.2f", len(joy), snr, tez, sekin)
        return out, f"aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={max(-20.0, min(20.0, STUDIYA_LUFS - float(i[1]))):.2f}dB,alimiter=limit=0.84:attack=4:release=70:level=disabled", joy, juft
    except MontajXato:
        raise
    except Exception:
        log.exception("Shirali ovoz")
        return None


async def sher_oqi(ovoz, musiqa, papka, exo=False, jarayon=None, matn=""):
    """She'r o'qish: telefonda yozilgan ovoz -> boshlovchi uslubidagi shirali ovoz, exo=True bo'lsa har 2 qatorda aks-sado, ostida ta'sirli musiqa
    (gapirilganda biroz pasayadi, pauzalarda ko'tariladi), boshida va oxirida musiqali kirish-chiqish. -> (mp3, ma'lumot)"""
    j = jarayon or (lambda f, m: None)
    j(6, "Yozuv tekshirilmoqda")
    toza = os.path.join(papka, "yozuv.wav")            # brauzer yozgan faylda davomiylik yozilmaydi — avval oddiy WAV
    kod, _ = await ishga(["-i", ovoz, "-vn", "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", toza])
    dur = (await malumot(toza))["dur"] if kod == 0 and os.path.exists(toza) else 0
    if not dur or dur < 3:
        raise MontajXato("Yozuv juda qisqa yoki ovoz yozilmagan. Mikrofonga ruxsat berib, qayta yozing.")
    pcm = await pcm_oqi(toza)
    e = _kuch(pcm)
    import numpy as np
    nutq = await asyncio.to_thread(bolaklar, pcm) if len(e) and np.percentile(e, 98) > -52 and np.percentile(e, 98) - np.percentile(e, 5) > 6 else None
    if not nutq:
        raise MontajXato("Yozuvda ovoz eshitilmadi. Telefonni og'zingizga 15-20 sm yaqin tutib, qayta yozing.")
    a, b = max(0.0, nutq[0][0] - 0.15), min(dur, nutq[-1][1] + 0.35)       # boshidagi va oxiridagi jimlik kesiladi
    kesik = os.path.join(papka, "kesik.wav")
    await ishga(["-i", toza, "-af", f"atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=0.04,afade=t=out:st={max(0.0, b - a - 0.12):.3f}:d=0.12", "-c:a", "pcm_s16le", kesik])
    uzun, L = b - a, 4.0 if musiqa else 0.3
    fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    j(15, "Ovozga studiya ishlovi berilmoqda")
    sh = await shirali(toza, papka, matn_qatorlari(matn)[:200])
    if sh:
        ishlangan, filtr, qator, juft = sh
        uzun = qator[-1][1]
    else:
        ishlangan, filtr = await studiya(kesik, papka, fmt, sher=True)
        qator = [(x - a, min(y, b) - a) for x, y, *_ in nutq]
        juft = juft_qatorlar(qator)
    TAIL = 5.0 if musiqa else 3.2 if exo else 1.6
    jami = L + uzun + TAIL
    if OGIR.locked():
        j(30, "Boshqa montaj tugashi kutilmoqda")
    async with OGIR:
        v, manba = os.path.join(papka, "ovoz.pcm"), []
        kod, err = await ishga(["-i", ishlangan or kesik, "-vn", "-af", filtr, "-ar", "44100", "-ac", "2", "-f", "s16le", v])
        if kod != 0 or not os.path.exists(v):
            raise MontajXato("Ovozni tayyorlab bo'lmadi. Qayta yozib ko'ring.")
        manba.append((v, L, 1.0))
        j(40, "Aks-sado qo'shilmoqda")
        z = os.path.join(papka, "zal.pcm")
        manba.append((z, L, await asyncio.to_thread(exo_yolak, v, z, False, 0.17)))      # ovoz atrofida yengil zal
        if exo:                                        # har 2 qatorning oxirgi so'zi takrorlanib so'nadi
            q = os.path.join(papka, "aks.pcm")
            if await asyncio.to_thread(qator_aksi, v, q, qator, juft, min(4.2, TAIL)):
                manba.append((q, L, 1.0))
        if musiqa:
            j(55, "Fon musiqa moslanmoqda")
            tayyor = kesh_ol(musiqa, "fon")
            m = tayyor[0] if tayyor else await jimlikni_kes(musiqa, os.path.join(papka, "sher_mus.wav"))
            mp = os.path.join(papka, "mus.pcm")
            fg = (f"[0:a]{fmt},{'' if tayyor else KESH_FILTR['fon']() + ',aresample=44100,'}atrim=0:{jami:.3f},asetpts=PTS-STARTPTS,"
                  f"equalizer=f=2000:t=o:w=2:g=-3,afade=t=in:d=1.2:curve=qsin,afade=t=out:st={jami - 4.2:.3f}:d=4.2:curve=qsin[m];"
                  f"[1:a]aformat=sample_fmts=fltp:channel_layouts=stereo,adelay={int(L * 1000)}|{int(L * 1000)},apad[v];"
                  f"[m][v]sidechaincompress=threshold=0.03:ratio=2.2:attack=180:release=900:knee=6[o]")
            kod, err = await ishga(["-stream_loop", "-1", "-i", m, "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", v, "-filter_complex", fg,
                                    "-map", "[o]", "-t", f"{jami:.3f}", "-ar", "44100", "-ac", "2", "-f", "s16le", mp])
            if kod != 0 or not os.path.exists(mp):
                log.error("She'r musiqasi: %s", err[-300:])
                raise MontajXato("Fon musiqani qo'shib bo'lmadi. Boshqa musiqa tanlang.")
            manba.append((mp, 0.0, 0.7))
        out = os.path.join(papka, "sher_montaj.mp3")
        await asyncio.to_thread(yolak_qosh, manba, jami, "256k", out, lambda p: j(70 + int(p * 25), "Yakuniy montaj qilinmoqda"))
    return out, {"dur": jami}


def _jimlik_wav(pcm, chiqish, SR=44100):
    """Stereo s16 fayl -> boshi va oxiridagi jimligi (-45 dB dan past) kesilgan WAV. Butun musiqa xotiraga olinmaydi."""
    import numpy as np
    import wave
    n, D = os.path.getsize(pcm) // 4, SR // 50
    if n < SR:
        return False
    x, chek = np.memmap(pcm, np.int16, "r", shape=(n, 2)), (32768 * 10 ** (-45 / 20)) ** 2
    bor = []
    for a in range(0, n - D + 1, D * 500):
        y = np.asarray(x[a:min(n, a + D * 500)], np.float32)
        y = y[:len(y) // D * D].reshape(-1, D, 2)
        bor.append((y ** 2).mean(1).max(1) > chek)
    i = np.flatnonzero(np.concatenate(bor))
    if not len(i):
        return False
    a, b = max(0, i[0] * D - SR // 20), min(n, (i[-1] + 1) * D + SR // 20)
    with wave.open(chiqish, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(SR)
        for k in range(a, b, SR * 10):
            w.writeframes(np.asarray(x[k:min(b, k + SR * 10)]).tobytes())
    return True


async def jimlikni_kes(kirish, chiqish, max_sek=420):
    """Musiqaning boshidagi va oxiridagi jimlikni kesadi (eng ko'pi max_sek soniya)."""
    chiqish = os.path.splitext(chiqish)[0] + ".wav"        # siqilmagan oraliq fayl: tez tayyor bo'ladi va sifati yo'qolmaydi
    xom = chiqish + ".xom"
    try:
        kod, _ = await ishga(["-t", str(max_sek), "-i", kirish, "-vn", "-ar", "44100", "-ac", "2", "-f", "s16le", xom], timeout=300)
        if kod == 0 and os.path.exists(xom) and await asyncio.to_thread(_jimlik_wav, xom, chiqish):
            return chiqish
    except MontajXato:
        raise
    except Exception:
        log.exception("Jimlikni kesish")
    finally:
        if os.path.exists(xom):
            os.remove(xom)
    return kirish


# ---------------- Tayyorlangan musiqalar ----------------
# Musiqa va qo'shiqni tekislash montajdagi eng og'ir ish edi va har safar qaytadan qilinardi. Endi natijasi (aynan o'sha filtrlar
# bilan, sifati yo'qolmaydigan FLAC) serverda saqlanadi: keyingi montajlar uni tayyor holda oladi.
KESH = os.environ.get("KESH_PAPKA", "/tmp/montajchi_kesh")
KESH_FILTR = {"fon": lambda: f"{TEKIS},loudnorm=I=-16:TP=-2:LRA=11", "qoshiq": lambda: "loudnorm=I=-15:TP=-1.5:LRA=11"}


def _kesh_yol(path, tur, max_sek):
    h = hashlib.sha1(f"1|{tur}|{int(max_sek)}|{KESH_FILTR[tur]()}|".encode())
    with open(path, "rb") as f:
        while q := f.read(1 << 20):
            h.update(q)
    return os.path.join(KESH, "t_" + h.hexdigest()[:32])


def kesh_ol(path, tur, max_sek=420):
    """Tayyorlangan musiqa -> (flac yo'li, {"dur", "kirish"}) yoki None."""
    try:
        y = _kesh_yol(path, tur, max_sek)
        if not os.path.exists(y + ".flac"):
            return None
        with open(y + ".json", encoding="utf-8") as f:
            m = json.load(f)
        os.utime(y + ".flac")                          # yaqinda ishlatilgani oxirida o'chiriladi
        return y + ".flac", m
    except Exception:
        return None


async def kesh_tayyorla(path, tur, papka, max_sek=420):
    """Musiqani oldindan tayyorlab qo'yadi -> True, agar yangi tayyorlangan bo'lsa."""
    y = _kesh_yol(path, tur, max_sek)
    if os.path.exists(y + ".flac"):
        return False
    os.makedirs(KESH, exist_ok=True)
    toza = await jimlikni_kes(path, os.path.join(papka, "kesh.wav"), max_sek)
    m = {"dur": (await malumot(toza))["dur"], "kirish": await musiqa_kirishi(toza) if tur == "fon" else 0.0}
    vaqtincha = os.path.join(papka, "kesh.flac")
    kod, _ = await ishga(["-i", toza, "-vn", "-af", f"aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,{KESH_FILTR[tur]()},aresample=44100",
                          "-ar", "44100", "-ac", "2", "-sample_fmt", "s16", "-c:a", "flac", "-compression_level", "2", vaqtincha])
    if toza != path:
        os.remove(toza)
    if kod != 0 or not m["dur"] or not os.path.exists(vaqtincha):
        return False
    with open(y + ".json", "w", encoding="utf-8") as f:
        json.dump(m, f)
    shutil.move(vaqtincha, y + ".yarim")
    os.replace(y + ".yarim", y + ".flac")
    return True


def vaqt_yoz(s):
    s = max(0, int(round(s)))
    return f"{s // 60}:{s % 60:02d}"


# =====================================================================
#  MUSIQA KAYFIYATI: "kayfiyatli" (quvnoq, kayfiyat ulashadigan) yoki
#  "tasirli" (sokin, mayus, ta'sirlantiradigan). AI bo'lmasa — tovush tahlili.
# =====================================================================
async def kayfiyat_tahlil(path):
    """Ohang tahlili: temp (BPM), zarb aniqligi, yorqinlik -> ('kayfiyatli'|'tasirli', ma'lumot)"""
    import numpy as np
    m = await malumot(path)
    bosh = max(0.0, (m["dur"] or 0) * 0.25 - 5)
    p = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-ss", f"{bosh:.1f}", "-t", "45", "-i", path, "-vn", "-ac", "1",
        "-ar", "11025", "-f", "s16le", "-", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, preexec_fn=past(5))
    raw, _ = await asyncio.wait_for(p.communicate(), 120)
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
    if len(x) < 11025 * 8:
        return "tasirli", {}
    sr, n, hop = 11025, 1024, 256
    fr = np.lib.stride_tricks.sliding_window_view(x, n)[::hop] * np.hanning(n)
    mag = np.abs(np.fft.rfft(fr, axis=1))
    rms = np.sqrt((fr ** 2).mean(axis=1)) + 1e-9
    freqs = np.fft.rfftfreq(n, 1 / sr)
    markaz = float((mag * freqs).sum(1).mean() / (mag.sum(1).mean() + 1e-9))
    lm = np.log1p(mag * 10)
    flux = np.maximum(lm[1:] - lm[:-1], 0).sum(1)
    zarb_kuchi = float(flux.mean() / (lm.sum(1).mean() + 1e-9))   # ohang qanchalik "urg'uli"
    flux = flux - np.convolve(flux, np.ones(16) / 16, mode="same")
    flux = np.maximum(flux, 0)
    fps = sr / hop
    ac = np.correlate(flux, flux, mode="full")[len(flux) - 1:]
    lo, hi = int(fps * 60 / 180), int(fps * 60 / 70)
    lag = lo + int(np.argmax(ac[lo:hi]))
    bpm = 60 * fps / lag
    if bpm < 85 and ac[lag // 2] > 0.6 * ac[lag]:
        bpm *= 2
    aniqlik = float(ac[lag] / (ac[0] + 1e-9))           # zarb qanchalik aniq (raqs, ritm)
    zarbdor = float(np.percentile(flux, 95) / (flux.mean() + 1e-9))
    dinamika = float(np.std(20 * np.log10(rms)))
    ball = 0.0
    if zarb_kuchi < 0.05:            # deyarli urg'usiz, cho'ziq ohang — sokin/ta'sirli
        aniqlik, ball = aniqlik * 0.3, -1.0
    ball += 1.2 if bpm >= 108 else (0.5 if bpm >= 96 else -0.6)
    ball += 1.0 if aniqlik > 0.28 else (0.3 if aniqlik > 0.18 else -0.4)
    ball += 0.6 if markaz > 1700 else (-0.8 if markaz < 900 else 0)
    ball += 0.4 if zarbdor > 4.5 else 0
    ball -= 0.4 if dinamika > 7 else 0
    return ("kayfiyatli" if ball >= 1.3 else "tasirli"), {
        "bpm": round(bpm), "aniqlik": round(aniqlik, 2), "markaz": round(markaz), "zarb": round(zarb_kuchi, 4), "ball": round(ball, 2)}


# =====================================================================
#  SLAYDSHOU: rasmlardan audio uzunligidagi chiroyli video
#  — har bir rasm xira fonli kadrga joylanadi (yoki to'liq to'ldiriladi),
#  — kadr sekin suzadi (Ken Burns), rasmlar orasida chiroyli o'tishlar,
#  — boshida qorong'ilikdan chiqadi, oxirida asta so'nadi.
# =====================================================================
SLAYD_OLCHAM = {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (1080, 1080)}
OTISHLAR = ["fade", "smoothleft", "dissolve", "smoothup", "circleopen", "fade", "smoothright", "radial", "smoothdown"]


async def rasm_olchami(path):
    _, err = await ishga(["-i", path], timeout=60)
    m = re.search(r"Video: [^\n]*?(\d{2,5})x(\d{2,5})", err)
    if not m:
        raise MontajXato(f"Rasm o'qilmadi: {os.path.basename(path)}")
    return int(m[1]), int(m[2])


async def kadr_tayyorla(rasm, chiqish, cw, ch):
    """Rasmni cw x ch kadrga joylaydi: nisbati yaqin bo'lsa to'liq to'ldiradi,
    aks holda xira, qorong'ilashtirilgan fon ustida butun rasm ko'rinadi. Chetlari biroz soyali."""
    w, h = await rasm_olchami(rasm)
    yaqin = abs((w / h) / (cw / ch) - 1) < 0.28
    if yaqin:
        fg = f"[0:v]scale={cw}:{ch}:force_original_aspect_ratio=increase:flags=lanczos,crop={cw}:{ch},setsar=1[k]"
    else:
        kw, kh = cw // 8 * 2, ch // 8 * 2
        w0, h0 = round(cw / 1.18), round(ch / 1.18)
        fw, fh = (2 * w0 - cw) // 2 * 2, (2 * h0 - ch) // 2 * 2   # surilganda ham rasm to'liq ko'rinib tursin
        fg = (f"[0:v]split[a][b];[a]scale={kw}:{kh}:force_original_aspect_ratio=increase,crop={kw}:{kh},"
              f"boxblur=12:3,scale={cw}:{ch}:flags=bicubic,eq=brightness=-0.10:saturation=1.15[bg];"
              f"[b]scale={fw}:{fh}:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
              f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[k]")
    fg += ";[k]vignette=angle=PI/5.5,format=yuvj420p[o]"
    kod, err = await ishga(["-i", rasm, "-filter_complex", fg, "-map", "[o]", "-frames:v", "1", "-q:v", "2", chiqish],
                           timeout=120)
    if kod != 0:
        raise MontajXato(f"Rasmni tayyorlab bo'lmadi: {os.path.basename(rasm)}")
    return chiqish


def slayd_jadval(n_rasm, A, T=1.0, d_min=3.0, d_max=8.0, max_slot=45):
    """Har bir slayd davomiyligi: sum(D) - (n-1)*T = A. Rasm kam bo'lsa takrorlanadi, ko'p bo'lsa saralanadi."""
    n = n_rasm
    D = (A + (n - 1) * T) / n
    if D > d_max:                      # rasm kam — aylana bo'ylab takrorlaymiz
        n = min(max_slot, max(n, int((A - T) // (d_max - T)) + 1))
    elif D < d_min:                    # rasm juda ko'p — teng oraliqda tanlaymiz
        n = max(1, min(max_slot, int((A - T) // (d_min - T)) + 1))
    n = min(n, max_slot)
    D = (A + (n - 1) * T) / n
    if n_rasm >= n:
        tartib = [round(i * (n_rasm - 1) / max(1, n - 1)) for i in range(n)] if n > 1 else [0]
    else:
        tartib = [i % n_rasm for i in range(n)]
    return tartib, D


def bitreyt(A, max_mb=46):
    """Fayl max_mb dan oshmasligi uchun (video_kbps, audio_kbps). Uzun videoda o'lcham kichrayadi."""
    jami = max_mb * 8 * 1048576 / 1000 / max(A, 1) * 0.94      # 6% konteyner zaxirasi
    audio = 160 if A <= 240 else (128 if A <= 480 else 96)
    return int(max(150, min(4500, jami - audio))), audio


async def hajmga_moslash(kirish, papka, A, max_mb=46):
    """Agar video Telegram chegarasidan (50 MB) katta chiqsa — aniq bitreyt bilan qayta siqadi."""
    if os.path.getsize(kirish) <= max_mb * 1048576:
        return kirish
    v, a = bitreyt(A, max_mb - 4)
    olcham = "540:960" if v < 900 else "720:1280"
    out = os.path.join(papka, "siqilgan.mp4")
    args = ["-i", kirish, "-vf", f"scale={olcham}:flags=lanczos", "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{v}k", "-maxrate", f"{v}k", "-bufsize", f"{v}k", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", f"{a}k", "-movflags", "+faststart", out]
    await bajar(args, out)
    if os.path.getsize(out) > 49 * 1048576:
        return None                    # juda uzun — chatga faqat havola yuboriladi
    return out


def video_taxmin(n_rasm, A):
    """Video hajmini oldindan hisoblash (MB): taxminiy oraliq va eng yomon holat (bitreyt chegarasida)."""
    tartib, D = slayd_jadval(n_rasm, A, 0.45, d_min=2.6, d_max=7.5, max_slot=150)
    n = len(tartib)
    aud = 160
    kbps = 1450 + aud                  # animatsiyali fon va effektlar bilan o'rtacha (o'lchangan)
    mb = A * kbps / 8 / 1024
    return {"slayd": n, "D": D, "past": mb * 0.75, "yuqori": mb * 1.1,
            "eng_katta": A * (2800 + aud) / 8 / 1024 * 1.03, "aud": aud}


def siqish_bitreyt(A, max_mb=500):
    """Video max_mb dan oshmasligi uchun video bitreyti (kbps); juda uzun audioda None."""
    aud = 160
    v = int(max_mb * 8 * 1024 / max(A, 1) * 0.96 - aud)
    return min(2800, v) if v >= 250 else None


AN_FAYL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "animatsiya.py")
FONLAR = ["siren", "pushtisiren", "dala", "yogoch", "oltinnur", "pushtigul", "sakura", "olma"]      # bezaklar.zip ichidagi rasmli fonlar
MAVZU_NOMI = {"siren": "💜 Oq siren", "pushtisiren": "💜 Pushti siren", "dala": "🌸 Dala guli", "yogoch": "🌷 Bahor guli",
              "oltinnur": "✨ Oltin nur", "pushtigul": "🌹 Pushti atirgul", "sakura": "🌸 Sakura", "olma": "🌼 Olma guli",
              "oltin": "✨ Oltin kecha", "pushti": "🌸 Pushti bayram", "tun": "🌙 Tungi osmon", "moviy": "💎 Moviy orzu",
              "qizil": "🌹 Qizil gul", "yashil": "🌿 Yashil bahor"}


EFFEKTLAR = ["pushti", "kapalak_nur", "atirgul", "kapalak_rang", "mayin", "lenta"]
KIRISHLAR = ["surilish", "tirqish", "suratlar", "kollaj", "shisha", "lentalar", 0, 1, 2, 3, 4, 5]


def video_rejasi(birinchi_fon, tarix):
    """Yangi video uchun fon, effekt va rasm animatsiyalari tartibi. tarix — shu odamning oldingi videolari (oxirgisi birinchi):
    ko'p variantdan ularga eng kam o'xshagani olinadi, shuning uchun ikki video ketma-ketligi bir xil chiqmaydi."""
    def oxshash(a, b):
        ball = 0
        for x, vazn in (("fon", 2), ("ef", 2), ("uslub", 3)):
            p, q = a[x], b.get(x) or []
            ball += vazn * sum((4 if i == 0 else 2 if i < 4 else 1) for i, (m, n) in enumerate(zip(p, q)) if m == n)      # o'sha o'rinda o'shaning o'zi
            juft = set(zip(q, q[1:]))
            ball += vazn * 2 * sum(j in juft for j in zip(p, p[1:]))                                                     # bir xil juftlik ketma-ket
        return ball + 3 * len(set(zip(a["fon"], a["ef"])) & set(zip(b.get("fon") or [], b.get("ef") or [])))

    eng = None
    for _ in range(300):
        u = random.sample(KIRISHLAR, len(KIRISHLAR))
        if any(len({isinstance(z, str) for z in u[i:i + 3]}) == 1 for i in range(len(u) - 2)):       # yangi va oddiy kirishlar aralash tursin
            continue
        a = {"fon": [birinchi_fon] + random.sample([x for x in FONLAR if x != birinchi_fon], len(FONLAR) - 1),
             "ef": random.sample(EFFEKTLAR, len(EFFEKTLAR)), "uslub": u, "urug": random.randrange(1, 10 ** 6)}
        ball = sum(oxshash(a, b) / (1 + k) for k, b in enumerate(tarix))
        if tarix and any(a[x][0] == (tarix[0].get(x) or [None])[0] for x in ("ef", "uslub")):
            ball += 1000                                   # oldingi video bilan boshlanishi hech qachon bir xil bo'lmasin
        if eng is None or ball < eng[0]:
            eng = (ball, a)
        if not ball:
            break
    return eng[1]


async def kartochkali_slaydshou(rasmlar, audio, papka, nisbat="9:16", mavzu="oltin", max_mb=46, fps=24, jarayon=None, v_kbps=None, reja=None):
    """Namunadagidek: animatsion fon + uchib kiruvchi ramkali rasmlar + yaltiroq zarralar."""
    if not rasmlar:
        raise MontajXato("Kamida 1 ta rasm yuklang.")
    ma = await malumot(audio)
    if not ma["audio"]:
        raise MontajXato("Audio faylda ovoz yo'q.")
    A = ma["dur"]
    if A < 3:
        raise MontajXato("Audio juda qisqa.")
    W, H = SLAYD_OLCHAM.get(nisbat, SLAYD_OLCHAM["9:16"])
    O = 0.45
    tartib, D = slayd_jadval(len(rasmlar), A, O, d_min=2.6, d_max=7.5, max_slot=150)
    if len(tartib) == 1:
        D = A
    if not v_kbps:                     # to'liq sifat; ~5.5 daqiqagacha — chatga to'g'ridan-to'g'ri (50 MB) sig'adigan qilib
        v_kbps = int(48 * 8192 / A - 165)
        v_kbps = min(2800, v_kbps) if v_kbps >= 1000 else 2800
    out = os.path.join(papka, "slaydshou.mp4")
    try:
        # alohida jarayon, eng past ustuvorlik: video qancha uzun bo'lmasin, bot va audio montajlar undan oldin xizmat oladi
        ish = os.path.join(papka, "ish.json")
        with open(ish, "w") as f:
            json.dump({"rasm_yollari": [os.path.abspath(x) for x in rasmlar], "audio": os.path.abspath(audio), "chiqish": os.path.abspath(out),
                       "A": A, "W": W, "H": H, "mavzu": mavzu, "fps": fps, "v_kbps": v_kbps, "ffmpeg": FFMPEG,
                       "tartib": tartib, "D": D, "OVERLAP": O, "reja": reja}, f)
        p = await asyncio.create_subprocess_exec(sys.executable, os.path.abspath(AN_FAYL), ish, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.PIPE, preexec_fn=past(15))

        async def foiz():
            async for q in p.stdout:
                try:
                    jarayon and jarayon(float(q))
                except ValueError:
                    pass
        try:
            _, err, _ = await asyncio.wait_for(asyncio.gather(foiz(), p.stderr.read(), p.wait()), 3 * 3600)
        except asyncio.TimeoutError:
            p.kill()
            raise MontajXato("Video juda uzoq tayyorlandi. Qisqaroq audio tanlang.")
        if p.returncode != 0 or not os.path.exists(out):
            log.error("Video jarayoni (%s): %s", p.returncode, err.decode("utf-8", "ignore")[-800:])
            raise RuntimeError("Server xotirasi yetmadi, qayta urinib ko'ring." if p.returncode in (-9, 137) else err.decode("utf-8", "ignore")[-200:])
    except MontajXato:
        raise
    except Exception as e:
        raise MontajXato("Video tayyorlanmadi. " + str(e)[-200:])
    return out, {"slayd": len(tartib), "har_biri": round(D, 1), "dur": A, "W": W, "H": H,
                 "mavzu": MAVZU_NOMI.get(mavzu, "🎲 Aralash")}


async def slaydshou(rasmlar, audio, papka, nisbat="9:16", max_mb=46, fps=24):
    if not rasmlar:
        raise MontajXato("Kamida 1 ta rasm yuklang.")
    ma = await malumot(audio)
    if not ma["audio"]:
        raise MontajXato("Audio faylda ovoz yo'q.")
    A = ma["dur"]
    if A < 3:
        raise MontajXato("Audio juda qisqa.")
    W, H = SLAYD_OLCHAM.get(nisbat, SLAYD_OLCHAM["9:16"])
    CW, CH = int(W * 1.18) // 2 * 2, int(H * 1.18) // 2 * 2
    T = 1.0 if len(rasmlar) > 1 else 0.0

    kadrlar = []
    for i, r in enumerate(rasmlar):
        kadrlar.append(await kadr_tayyorla(r, os.path.join(papka, f"kadr{i}.jpg"), CW, CH))

    tartib, D = slayd_jadval(len(kadrlar), A, T if T else 1.0)
    if len(kadrlar) == 1:
        tartib, D, T = [0], A, 0.0
    n = len(tartib)
    mx, my = CW - W, CH - H
    # harakat yo'nalishlari: (x0, y0) -> (x1, y1) — kadr ichida sekin suzish
    yol = [((0, my / 2), (mx, my / 2)), ((mx, my / 2), (0, my / 2)), ((mx / 2, 0), (mx / 2, my)),
           ((mx / 2, my), (mx / 2, 0)), ((0, 0), (mx, my)), ((mx, my), (0, 0)), ((mx, 0), (0, my)), ((0, my), (mx, 0))]
    v_kbps = 2800                                                     # to'liq sifat
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "21",
           "-maxrate", f"{v_kbps}k", "-bufsize", f"{v_kbps * 2}k", "-pix_fmt", "yuv420p", "-r", str(fps),
           "-g", str(fps * 4), "-threads", "2"]
    S = lambda k: k * (D - T)                        # k-slaydning umumiy boshlanish vaqti
    oxir_fr = round(A * fps)

    # Xotira tejash: video 5 slayddan iborat bo'laklarda tayyorlanadi, keyin qayta kodlamasdan ulanadi.
    BOLAK = 5
    bolaklar = []
    for j, i0 in enumerate(range(0, n, BOLAK)):
        i1 = min(n - 1, i0 + BOLAK - 1)
        g0 = round((S(i0) + (T if j else 0)) * fps)                 # bo'lak boshlanishi (kadr)
        g1 = round((S(i1 + 1) + T) * fps) if i1 + 1 < n else oxir_fr
        g1 = min(g1, oxir_fr)
        if g1 <= g0:
            continue
        slaydlar = list(range(i0, min(n, i1 + 2)))                 # keyingi bo'lakning birinchi slaydi — o'tish uchun
        args, fg = [], []
        for q, k in enumerate(slaydlar):
            boshlash = T if (q == 0 and j) else 0.0                 # oldingi bo'lakda ko'rsatilgan qism
            uzun = D - boshlash
            args += ["-i", kadrlar[tartib[k]]]
            (x0, y0), (x1, y1) = yol[k % len(yol)]
            fg.append(f"[{q}:v]format=yuv420p,loop=loop={int((uzun + 0.1) * fps) + 1}:size=1:start=0,setpts=N/{fps}/TB,"
                      f"crop={W}:{H}:x='{x0:.1f}+({x1 - x0:.1f})*(t+{boshlash})/{D:.3f}':"
                      f"y='{y0:.1f}+({y1 - y0:.1f})*(t+{boshlash})/{D:.3f}',setsar=1,settb=AVTB,fps={fps}[s{q}]")
        oldingi, vaqt = "s0", D - (T if j else 0)
        for q in range(1, len(slaydlar)):
            k = slaydlar[q]
            fg.append(f"[{oldingi}][s{q}]xfade=transition={OTISHLAR[(k - 1) % len(OTISHLAR)]}:duration={T}:"
                      f"offset={vaqt - T:.3f}[x{q}]")
            oldingi, vaqt = f"x{q}", vaqt + D - T
        son = g1 - g0
        filt = f"[{oldingi}]trim=end_frame={son},setpts=N/{fps}/TB"
        if g0 == 0:
            filt += ",fade=t=in:st=0:d=1"
        fo = (A - 1.8) - g0 / fps
        if fo < son / fps:
            filt += f",fade=t=out:st={max(0.0, fo):.3f}:d=1.8"
        fg.append(filt + "[v]")
        chiq = os.path.join(papka, f"bolak{j:03d}.mp4")
        kod, err = await ishga([*args, "-filter_complex", ";".join(fg), "-map", "[v]", *enc, "-an", chiq], timeout=3600)
        if kod != 0 or not os.path.exists(chiq):
            raise MontajXato("Video tayyorlanmadi.\n" + "\n".join(err.strip().splitlines()[-3:])[-300:])
        bolaklar.append(chiq)

    royxat = os.path.join(papka, "bolaklar.txt")
    with open(royxat, "w") as f:
        f.writelines(f"file '{os.path.basename(p)}'\n" for p in bolaklar)
    out = os.path.join(papka, "slaydshou.mp4")
    kod, err = await ishga(["-f", "concat", "-safe", "0", "-i", royxat, "-i", audio, "-map", "0:v", "-map", "1:a",
                            "-c:v", "copy", "-af", f"afade=t=out:st={max(0, A - 1.8):.3f}:d=1.8",
                            "-c:a", "aac", "-b:a", "160k", "-t", f"{A:.3f}", "-movflags", "+faststart", out],
                           timeout=600)
    if kod != 0 or not os.path.exists(out):
        raise MontajXato("Video ulanmadi.\n" + "\n".join(err.strip().splitlines()[-3:])[-300:])
    return out, {"slayd": n, "har_biri": round(D, 1), "dur": A, "W": W, "H": H}
