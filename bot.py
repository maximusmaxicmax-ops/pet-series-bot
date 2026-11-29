#!/usr/bin/env python3
"""Telegram bot for the pet comedy series.

Stateless: runs from GitHub Actions, no server. Uses only the standard library.
  python3 bot.py poll    answer new Telegram messages and button presses
  python3 bot.py daily   propose a new episode on its own

State lives in the Telegram chat itself: the idea is the first line of every
script message, so a button press carries everything the bot needs.
"""
import datetime
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request

# A pasted secret may carry newlines or extra text. Keep only what belongs.
_m = re.search(r"\d{6,}:[A-Za-z0-9_-]{30,}", os.environ.get("TELEGRAM_TOKEN", ""))
TOKEN = _m.group(0) if _m else ""
ALLOWED = re.sub(r"\s+", "", os.environ.get("ALLOWED_CHAT_ID", ""))
# The secret keeps the name ANTHROPIC_API_KEY so the workflow files need no change,
# but it holds a free Google Gemini key.
API_KEY = re.sub(r"\s+", "", os.environ.get("GEMINI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", ""))
MODEL = os.environ.get("MODEL", "gemini-flash-latest")
STORE_URL = os.environ.get("STORE_URL", "").strip()
MAX_TOKENS = 4000
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models"
MAX_PER_RUN = 5
HERE = os.path.dirname(os.path.abspath(__file__))

FORMAT = """
Write the episode in English, plain text, no markdown and no asterisks. Exact format:
TITLE: <short funny title>
SCRIPT:
<Character>: <one line>
(8 to 10 lines, 30 to 45 seconds, punchline at the end. Use only the names Pistachio, Queenie, Radio)
SCENES:
- <short visual description of a scene, realistic, camera and lighting>
(3 scenes)
DESCRIPTION: <two lines for YouTube, English>
HASHTAGS: <5 hashtags, English>
תרגום לעברית:
<a short Hebrew translation of the script lines, one line per script line, so the owner can approve it>
"""


def http_json(url, payload=None, headers=None, timeout=60):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def tg(method, **params):
    return http_json("https://api.telegram.org/bot%s/%s" % (TOKEN, method), params)


def models_to_try():
    """The chosen model first, then other stable Flash models, newest first."""
    yield MODEL
    yield "gemini-flash-lite-latest"
    try:
        r = http_json(GEMINI + "?pageSize=200", None, {"x-goog-api-key": API_KEY})
    except Exception:
        return
    names = [m["name"].split("/")[-1] for m in r.get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    for n in sorted((n for n in names if re.fullmatch(r"gemini-[\d.]+-flash(-lite)?", n)), reverse=True):
        yield n


def llm(system, user):
    body = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"maxOutputTokens": MAX_TOKENS}}
    head = {"x-goog-api-key": API_KEY}
    r, last, tried = None, None, set()
    start = time.time()
    for model in models_to_try():
        if model in tried:
            continue
        tried.add(model)
        if len(tried) > 4 or time.time() - start > 170:
            break
        for attempt in range(2):
            if time.time() - start > 170:
                break
            try:
                r = http_json("%s/%s:generateContent" % (GEMINI, model), body, head, timeout=80)
                break
            except urllib.error.HTTPError as e:
                last = e
                if e.code not in (404, 429, 500, 503):
                    raise
                if e.code == 404:
                    break  # unknown model: go to the next one
                time.sleep(3)  # busy: wait and retry once, then try another model
            except (TimeoutError, socket.timeout, urllib.error.URLError) as e:
                last = e  # slow or unreachable: try again, then another model
                time.sleep(2)
        if r is not None:
            break
    if r is None:
        raise last or RuntimeError("no model answered")
    cands = r.get("candidates") or []
    if not cands:
        raise RuntimeError("blocked")
    parts = cands[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts).strip()


def bible():
    with open(os.path.join(HERE, "series.md"), encoding="utf-8") as f:
        return f.read()


def write_episode(idea, again=False):
    user = "Episode idea (may be in Hebrew): " + idea
    if again:
        user += "\nWrite a completely different version from the previous one."
    text = llm(bible() + "\n" + FORMAT, user)
    return ("רעיון: %s\n\n%s" % (idea, text))[:3800]


def send_episode(chat_id, idea, again=False):
    tg("sendMessage", chat_id=chat_id, text=write_episode(idea, again),
       reply_markup={"inline_keyboard": [[
           {"text": "אשר", "callback_data": "ok"},
           {"text": "גרסה אחרת", "callback_data": "redo"}]]})


