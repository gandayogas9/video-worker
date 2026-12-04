#!/usr/bin/env python3
"""Worker render video: ambil antrean dari Apps Script -> TTS (edge-tts) -> FFmpeg -> upload balik ke Apps Script (Drive)."""
import base64, json, os, random, re, subprocess, sys, tempfile, textwrap, time
from datetime import datetime, timedelta, timezone
import requests

URL = os.environ.get("APPS_SCRIPT_URL", "")
TOKEN = os.environ.get("WORKER_TOKEN", "")
PEXELS = os.environ.get("PEXELS_KEY", "")
W = int(os.environ.get("VIDEO_W", "1080"))
H = int(os.environ.get("VIDEO_H", "1920"))
MAX_VIDEOS = int(os.environ.get("MAX_VIDEOS", "5"))
ID_RATE = os.environ.get("ID_RATE", "+0%")     # kecepatan suara Indonesia
EN_RATE = os.environ.get("EN_RATE", "-10%")    # frasa Inggris sedikit lebih lambat agar mudah ditiru
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_TTS_MODEL = os.environ.get("GEMINI_TTS_MODEL", "gemini-2.5-flash-preview-tts")
GEMINI_VOICE = os.environ.get("GEMINI_TTS_VOICE", "Aoede")
ALLOW_EDGE = os.environ.get("ALLOW_EDGE_FALLBACK", "0") == "1"  # default: JANGAN pakai suara robot; tunda saja
FONT = os.environ.get("FONT_FILE", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
S = W / 1080.0  # skala ukuran font/logo


def api_get(action):
    r = requests.get(URL, params={"action": action, "token": TOKEN}, timeout=120)
    r.raise_for_status()
    return r.json()


def api_post(payload):
    payload["token"] = TOKEN
    r = requests.post(URL, data=json.dumps(payload), headers={"Content-Type": "text/plain"}, timeout=900)
    r.raise_for_status()
    return r.json()


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        err = p.stderr.strip()
        if len(err) > 900:
            err = err[:450] + "\n...\n" + err[-450:]
        raise RuntimeError("Perintah gagal (%s): %s" % (cmd[0], err))
    return p.stdout


def tts(text, voice, out, rate="+0%"):
    err = None
    for _ in range(3):
        try:
            subprocess.run(["edge-tts", "--voice", voice, "--rate=%s" % rate, "--text=%s" % text, "--write-media", out],
                           check=True, capture_output=True, timeout=120)
            if os.path.exists(out) and os.path.getsize(out) > 1000:
                return
        except Exception as e:  # noqa
            err = e
            time.sleep(3)
    raise RuntimeError("TTS gagal (%s): %s" % (voice, err))


class VoiceUnavailable(Exception):
    """Suara natural belum bisa dibuat (kuota habis / layanan bermasalah): video ditunda, bukan dipaksa pakai suara robot."""
    def __init__(self, minutes, reason):
        super().__init__(reason)
        self.minutes, self.reason = int(minutes), reason


class QuotaDaily(Exception):
    pass


class TransientVoice(Exception):
    pass


def minutes_until_pacific_midnight():
    """Kuota harian Gemini reset tengah malam waktu Pasifik AS."""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:  # noqa
        now = datetime.now(timezone(timedelta(hours=-8)))
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((nxt - now).total_seconds() // 60) + 10


def gemini_pcm(text, model):
    """Satu permintaan TTS untuk seluruh narasi video. Return bytes PCM 24 kHz mono."""
    prompt = ("Read the following like a warm, friendly young Indonesian English teacher chatting casually with her "
              "students: lively, relaxed and natural, never robotic. Pronounce English phrases clearly with a natural "
              "English accent. Pause briefly between paragraphs.\n\n" + text)
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": GEMINI_VOICE}}}}}
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model
    last = ""
    for attempt in range(4):
        try:
            r = requests.post(url, headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=180)
        except Exception as e:  # noqa
            last = str(e)[:150]
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 200:
            try:
                parts = r.json()["candidates"][0]["content"]["parts"]
            except Exception:  # noqa
                parts = []
            b64 = next((p["inlineData"]["data"] for p in parts if "inlineData" in p), None)
            if b64:
                return base64.b64decode(b64)
            last = "respons tanpa audio"
            time.sleep(4)
            continue
        txt = r.text or ""
        flat = re.sub(r"[\s_]", "", txt).lower()
        print("Gemini TTS (%s) HTTP %s: %s" % (model, r.status_code, txt[:160].replace("\n", " ")))
        if r.status_code == 429:
            if "perday" in flat or "daily" in flat:
                raise QuotaDaily(model)
            m = re.search(r'retryDelay"?\s*:\s*"?(\d+)', txt)
            time.sleep(min((int(m.group(1)) if m else 35) + 3, 90))
            last = "batas per menit"
            continue
        if r.status_code == 400 and "only be used for tts" in txt.lower().replace("\n", " "):
            last = "model menghasilkan teks, bukan audio"  # gangguan sesekali pada model TTS: coba lagi
            time.sleep(4)
            continue
        if r.status_code in (400, 401, 403, 404):
            raise RuntimeError("Gemini TTS ditolak (HTTP %s, model %s): %s" % (r.status_code, model, txt[:200].replace("\n", " ")))
        last = "HTTP %s" % r.status_code
        time.sleep(8 * (attempt + 1))
    raise TransientVoice(last)


def scene_bounds(wav, texts):
    """Pecah satu audio panjang menjadi per-scene: perkiraan dari panjang teks, dirapatkan ke jeda hening terdekat."""
    total = duration(wav)
    n = len(texts)
    if n <= 1:
        return [(0.0, total)]
    lens = [max(len(t.strip()), 1) for t in texts]
    cum, acc = [], 0
    for L in lens:
        acc += L
        cum.append(acc)
    est = [total * c / acc for c in cum[:-1]]
    pr = subprocess.run(["ffmpeg", "-i", wav, "-af", "silencedetect=noise=-35dB:d=0.28", "-f", "null", "-"],
                        capture_output=True, text=True)
    starts = [float(x) for x in re.findall(r"silence_start: ([0-9.]+)", pr.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([0-9.]+)", pr.stderr)]
    gaps = [((a + b) / 2.0, b - a) for a, b in zip(starts, ends) if 0.3 < (a + b) / 2.0 < total - 0.3]
    window = max(2.0, total * 0.12)
    used, bounds = set(), []
    for t in est:
        cand = [(abs(m - t) - 3 * d, i, m) for i, (m, d) in enumerate(gaps) if i not in used and abs(m - t) <= window]
        if cand:
            cand.sort()
            used.add(cand[0][1])
            bounds.append(cand[0][2])
        else:
            bounds.append(t)
    bounds.sort()
    edges = [0.0] + bounds + [total]
    if any(edges[i + 1] - edges[i] < 1.0 for i in range(n)):  # terlalu pendek: pakai perkiraan murni
        edges = [0.0] + est + [total]
    return list(zip(edges[:-1], edges[1:]))


def gemini_narration(scene_texts, tmp):
    """Satu suara untuk satu video. Return [(wav_path, durasi)] per scene, atau raise VoiceUnavailable."""
    full = "\n\n".join(t.strip() for t in scene_texts)
    models = [m.strip() for m in GEMINI_TTS_MODEL.split(",") if m.strip()]
    pcm, daily, transient = None, 0, ""
    for model in models:
        try:
            pcm = gemini_pcm(full, model)
            print("suara: Gemini TTS (%s, voice %s)" % (model, GEMINI_VOICE))
            break
        except QuotaDaily:
            daily += 1
        except TransientVoice as e:
            transient = str(e)
    if pcm is None:
        if daily == len(models):
            raise VoiceUnavailable(minutes_until_pacific_midnight(), "kuota harian suara Gemini habis")
        raise VoiceUnavailable(15, "Gemini TTS sedang bermasalah (%s)" % (transient or "tidak diketahui"))
    raw = "%s/narr_full.pcm" % tmp
    open(raw, "wb").write(pcm)
    full_wav = "%s/narr_full.wav" % tmp
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", raw, full_wav])
    out = []
    bounds = scene_bounds(full_wav, scene_texts)
    for i, (a, b) in enumerate(bounds):
        path = "%s/narr_s%d.wav" % (tmp, i)
        run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "%.3f" % a, "-i", full_wav, "-t", "%.3f" % (b - a),
             "-c:a", "pcm_s16le", path])
        out.append((path, b - a))
    return out


def build_narration(segments, voice_id, voice_en, tmp, i):
    """Narasi campur: segmen 'id' dibaca suara Indonesia, segmen 'en' dibaca suara Inggris, disambung jeda singkat."""
    print("scene %d: suara edge-tts" % i)
    parts = []
    for k, sg in enumerate(segments):
        text = (sg.get("text") or "").strip()
        if not text:
            continue
        is_en = (sg.get("lang") or "id").lower().startswith("en")
        voice, rate = (voice_en, EN_RATE) if is_en else (voice_id, ID_RATE)
        path = "%s/n%d_%d.mp3" % (tmp, i, k)
        tts(text, voice, path, rate)
        parts.append(path)
    if not parts:
        raise RuntimeError("Narasi kosong")
    if len(parts) == 1:
        return parts[0]
    out = "%s/narr%d.wav" % (tmp, i)
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for k, path in enumerate(parts):
        cmd += ["-i", path]
        if k < len(parts) - 1:
            cmd += ["-f", "lavfi", "-t", "0.2", "-i", "anullsrc=r=44100:cl=stereo"]
    n = len(parts) * 2 - 1
    fl = "".join("[%d:a]aresample=44100,aformat=channel_layouts=stereo[a%d];" % (j, j) for j in range(n))
    fl += "".join("[a%d]" % j for j in range(n)) + "concat=n=%d:v=0:a=1[o]" % n
    cmd += ["-filter_complex", fl, "-map", "[o]", "-c:a", "pcm_s16le", out]
    run(cmd)
    return out


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]).strip())


