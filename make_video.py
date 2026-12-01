#!/usr/bin/env python3
"""Make one episode video from an approved script. Runs in GitHub Actions (video.yml).

Order of preference for the pictures:
  1. real AI video clips from the free Agnes service (waits for its queue, up to DEADLINE_MIN)
  2. realistic stills from Gemini (best effort)
  3. plain colour cards, so an episode is always produced
Voices (English, one per character): Gemini TTS, falling back to edge-tts. Subtitles only if SUBTITLES=1.
The result is sent to the Telegram chat.
"""
import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request

_m = re.search(r"\d{6,}:[A-Za-z0-9_-]{30,}", os.environ.get("TELEGRAM_TOKEN", ""))
TOKEN = _m.group(0) if _m else ""
CHAT = re.sub(r"\s+", "", os.environ.get("ALLOWED_CHAT_ID", ""))
GEMINI_KEY = re.sub(r"\s+", "", os.environ.get("GEMINI_API_KEY", ""))
AGNES_KEY = re.sub(r"\s+", "", os.environ.get("AGNES_API_KEY", ""))
STORE_URL = os.environ.get("STORE_URL", "").strip()
SCRIPT = os.environ.get("SCRIPT", "")
SUBTITLES = os.environ.get("SUBTITLES", "") == "1"
DEADLINE_MIN = float(os.environ.get("DEADLINE_MIN", "240"))
FAL_KEY = re.sub(r"\s+", "", os.environ.get("FAL_KEY", ""))
FAL_MODEL = os.environ.get("FAL_MODEL", "fal-ai/veo3.1/fast")
MAX_FAL_SCENES = int(os.environ.get("MAX_FAL_SCENES", "6"))
USE_AGNES = os.environ.get("NO_AGNES", "") == "" and bool(AGNES_KEY)
WORK = os.environ.get("WORK_DIR", "work")
BASE = "http://localhost:8765"
W, H, FPS = 720, 1280, 25
GAP = 0.3

# voice, rate, pitch
VOICES = {
    "pistachio": ("en-US-AndrewNeural", "-5%", "-5Hz"),
    "queenie": ("en-US-AriaNeural", "+0%", "+0Hz"),
    "radio": ("en-US-GuyNeural", "+20%", "+40Hz"),
}
DEFAULT_VOICE = ("en-US-JennyNeural", "+0%", "+0Hz")
ALLOWED_DURATIONS = [4, 5, 6, 8, 10, 12]


def log(*a):
    print(*a, flush=True)


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def parse(text):
    m = re.search(r"SCRIPT:\s*(.*?)\s*SCENES:\s*(.*?)\s*(?:DESCRIPTION:|HASHTAGS:|$)", text, re.S)
    if not m:
        raise ValueError("script has no SCRIPT/SCENES sections")
    lines = []
    for l in m.group(1).splitlines():
        mm = re.match(r"\s*([A-Za-z]+)\s*:\s*(.+)", l)
        if mm:
            lines.append((mm.group(1), mm.group(2).strip()))
    scenes = [s.strip().lstrip("-").strip() for s in m.group(2).splitlines() if s.strip().startswith("-")]
    title = re.search(r"TITLE:\s*(.+)", text)
    desc = re.search(r"DESCRIPTION:\s*(.+?)\s*(?:HASHTAGS:|$)", text, re.S)
    tags = re.search(r"HASHTAGS:\s*(.+)", text)
    if not lines:
        raise ValueError("script has no dialogue lines")
    if not scenes:
        scenes = ["A bright cozy apartment living room with a dog, a cat and a parrot"]
    return {"lines": lines, "scenes": scenes,
            "title": title.group(1).strip() if title else "The Apartment",
            "desc": desc.group(1).strip() if desc else "",
            "tags": tags.group(1).strip() if tags else ""}


def duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]).stdout
    return float(out.strip())


GEM_VOICES = {
    "pistachio": ("Enceladus", "in a soft, shy, nervous, apologetic voice, a little shaky"),
    "queenie": ("Gacrux", "in a haughty, smug, dramatic voice, like a spoiled queen"),
    "radio": ("Puck", "in a loud, excited, squawky, cheeky voice"),
}
GEM_DEFAULT = ("Kore", "in a warm, lively, natural voice")
TTS_MODELS = ["gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"]
_gem_dead = False


