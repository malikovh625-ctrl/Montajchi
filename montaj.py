"""ffmpeg bilan montaj amallari (faqat standart kutubxona)."""
import asyncio
import os
import re
import shutil


def ffmpeg_yoli():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


FFMPEG = ffmpeg_yoli()
X264 = ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]


class MontajXato(Exception):
    pass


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


async def ishga(args, timeout=900):
    p = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-y", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise MontajXato("Ishlov berish juda uzoq davom etdi. Qisqaroq fayl yuboring.")
    return p.returncode, err.decode("utf-8", "ignore")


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
    return {"dur": dur, "video": video, "audio": audio}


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


def pauzaga_yopishtir(t, pz, dur):
    """AI bergan vaqtni eng yaqin pauzaning o'rtasiga suradi (gap o'rtasidan kesilmasin)."""
    if not pz:
        return t
    eng = min(pz, key=lambda p: abs((p[0] + p[1]) / 2 - t))
    o = (eng[0] + eng[1]) / 2
    return o if abs(o - t) <= max(3.0, dur * 0.08) else t


async def ai_tabrik(ovoz, musiqalar, qoshiq, papka, chegara_fn=None, qoshiq_max=240):
    """
    ovoz       — yozilgan tabrik (audio yoki video)
    musiqalar  — 3 ta fon musiqa fayli (kamida 1 ta; kam bo'lsa takrorlanadi)
    qoshiq     — oxiriga qo'yiladigan qo'shiq fayli yoki None
    chegara_fn — async (ovoz_path, dur, pauzalar) -> (t1, t2, izoh) | None  (AI tahlili)
    """
    m = await malumot(ovoz)
    if not m["audio"]:
        raise MontajXato("Yuklangan faylda ovoz yo'q.")
    dur = m["dur"]
    if dur < 6:
        raise MontajXato("Ovoz juda qisqa. Kamida 6 soniyalik tabrik yuklang.")
    if not musiqalar:
        raise MontajXato("Avval «Mening profilim → Fon musiqalarim» bo'limiga fon musiqa yuklang.")
    mus = (musiqalar * 3)[:3]

    pz = await pauzalar(ovoz)
    izoh, usul = "", "pauza"
    t = None
    if chegara_fn:
        try:
            t = await chegara_fn(ovoz, dur, pz)
        except Exception:
            t = None
    if t:
        t1, t2, izoh = t
        t1, t2 = pauzaga_yopishtir(t1, pz, dur), pauzaga_yopishtir(t2, pz, dur)
        usul = "ai"
    if not t or not (2.5 <= t1 < t2 - 2.5 and t2 <= dur - 2):
        t1, t2 = oddiy_chegaralar(dur, pz)
        usul = "pauza"

    L, TAIL, X = 2.0, 3.0, 2.0            # musiqali kirish, oxirgi dum, musiqalar ustma-ust o'tishi (soniya)
    oxir = dur + L + TAIL
    qismlar = [(0.0, t1 + L), (t1 + L, t2 + L), (t2 + L, oxir)]

    # musiqalar boshidagi/oxiridagi jimlikni olib tashlaymiz — o'tishda "teshik" qolmasin
    tozalar = []
    for i, f in enumerate(mus):
        tozalar.append(await jimlikni_kes(f, os.path.join(papka, f"toza{i}.m4a")))
    args = ["-i", ovoz]
    for f in tozalar:
        args += ["-stream_loop", "-1", "-i", f]
    q_dur = 0.0
    if qoshiq:
        qoshiq = await jimlikni_kes(qoshiq, os.path.join(papka, "toza_q.m4a"), max_sek=qoshiq_max)
        q_dur = (await malumot(qoshiq))["dur"] or qoshiq_max
        args += ["-i", qoshiq]

    fmt = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    fg = [f"[0:a]{fmt},highpass=f=70,loudnorm=I=-16:TP=-1.5:LRA=11,aresample=44100,"
          f"adelay={int(L * 1000)}:all=1,apad=pad_dur={TAIL},asetpts=N/SR/TB[ov]",
          "[ov]anull[ov1]"]
    for i, (a, b) in enumerate(qismlar):
        # keyingi musiqa chegaradan 1.2 s oldin kiradi va 2 s davomida oldingisi ustiga qo'yiladi
        bosh = max(0.0, a - 1.2) if i else 0.0
        uzun = (b + (X - 1.2 if i < 2 else 0)) - bosh
        fo = X if i < 2 else 2.5
        fg.append(f"[{i + 1}:a]{fmt},loudnorm=I=-16:TP=-2:LRA=11,aresample=44100,"
                  f"atrim=0:{uzun:.3f},asetpts=PTS-STARTPTS,"
                  f"afade=t=in:st=0:d={X if i else 1.0}:curve=qsin,"
                  f"afade=t=out:st={max(0.0, uzun - fo):.3f}:d={fo}:curve=qsin,"
                  f"adelay={int(bosh * 1000)}:all=1,asetpts=N/SR/TB[m{i}]")
    # Musiqa balandligi: gapirilganda O'RTACHA (ovozdan ~10 dB past), pauzalarda va boshida/oxirida baland.
    # Kompressor o'rniga aniq jadval — pauzalar ma'lum, shuning uchun o'tishlar silliq va oldindan aytib bo'ladigan.
    G_NUTQ, G_PAUZA, RAMPA = 0.32, 0.72, 0.35
    oraliqlar = [(-5.0, L - 0.15)] + [(a + L, b + L) for a, b in pz if b - a >= 0.6][:120] + [(dur + L + 0.1, oxir + 30)]
    yig = "+".join(f"clip(min(t-{a:.2f}\\,{b:.2f}-t)/{RAMPA}\\,0\\,1)" for a, b in oraliqlar)
    vol = f"{G_NUTQ}+{G_PAUZA - G_NUTQ}*min(1\\,{yig})"
    fg.append(f"[m0][m1][m2]amix=inputs=3:duration=longest:normalize=0,volume=volume={vol}:eval=frame[fond]")
    fg.append(f"[ov1][fond]amix=inputs=2:duration=longest:normalize=0,atrim=0:{oxir:.3f}[nutq]")
    if qoshiq:
        fg.append(f"[4:a]{fmt},loudnorm=I=-14:TP=-1.5:LRA=11,aresample=44100,atrim=0:{q_dur:.3f},"
                  f"asetpts=PTS-STARTPTS,afade=t=out:st={max(0.0, q_dur - 4):.3f}:d=4[qo]")
        fg.append("[nutq][qo]acrossfade=d=3:c1=qsin:c2=qsin,alimiter=limit=0.95[out]")
    else:
        fg.append("[nutq]alimiter=limit=0.95[out]")
    out = os.path.join(papka, "tabrik_montaj.mp3")
    args += ["-filter_complex", ";".join(fg), "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "192k", out]
    await bajar(args, out)
    return out, {"t1": t1, "t2": t2, "dur": dur, "usul": usul, "izoh": izoh, "qoshiq": bool(qoshiq)}


async def jimlikni_kes(kirish, chiqish, max_sek=420):
    """Musiqaning boshidagi va oxiridagi jimlikni kesadi (eng ko'pi max_sek soniya)."""
    af = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,areverse,"
          "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,areverse")
    kod, _ = await ishga(["-t", str(max_sek), "-i", kirish, "-vn", "-af", af,
                          "-c:a", "aac", "-b:a", "192k", chiqish], timeout=300)
    if kod == 0 and os.path.exists(chiqish) and os.path.getsize(chiqish) > 1000:
        return chiqish
    return kirish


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
        "-ar", "11025", "-f", "s16le", "-", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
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