def remove_white_bg(path):
    """Jadikan latar putih polos (yang menyentuh sudut gambar) transparan. Putih di dalam logo tetap aman."""
    if os.environ.get("LOGO_REMOVE_WHITE", "1") == "0":
        return
    try:
        from PIL import Image, ImageDraw, ImageFilter
    except ImportError:
        print("Pillow tidak terpasang, penghapusan latar logo dilewati")
        return
    im = Image.open(path).convert("RGBA")
    w, h = im.size
    corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]

    def near_white(px):
        return px[3] == 255 and min(px[:3]) >= 225

    if sum(1 for c in corners if near_white(im.getpixel(c))) < 3:
        return  # sudah transparan / latar bukan putih: biarkan
    for c in corners:
        if near_white(im.getpixel(c)):
            ImageDraw.floodfill(im, c, (255, 255, 255, 0), thresh=40)
    alpha = im.getchannel("A").filter(ImageFilter.MinFilter(3))  # kikis 1px agar tidak ada garis putih di tepi
    im.putalpha(alpha)
    im.save(path)


def fetch_logo(url, out):
    """Unduh logo lalu ubah ke PNG lewat ffmpeg (sekaligus memvalidasi). Gagal = logo dilewati."""
    if not url:
        return False
    try:
        r = requests.get(url, timeout=60)
        if r.status_code == 200 and len(r.content) > 200:
            raw = out + ".raw"
            open(raw, "wb").write(r.content)
            run(["ffmpeg", "-y", "-loglevel", "error", "-i", raw, "-frames:v", "1", out])
            try:
                remove_white_bg(out)
            except Exception as e:  # noqa
                print("hapus latar logo dilewati:", str(e)[:200])
            return os.path.exists(out)
        print("logo dilewati: HTTP %s" % r.status_code)
    except Exception as e:  # noqa
        print("logo dilewati (bukan gambar yang valid?):", str(e)[:200])
    return False