def idea_from(text):
    first = (text or "").split("\n", 1)[0]
    return first[len("רעיון: "):] if first.startswith("רעיון: ") else first


def publish_pack(text):
    text = text.split("\nתרגום לעברית")[0].rstrip()  # the Hebrew part is for approval only
    footer = "\n\nFor YouTube: add the description and hashtags. "
    if STORE_URL:
        footer += "Our store: %s (disclosure: this is our own store)" % STORE_URL
    return ("אושר. חבילת פרסום:\n\n" + text)[:3800 - len(footer)] + footer


def start_video(text):
    """Ask GitHub to run the video workflow for an approved script."""
    repo, gh = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GH_TOKEN", "")
    if not (repo and gh):
        return False
    script = text.split("\nתרגום לעברית")[0].strip()[:60000]
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/actions/workflows/video.yml/dispatches" % repo,
        data=json.dumps({"ref": "main", "inputs": {"script": script}}).encode(),
        headers={"Authorization": "Bearer " + gh, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=30).read()
    return True


HELP = ("שלח לי רעיון לפרק במשפט אחד ואכתוב תסריט לאישור.\n"
        "כל בוקר אציע גם רעיון בעצמי.")


def handle(update):
    cb = update.get("callback_query")
    msg = update.get("message")
    chat_id = (cb["message"]["chat"]["id"] if cb else msg["chat"]["id"]) if (cb or msg) else None
    if chat_id is None:
        return
    if not ALLOWED:
        tg("sendMessage", chat_id=chat_id,
           text="מזהה הצ'אט שלך: %s\nשמור אותו כ-ALLOWED_CHAT_ID ב-Secrets של GitHub." % chat_id)
        return
    if str(chat_id) != ALLOWED:
        return
    if cb:
        try:  # Telegram only accepts this for a few seconds; a late press must still be handled
            tg("answerCallbackQuery", callback_query_id=cb["id"])
        except Exception:
            pass
        text = cb["message"].get("text", "")
        try:  # already removed by an earlier press: harmless
            tg("editMessageReplyMarkup", chat_id=chat_id,
               message_id=cb["message"]["message_id"], reply_markup={"inline_keyboard": []})
        except Exception:
            pass
        if cb.get("data") == "ok":
            tg("sendMessage", chat_id=chat_id, text=publish_pack(text))
            try:
                if start_video(text):
                    tg("sendMessage", chat_id=chat_id,
                       text="התחלתי להפיק סרטון. זה לוקח בין כמה דקות לכמה שעות, ואשלח אותו לכאן.")
            except Exception as e:
                tg("sendMessage", chat_id=chat_id, text="לא הצלחתי להתחיל הפקת סרטון: %s" % describe(e))
        elif cb.get("data") == "redo":
            send_episode(chat_id, idea_from(text), again=True)
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return
    if text.startswith("/"):
        tg("sendMessage", chat_id=chat_id, text=HELP)
        return
    send_episode(chat_id, text[:300])


def describe(e):
    """Error kind plus the server's own message (HTTP code and reason), with secrets masked."""
    text = type(e).__name__
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            body = ""
        text += " %s %s" % (e.code, body)
    for secret in (API_KEY, TOKEN):
        if secret:
            text = text.replace(secret, "***")
    return text


def poll():
    updates = tg("getUpdates", timeout=0,
                 allowed_updates=["message", "callback_query"]).get("result", [])
    if not updates:
        return
    # Confirm first: at most once, so a crash never repeats a paid call.
    tg("getUpdates", offset=max(u["update_id"] for u in updates) + 1, limit=1, timeout=0)
    for u in updates[:MAX_PER_RUN]:
        try:
            handle(u)
        except Exception as e:
            chat = (u.get("callback_query", {}).get("message", {}) or u.get("message", {})).get("chat", {}).get("id")
            if chat and str(chat) == ALLOWED:
                tg("sendMessage", chat_id=chat, text="משהו נכשל: %s" % describe(e))


def daily():
    if not ALLOWED:
        sys.exit("ALLOWED_CHAT_ID is not set")
    today = datetime.date.today().isoformat()
    idea = llm(bible(), "Suggest one idea for today's episode (%s). One sentence only, no title, no explanation." % today)
    send_episode(ALLOWED, idea.splitlines()[0][:300])


def main():
    if not TOKEN:
        sys.exit("TELEGRAM_TOKEN is not set")
    mode = sys.argv[1] if len(sys.argv) > 1 else "poll"
    daily() if mode == "daily" else poll()


if __name__ == "__main__":
    main()