def gemini_tts(name, text, out_wav):
    """Natural, expressive voice from Gemini (free key). Raises on any failure."""
    voice, style = GEM_VOICES.get(name.lower(), GEM_DEFAULT)
    body = {"contents": [{"parts": [{"text": "Say %s: %s" % (style, text)}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    last = None
    for attempt in range(4):
        for model in TTS_MODELS[:1]:
            url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model
            req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
                "Content-Type": "application/json", "x-goog-api-key": GEMINI_KEY})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    data = json.loads(r.read())
                part = data["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
                pcm = out_wav[:-4] + ".pcm"
                with open(pcm, "wb") as f:
                    f.write(base64.b64decode(part))
                run(["ffmpeg", "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", pcm,
                     "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", out_wav])
                return
            except Exception as e:
                last = e
                code = getattr(e, "code", 0)
                log("gemini tts try", attempt + 1, repr(e)[:150])
                if code in (400, 403, 404):
                    raise
                time.sleep(20 if code == 429 else 5)
    raise last


def edge_tts(name, text, out_wav):
    voice, rate, pitch = VOICES.get(name.lower(), DEFAULT_VOICE)
    mp3 = out_wav[:-4] + ".mp3"
    run([sys.executable, "-m", "edge_tts", "--voice", voice, "--rate=" + rate, "--pitch=" + pitch,
         "--text", text, "--write-media", mp3])
    run(["ffmpeg", "-y", "-i", mp3, "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", out_wav])


def tts(name, text, out_wav):
    global _gem_dead
    if GEMINI_KEY and not _gem_dead and os.environ.get("NO_GEMINI_TTS", "") == "":
        try:
            gemini_tts(name, text, out_wav)
            if duration(out_wav) > 0.3:
                return
        except Exception as e:
            log("gemini tts failed, using edge-tts:", repr(e)[:150])
            _gem_dead = True
    edge_tts(name, text, out_wav)


def build_audio(lines):
    """Returns (path to the full audio, [(start, end, name, text)], total duration)."""
    gap = os.path.join(WORK, "gap.wav")
    run(["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", str(GAP),
         "-c:a", "pcm_s16le", gap])
    parts, timeline, t = [], [], 0.0
    for i, (name, text) in enumerate(lines):
        wav = os.path.join(WORK, "line%02d.wav" % i)
        tts(name, text, wav)
        d = duration(wav)
        timeline.append((t, t + d, name, text))
        t += d + GAP
        parts += [wav, gap]
    listing = os.path.join(WORK, "audio.txt")
    with open(listing, "w") as f:
        for p in parts:
            f.write("file '%s'\n" % os.path.abspath(p))
    full = os.path.join(WORK, "audio.wav")
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", listing, "-c:a", "pcm_s16le", full])
    return full, timeline, duration(full)


# ---------- pictures ----------

def curl(args, timeout=180):
    p = subprocess.run(["curl", "-s", *args], capture_output=True, text=True, timeout=timeout)
    return p.stdout


def agnes_start():
    subprocess.Popen("nohup npx --yes free-short-video > server.log 2>&1 &", shell=True)
    for _ in range(90):
        if subprocess.run(["curl", "-s", "-o", "/dev/null", BASE + "/"]).returncode == 0:
            curl(["-X", "POST", BASE + "/api/config", "--form-string", "api_key=" + AGNES_KEY])
            return True
        time.sleep(3)
    return False


def pick_duration(seconds):
    for d in ALLOWED_DURATIONS:
        if d >= seconds:
            return d
    return ALLOWED_DURATIONS[-1]


def agnes_scene(prompt, dur, out_path, deadline):
    """One real video clip. Waits for the queue while there is time left."""
    while time.time() < deadline:
        try:
            r = json.loads(curl(["-X", "POST", BASE + "/api/tasks/simple",
                                 "--form-string", "prompt=" + prompt, "--form-string", "mode=t2v",
                                 "--form-string", "duration=%d" % dur,
                                 "--form-string", "video_width=1280", "--form-string", "video_height=720",
                                 "--form-string", "video_size=720P"]))
        except Exception as e:
            log("agnes submit error:", e)
            return False
        tid = r.get("task_id")
        if not tid:
            log("agnes gave no task id:", str(r)[:200])
            return False
        st = {}
        while time.time() < deadline:
            time.sleep(15)
            try:
                st = json.loads(curl([BASE + "/api/tasks/" + tid]))
            except Exception:
                continue
            if st.get("status") in ("completed", "failed"):
                break
        if st.get("status") == "completed":
            curl(["-o", out_path, BASE + "/api/video/" + tid])
            if os.path.exists(out_path) and os.path.getsize(out_path) > 100000:
                return True
            log("agnes clip too small")
            return False
        msg = json.dumps(st)[:600]
        if "queue" in msg.lower() or "503" in msg:
            log("agnes queue is full, waiting 4 minutes")
            time.sleep(240)
            continue
        log("agnes failed:", msg)
        return False
    return False


CHARS = {
    "pistachio": "Pistachio is a small shy golden-cream puppy with floppy light-brown ears, big worried dark eyes and a green collar.",
    "queenie": "Queenie is a fluffy gray Persian cat with white cheeks, half-closed smug eyes and a tiny gold crown.",
    "radio": "Radio is a small green parrot with a red-orange crest and blue wing tips.",
}


def char_notes(scene):
    low = scene.lower()
    return " ".join(v for k, v in CHARS.items() if k in low)


def fal_call(method, url, body=None, timeout=60):
    req = urllib.request.Request(url, method=method, headers={
        "Authorization": "Key " + FAL_KEY, "Content-Type": "application/json"},
        data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def fal_scene(prompt, per, out_path):
    """One real video clip from fal.ai (paid, per second). Returns False on any problem."""
    dur = "4s" if per <= 4.5 else "6s" if per <= 6.5 else "8s"
    try:
        r = fal_call("POST", "https://queue.fal.run/" + FAL_MODEL,
                     {"prompt": prompt, "duration": dur, "aspect_ratio": "9:16",
                      "resolution": "720p", "generate_audio": False})
        status_url, result_url = r["status_url"], r["response_url"]
        log("fal request", r.get("request_id"), dur)
        end = time.time() + 20 * 60
        while time.time() < end:
            time.sleep(10)
            st = fal_call("GET", status_url)
            if st.get("status") == "COMPLETED":
                break
        else:
            log("fal timeout")
            return False
        res = fal_call("GET", result_url)
        url = res["video"]["url"]
        with urllib.request.urlopen(url, timeout=120) as r2, open(out_path, "wb") as f:
            f.write(r2.read())
        return os.path.getsize(out_path) > 100000
    except urllib.error.HTTPError as e:
        log("fal http error", e.code, e.read().decode()[:300])
        return False
    except Exception as e:
        log("fal error:", repr(e)[:300])
        return False


def gemini_image(prompt, out_path):
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent"
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
    req = urllib.request.Request(url, data=body, headers={"x-goog-api-key": GEMINI_KEY,
                                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read().decode())
    for p in data["candidates"][0]["content"]["parts"]:
        inline = p.get("inlineData") or p.get("inline_data")
        if inline:
            with open(out_path, "wb") as f:
                f.write(base64.b64decode(inline["data"]))
            return True
    return False


def norm_clip(src, out, dur):
    """Any clip to a vertical 720x1280 clip."""
    run(["ffmpeg", "-y", "-i", src, "-t", str(dur), "-an",
         "-vf", "scale=-2:%d,crop=%d:%d,fps=%d,setsar=1,tpad=stop_mode=clone:stop_duration=%d" % (H, W, H, FPS, int(dur) + 1),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", out])


def still_clip(img, out, dur):
    run(["ffmpeg", "-y", "-i", img, "-t", str(dur),
         "-vf", ("scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,"
                 "zoompan=z='min(zoom+0.0012,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=%d:s=%dx%d:fps=%d,setsar=1"
                 % (W * 2, H * 2, W * 2, H * 2, int(dur * FPS) + 5, W, H, FPS)),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-frames:v", str(int(dur * FPS)), out])


def card_clip(out, dur, i):
    colors = ["0x1f3a5f", "0x5f1f3a", "0x3a5f1f", "0x5f4a1f"]
    run(["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=%s:s=%dx%d:r=%d" % (colors[i % 4], W, H, FPS),
         "-t", str(dur), "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", out])


def make_pictures(scenes, total):
    """Returns (list of clip paths, which source was used)."""
    n = max(1, len(scenes))
    per = max(4.0, total / n)
    clips, used = [], set()
    deadline = time.time() + DEADLINE_MIN * 60
    fal_ok = True
    agnes_ok = USE_AGNES and agnes_start()
    if USE_AGNES and not agnes_ok:
        log("agnes server did not start")
    for i, scene in enumerate(scenes):
        out = os.path.join(WORK, "clip%02d.mp4" % i)
        raw = os.path.join(WORK, "raw%02d.mp4" % i)
        style = " Ultra realistic, natural light, vertical framing, no text, no subtitles."
        done = False
        if FAL_KEY and fal_ok and i < MAX_FAL_SCENES:
            fp = ("%s %s Photorealistic cinematic video, natural motion, the animals clearly move and act. "
                  "Vertical framing, no text, no subtitles, no speech." % (scene, char_notes(scene)))
            if fal_scene(fp, per, raw):
                norm_clip(raw, out, per)
                used.add("video")
                done = True
            else:
                fal_ok = False
        if not done and agnes_ok and time.time() < deadline:
            if agnes_scene(scene + style, pick_duration(per), raw, deadline):
                norm_clip(raw, out, pick_duration(per))
                used.add("video")
                done = True
        if not done and GEMINI_KEY:
            try:
                img = os.path.join(WORK, "img%02d.png" % i)
                if gemini_image("Photorealistic photo, vertical 9:16. " + scene + style, img):
                    still_clip(img, out, per)
                    used.add("stills")
                    done = True
            except Exception as e:
                log("gemini image failed:", str(e)[:200])
        if not done:
            card_clip(out, per, i)
            used.add("cards")
        clips.append(out)
    return clips, used


# ---------- assembling ----------

def pick_font():
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
              "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"):
        if os.path.exists(p):
            return p
    out = subprocess.run(["fc-match", "-f", "%{file}", "sans:bold"], capture_output=True, text=True).stdout
    return out.strip() or None


def assemble(clips, audio, timeline, total, out_path):
    listing = os.path.join(WORK, "clips.txt")
    with open(listing, "w") as f:
        for c in clips:
            f.write("file '%s'\n" % os.path.abspath(c))
    font = pick_font()
    filters = []
    for i, (a, b, name, text) in enumerate(timeline if SUBTITLES else []):
        fpart = "fontfile=%s:" % font if font else ""
        lines = textwrap.wrap(text, 24) or [""]
        n = len(lines)
        for j, line in enumerate(lines):
            tf = os.path.join(WORK, "sub%02d_%d.txt" % (i, j))
            with open(tf, "w", encoding="utf-8") as f:
                f.write(line.replace("\n", " ").replace("\r", " "))
            y = "h-260-%d" % ((n - j) * 62)
            filters.append("drawtext=%stextfile=%s:fontcolor=white:fontsize=46:"
                           "box=1:boxcolor=black@0.55:boxborderw=12:x=(w-text_w)/2:y=%s:"
                           "enable='between(t,%.2f,%.2f)'" % (fpart, tf, y, a, b + GAP / 2))
    vf = ",".join(filters) if filters else "null"
    run(["ffmpeg", "-y", "-stream_loop", "-1", "-f", "concat", "-safe", "0", "-i", listing,
         "-i", audio, "-t", "%.2f" % (total + 0.4), "-vf", vf,
         "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-shortest", out_path])


# ---------- telegram ----------

def send_text(text):
    out = curl(["-d", "chat_id=" + CHAT, "--data-urlencode", "text=" + text[:3900],
                "https://api.telegram.org/bot%s/sendMessage" % TOKEN])
    log("telegram text:", out[:300])


def send_video(path, caption):
    out = curl(["-F", "chat_id=" + CHAT, "-F", "supports_streaming=true",
                "--form-string", "caption=" + caption[:1000], "-F", "video=@" + path,
                "https://api.telegram.org/bot%s/sendVideo" % TOKEN], timeout=300)
    log("telegram video:", out[:300])
    return '"ok":true' in out


def main():
    if not TOKEN or not CHAT:
        sys.exit("TELEGRAM_TOKEN / ALLOWED_CHAT_ID missing")
    if os.path.isdir(WORK):
        shutil.rmtree(WORK)
    os.makedirs(WORK)
    try:
        ep = parse(SCRIPT)
        audio, timeline, total = build_audio(ep["lines"])
        log("audio seconds:", round(total, 1))
        clips, used = make_pictures(ep["scenes"], total)
        out = os.path.join(WORK, "episode.mp4")
        assemble(clips, audio, timeline, total, out)
    except Exception as e:
        log("FAILED:", repr(e))
        err = getattr(e, "stderr", "") or ""
        send_text("הפקת הסרטון נכשלה: %s %s" % (type(e).__name__, str(err)[-300:] or str(e)[:300]))
        raise
    kind = {"video": "סרטון אמיתי", "stills": "תמונות ריאליסטיות", "cards": "כרטיסי גיבוי (אין תמונות)"}
    note = "מקור התמונה: " + ", ".join(kind[k] for k in sorted(used))
    caption = "%s\n\n%s\n\n%s" % (ep["title"], ep["desc"], ep["tags"])
    if STORE_URL:
        caption += "\n\nOur store: %s (disclosure: this is our own store)" % STORE_URL
    if not send_video(out, caption):
        send_text("הסרטון נוצר אבל שליחה לטלגרם נכשלה. ראה את הלוג של ההרצה.")
        sys.exit(1)
    send_text("הסרטון מוכן. " + note)


if __name__ == "__main__":
    main()