def pexels_bg(query, out):
    if not PEXELS or not query:
        return False
    try:
        r = requests.get("https://api.pexels.com/videos/search",
                         params={"query": query, "orientation": "portrait", "size": "medium", "per_page": 8},
                         headers={"Authorization": PEXELS}, timeout=30)
        vids = r.json().get("videos", [])
        random.shuffle(vids)
        for v in vids:
            files = [f for f in v.get("video_files", []) if f.get("file_type") == "video/mp4"
                     and f.get("height", 0) >= f.get("width", 1) and 540 <= f.get("width", 0) <= 1080]
            files.sort(key=lambda f: -f["width"])
            if files:
                open(out, "wb").write(requests.get(files[0]["link"], timeout=120).content)
                try:
                    run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", out])
                    return True
                except RuntimeError:
                    continue
    except Exception as e:  # noqa
        print("pexels dilewati:", e)
    return False


def fit_caption(text, max_w):
    """Maksimal 2 baris, pecah di jeda makna, ukuran font konsisten (otomatis mengecil jika perlu)."""
    raw = [t.strip() for t in str(text).replace("\\n", "\n").split("\n") if t.strip()] or [str(text)]
    try:
        from PIL import ImageFont

        def width(t, fs):
            return ImageFont.truetype(FONT, fs).getlength(t)
    except Exception:  # noqa
        def width(t, fs):
            return len(t) * fs * 0.62

    def wrap_par(par, fs):
        words = par.split()
        if width(par, fs) <= max_w or len(words) < 2:
            return [par]
        best = None
        for k in range(1, len(words)):  # pecah seimbang agar tidak ada baris yatim ("if...")
            l1, l2 = " ".join(words[:k]), " ".join(words[k:])
            m = max(width(l1, fs), width(l2, fs))
            if m <= max_w and (best is None or m < best[0]):
                best = (m, [l1, l2])
        if best:
            return best[1]
        out, cur = [], ""
        for w_ in words:
            t = (cur + " " + w_).strip()
            if width(t, fs) <= max_w or not cur:
                cur = t
            else:
                out.append(cur)
                cur = w_
        return out + ([cur] if cur else [])

    fs_max, fs_min = int(64 * S), int(44 * S)
    lines, fs = raw, fs_min
    for fs in range(fs_max, fs_min - 1, -2):
        lines = []
        for par in raw:
            lines += wrap_par(par, fs)
        if len(lines) <= 2:
            break
    return lines, fs


