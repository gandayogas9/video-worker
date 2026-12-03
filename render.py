#!/usr/bin/env python3
"""Worker render video: ambil antrean dari Apps Script -> TTS (edge-tts) -> FFmpeg -> upload balik ke Apps Script (Drive)."""
import base64, json, os, random, subprocess, sys, tempfile, textwrap, time
import requests

URL = os.environ.get("APPS_SCRIPT_URL", "")
TOKEN = os.environ.get("WORKER_TOKEN", "")
PEXELS = os.environ.get("PEXELS_KEY", "")
W = int(os.environ.get("VIDEO_W", "1080"))
H = int(os.environ.get("VIDEO_H", "1920"))
MAX_VIDEOS = int(os.environ.get("MAX_VIDEOS", "5"))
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
        raise RuntimeError("Perintah gagal: " + " ".join(cmd[:3]) + "\n" + p.stderr[-600:])
    return p.stdout


def tts(text, voice, out):
    err = None
    for _ in range(3):
        try:
            subprocess.run(["edge-tts", "--voice", voice, "--text", text, "--write-media", out],
                           check=True, capture_output=True, timeout=120)
            if os.path.exists(out) and os.path.getsize(out) > 1000:
                return
        except Exception as e:  # noqa
            err = e
            time.sleep(3)
    raise RuntimeError("TTS gagal: %s" % err)


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]).strip())


def fetch_logo(url, out):
    if not url:
        return False
    try:
        r = requests.get(url, timeout=60)
        if r.status_code == 200 and len(r.content) > 200:
            open(out, "wb").write(r.content)
            run(["ffprobe", "-v", "error", out])  # pastikan bisa dibaca ffmpeg
            return True
    except Exception as e:  # noqa
        print("logo dilewati:", e)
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
                return True
    except Exception as e:  # noqa
        print("pexels dilewati:", e)
    return False


def render_scene(i, text, narration, voice, color, bg_query, logo, tmp):
    mp3 = "%s/s%d.mp3" % (tmp, i)
    tts(narration, voice, mp3)
    dur = duration(mp3) + 0.7
    bg = "%s/bg%d.mp4" % (tmp, i)
    has_bg = pexels_bg(bg_query, bg)

    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if has_bg:
        cmd += ["-stream_loop", "-1", "-i", bg]
    else:
        cmd += ["-f", "lavfi", "-i", "color=c=%s:s=%dx%d:r=30" % (color.replace("#", "0x"), W, H)]
    cmd += ["-i", mp3]
    if logo:
        cmd += ["-i", logo]

    fs = int(70 * S)
    lh = int(fs * 1.5)
    lines = textwrap.wrap(text, width=17) or [text]
    chain = "[0:v]scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,setsar=1,fps=30" % (W, H, W, H)
    if has_bg:
        chain += ",eq=brightness=-0.12"
    chain += "[v0];"
    last = "v0"
    if logo:
        chain += "[2:v]scale=%d:%d:force_original_aspect_ratio=decrease[lg];" % (int(420 * S), int(220 * S))
        chain += "[%s][lg]overlay=(W-w)/2:%d[v1];" % (last, int(110 * S))
        last = "v1"
    top = H / 2.0 - len(lines) * lh / 2.0
    for k, line in enumerate(lines):
        tf = "%s/t%d_%d.txt" % (tmp, i, k)
        open(tf, "w", encoding="utf-8").write(line)
        nxt = "d%d" % k
        chain += ("[%s]drawtext=fontfile=%s:textfile=%s:fontsize=%d:fontcolor=white:"
                  "x=(w-text_w)/2:y=%d:box=1:boxcolor=black@0.55:boxborderw=%d:alpha='min(1,t/0.6)'[%s];"
                  % (last, FONT, tf, fs, int(top + k * lh), int(16 * S), nxt))
        last = nxt
    chain += "[1:a]aresample=44100,apad[a]"

    out = "%s/scene%d.mp4" % (tmp, i)
    cmd += ["-filter_complex", chain, "-map", "[%s]" % last, "-map", "[a]", "-t", "%.2f" % dur,
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", "2M", "-maxrate", "2.5M", "-bufsize", "5M",
            "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k", out]
    run(cmd)
    return out


def build_video(item, tmp):
    logo_path = "%s/logo.img" % tmp
    logo = logo_path if fetch_logo(item.get("logo", ""), logo_path) else None
    voice, color = item["voice"], item["color"]
    scenes = item["script"]["scenes"]
    parts = []
    for i, s in enumerate(scenes):
        parts.append(render_scene(i, s["on_screen_text"], s["narration"], voice, color,
                                  s.get("bg_query") or item.get("prompt", ""), logo, tmp))
    if item.get("cta"):
        parts.append(render_scene(len(parts), item["cta"], item["cta"], voice, color, "", logo, tmp))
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
    if "--check" in sys.argv:
        out = os.environ.get("GITHUB_OUTPUT")
        line = "count=%d\n" % len(rows)
        if out:
            open(out, "a").write(line)
        print(line.strip())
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
        except Exception as e:  # noqa
            print("row %d ERROR: %s" % (row, e))
            try:
                api_post({"action": "fail", "row": row, "error": str(e)[:400]})
            except Exception as e2:  # noqa
                print("gagal lapor error:", e2)


if __name__ == "__main__":
    main()