def encode_scene(i, text, mp3, dur, color, bg, logo, tmp):
    """bg / logo = path file atau None."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if bg:
        cmd += ["-stream_loop", "-1", "-i", bg]
    else:
        cmd += ["-f", "lavfi", "-i", "color=c=%s:s=%dx%d:r=30" % (color.replace("#", "0x"), W, H)]
    cmd += ["-i", mp3]
    if logo:
        cmd += ["-i", logo]

    lines, fs = fit_caption(text, int(W * 0.80))
    lh = int(fs * 1.42)
    chain = "[0:v]scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,setsar=1,format=yuv420p,fps=30" % (W, H, W, H)
    if bg:
        chain += ",eq=brightness=-0.12"
    chain += "[v0];"
    last = "v0"
    if logo:  # kecil (~12% lebar), pojok kiri atas, di dalam safe zone
        chain += "[2:v]scale=%d:%d:force_original_aspect_ratio=decrease,format=rgba[lg];" % (int(130 * S), int(130 * S))
        chain += "[%s][lg]overlay=%d:%d:format=auto,format=yuv420p[v1];" % (last, int(54 * S), int(150 * S))
        last = "v1"
    bottom = int(H * 0.74)  # caption berakhir di ~26% dari bawah (aman dari UI platform)
    top = bottom - len(lines) * lh
    for k, line in enumerate(lines):
        tf = "%s/t%d_%d.txt" % (tmp, i, k)
        open(tf, "w", encoding="utf-8").write(line)
        nxt = "d%d" % k
        col = "0xFFD84D" if (len(lines) == 2 and k == 1) else "white"  # baris kedua (frasa Inggris) kuning
        chain += ("[%s]drawtext=fontfile=%s:textfile=%s:expansion=none:fontsize=%d:fontcolor=%s:"
                  "x=(w-text_w)/2:y=%d:box=1:boxcolor=black@0.38:boxborderw=%d:"
                  "shadowcolor=black@0.7:shadowx=2:shadowy=2:alpha='min(1,t/0.6)'[%s];"
                  % (last, FONT, tf, fs, col, top + k * lh, int(14 * S), nxt))
        last = nxt
    chain += "[1:a]aresample=44100,apad[a]"

    out = "%s/scene%d.mp4" % (tmp, i)
    cmd += ["-filter_complex", chain, "-map", "[%s]" % last, "-map", "[a]", "-t", "%.2f" % dur,
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", "2M", "-maxrate", "2.5M", "-bufsize", "5M",
            "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k", out]
    run(cmd)
    return out


def render_scene(i, text, audio, dur, color, bg_query, logo, tmp):
    bgp = "%s/bg%d.mp4" % (tmp, i)
    bg = bgp if pexels_bg(bg_query, bgp) else None

    # Coba lengkap dulu; jika gagal, buang bagian yang bermasalah (background / logo) agar video tetap jadi.
    combos = []
    for c in [(bg, logo), (bg, None), (None, logo), (None, None)]:
        if c not in combos:
            combos.append(c)
    first_err = None
    for use_bg, use_logo in combos:
        try:
            return encode_scene(i, text, audio, dur, color, use_bg, use_logo, tmp)
        except RuntimeError as e:
            first_err = first_err or str(e)
            print("scene %d gagal (bg=%s, logo=%s): %s" % (i, bool(use_bg), bool(use_logo), str(e)[:300]))
    raise RuntimeError("Render scene %d gagal. %s" % (i, first_err))


def segments_of(scene):
    segs = scene.get("segments")
    if segs:
        return segs
    return [{"lang": "id", "text": scene.get("narration", "")}]  # kompatibel dengan script format lama


def build_video(item, tmp):
    logo_path = "%s/logo.png" % tmp
    logo = logo_path if fetch_logo(item.get("logo", ""), logo_path) else None
    voice_id = item.get("voice_id") or item.get("voice") or "id-ID-GadisNeural"
    voice_en = item.get("voice_en") or "en-US-JennyNeural"
    global GEMINI_VOICE
    GEMINI_VOICE = item.get("gemini_voice") or GEMINI_VOICE
    color = item["color"]
    scenes = item["script"]["scenes"]
    seg_lists = [segments_of(sc) for sc in scenes]
    texts = [" ".join((sg.get("text") or "").strip() for sg in segs if (sg.get("text") or "").strip()) for segs in seg_lists]

    narr = None
    if GEMINI_KEY:
        try:
            narr = gemini_narration(texts, tmp)  # satu suara natural untuk seluruh video
        except VoiceUnavailable:
            if not ALLOW_EDGE:
                raise  # tunda video, jangan pakai suara robot
            print("PERINGATAN: Gemini TTS tidak tersedia, memakai edge-tts (ALLOW_EDGE_FALLBACK=1)")
    if narr is None:
        narr = []
        for i, segs in enumerate(seg_lists):
            path = build_narration(segs, voice_id, voice_en, tmp, i)
            narr.append((path, duration(path)))

    parts = []
    for i, sc in enumerate(scenes):
        audio, d = narr[i]
        pad = 0.7 if i == len(scenes) - 1 else 0.15
        parts.append(render_scene(i, sc["on_screen_text"], audio, d + pad, color,
                                  sc.get("bg_query") or item.get("prompt", ""), logo, tmp))
    lst = "%s/list.txt" % tmp
    open(lst, "w").write("".join("file '%s'\n" % p for p in parts))
    final = "%s/final.mp4" % tmp
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
         "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", final])
    return final


def main():
    if not URL or not TOKEN:
        sys.exit("APPS_SCRIPT_URL / WORKER_TOKEN belum di-set")
    q = api_get("queue")
    if not q.get("ok"):
        sys.exit("Queue error: %s" % q.get("error"))
    rows = q.get("rows", [])
    pause_until = float(q.get("pause_until") or 0)
    paused = pause_until > time.time() * 1000
    if paused:
        print("Antrean dijeda (kuota suara) sampai %s UTC" % datetime.fromtimestamp(pause_until / 1000, timezone.utc).strftime("%d %b %H:%M"))
    if "--check" in sys.argv:
        out = os.environ.get("GITHUB_OUTPUT")
        line = "count=%d\n" % (0 if paused else len(rows))
        if out:
            open(out, "a").write(line)
        print(line.strip())
        return
    if paused:
        return
    for item in rows[:MAX_VIDEOS]:
        row = item["row"]
        try:
            if not api_post({"action": "claim", "row": row}).get("ok"):
                continue
            with tempfile.TemporaryDirectory() as tmp:
                final = build_video(item, tmp)
                size = os.path.getsize(final) / 1e6
                print("row %d selesai render (%.1f MB), upload..." % (row, size))
                b64 = base64.b64encode(open(final, "rb").read()).decode()
            res = api_post({"action": "upload", "row": row, "filename": "video_%d_%d.mp4" % (row, int(time.time())), "data": b64})
            if not res.get("ok"):
                raise RuntimeError("Upload ditolak: %s" % res.get("error"))
            print("row %d DONE: %s" % (row, res.get("link")))
        except VoiceUnavailable as e:
            print("row %d DITUNDA %d menit: %s" % (row, e.minutes, e.reason))
            try:
                api_post({"action": "defer", "row": row, "minutes": e.minutes, "reason": e.reason})
            except Exception as e2:  # noqa
                print("gagal melaporkan penundaan:", e2)
            break  # hentikan run ini; dilanjutkan otomatis setelah jeda
        except Exception as e:  # noqa
            print("row %d ERROR: %s" % (row, e))
            try:
                api_post({"action": "fail", "row": row, "error": str(e)[:900]})
            except Exception as e2:  # noqa
                print("gagal lapor error:", e2)


if __name__ == "__main__":
    main()
