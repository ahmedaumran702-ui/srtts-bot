#!/usr/bin/env python3
"""SRTTS Telegram bot - text and documents to voice, four voices.

Runs as a long-polling worker (BOT_MODE=polling, the default) or behind a
webhook (BOT_MODE=webhook with WEBHOOK_URL and PORT).
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

def _load_secret_env():
    """Render secret files land in /etc/secrets/<name>; load them as env vars."""
    for path in ("/etc/secrets/nateq.env", "/etc/secrets/nateq"):
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip())
        except Exception:  # noqa: BLE001
            pass


_load_secret_env()

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
BASE = os.environ.get("SRTTS_BASE", os.path.dirname(os.path.abspath(__file__)))
PTTS = os.environ.get("PTTS_BIN", os.path.join(BASE, "bin", "ptts"))
MODELS = os.path.join(BASE, "models")
WORK = os.environ.get("WORK_DIR", "/tmp/srtts-work")
STATE_FILE = os.path.join(BASE, "state.json")
BOT_MODE = os.environ.get("BOT_MODE", "polling").lower()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
SECRET = os.environ.get("WEBHOOK_SECRET", "srtts").strip() or "srtts"
OWNER_ID = os.environ.get("OWNER_ID", "").strip()
OWNER_USERNAME = os.environ.get("OWNER_USERNAME", "").strip().lstrip("@")
MAX_CHARS = int(os.environ.get("MAX_CHARS", "6000"))
CHUNK_CHARS = min(400, int(os.environ.get("CHUNK_CHARS", "380")))
MAX_PARTS = int(os.environ.get("MAX_PARTS", "20"))
DEV_NAME = os.environ.get("DEV_NAME", "أحمد وائل عمران 01")
DEV_CONTACT = os.environ.get("DEV_CONTACT", "@AhmedWaelOmran01")

VOICES = {
    "hasnaa": {"label": "حسناء", "voice": "ar/voices/hasnaa3.safetensors"},
    "marwan": {"label": "مروان", "voice": "ar/voices/marwan.safetensors"},
    "ahmed": {"label": "مالك", "voice": "ar/voices/ahmed.safetensors"},
    "ryan": {"label": "ريان", "voice": "en/voices/ryan.safetensors"},
}
SPEEDS = {"0.75": "٠٫٧٥×", "1": "١×", "1.25": "١٫٢٥×", "1.5": "١٫٥×"}
DEFAULT_STATE = {"voice": "hasnaa", "speed": "1", "caption": True}

STATE_PREFIX = "SRTTS-STATE:"

_state = {}
_state_lock = threading.Lock()
_synth_lock = threading.Lock()
_store_lock = threading.Lock()

os.makedirs(WORK, exist_ok=True)


def log(msg):
    print(f"[srtts] {msg}", flush=True)


# ---------------------------------------------------------------- persistence
def _ffmpeg():
    p = os.environ.get("FFMPEG_BIN")
    if p and os.path.exists(p):
        return p
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return "ffmpeg"


FFMPEG = _ffmpeg()


def default_store():
    return {
        "channels": [],      # forced subscription: [{"id": -100..., "title": "..."}]
        "banned": [],
        "users": {},
        "chats": {},
    }


def load_state():
    """State lives in a pinned message in the owner's chat, mirrored to disk."""
    global _state
    store = default_store()
    if OWNER_ID:
        try:
            data = api("getChat", chat_id=OWNER_ID)
            pinned = (data.get("result") or {}).get("pinned_message") or {}
            text = pinned.get("text") or ""
            if text.startswith(STATE_PREFIX):
                store.update(json.loads(text[len(STATE_PREFIX):]))
                log("state loaded from pinned message")
        except Exception as exc:  # noqa: BLE001
            log(f"pinned state unavailable: {exc}")
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                disk = json.load(fh)
            for key, value in disk.items():
                store.setdefault(key, value)
                if not store[key]:
                    store[key] = value
        except Exception as exc:  # noqa: BLE001
            log(f"state file unreadable: {exc}")
    with _state_lock:
        _state = store


def save_state():
    with _store_lock:
        with _state_lock:
            payload = json.dumps(_state, ensure_ascii=False)
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except Exception as exc:  # noqa: BLE001
            log(f"state file write failed: {exc}")
        if not OWNER_ID:
            return
        text = STATE_PREFIX + payload
        if len(text) > 3900:
            text = STATE_PREFIX + json.dumps(
                {"channels": _state.get("channels", []), "banned": _state.get("banned", []),
                 "users": {}, "chats": _state.get("chats", {})}, ensure_ascii=False)
        try:
            data = api("getChat", chat_id=OWNER_ID)
            pinned = (data.get("result") or {}).get("pinned_message") or {}
            if pinned and (pinned.get("text") or "").startswith(STATE_PREFIX):
                api("editMessageText", chat_id=OWNER_ID, message_id=pinned["message_id"], text=text)
            else:
                sent = api("sendMessage", chat_id=OWNER_ID, text=text, disable_notification=True)
                mid = (sent.get("result") or {}).get("message_id")
                if mid:
                    api("pinChatMessage", chat_id=OWNER_ID, message_id=mid, disable_notification=True)
        except Exception as exc:  # noqa: BLE001
            log(f"pinned state save failed: {exc}")


def get_prefs(chat_id):
    with _state_lock:
        prefs = dict(_state.setdefault("chats", {}).get(str(chat_id), DEFAULT_STATE))
        return prefs


def set_prefs(chat_id, **kw):
    with _state_lock:
        chats = _state.setdefault("chats", {})
        prefs = dict(DEFAULT_STATE)
        prefs.update(chats.get(str(chat_id), {}))
        prefs.update(kw)
        chats[str(chat_id)] = prefs
    threading.Thread(target=save_state, daemon=True).start()


def note_user(user):
    if not user:
        return
    uid = str(user.get("id"))
    with _state_lock:
        users = _state.setdefault("users", {})
        is_new = uid not in users
        entry = users.get(uid, {})
        entry.update({
            "name": " ".join(filter(None, [user.get("first_name"), user.get("last_name")])),
            "username": user.get("username", ""),
            "last": int(time.time()),
        })
        users[uid] = entry
    if is_new:
        threading.Thread(target=save_state, daemon=True).start()
        if OWNER_ID and uid != OWNER_ID:
            name = entry.get("name") or "—"
            uname = f"@{entry['username']}" if entry.get("username") else "—"
            send(
                OWNER_ID,
                "*مستخدم جديد بدأ البوت*\n\n"
                f"الاسم: {name}\n"
                f"اسم المستخدم: {uname}\n"
                f"المعرّف: {uid}\n"
                f"اللغة: {user.get('language_code','—')}\n"
                f"حساب مدفوع: {'نعم' if user.get('is_premium') else 'لا'}\n"
                f"الوقت: {time.strftime('%Y-%m-%d %H:%M')}",
                markdown=True,
            )


# ---------------------------------------------------------------- telegram
def api(method, files=None, http_timeout=60, **params):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    for attempt in range(3):
        try:
            if files:
                r = requests.post(url, data=params, files=files, timeout=http_timeout)
            else:
                r = requests.post(url, data=params, timeout=http_timeout)
            data = r.json()
            if not data.get("ok"):
                log(f"{method} failed: {data}")
            return data
        except Exception as exc:  # noqa: BLE001
            log(f"{method} error ({attempt}): {exc}")
            time.sleep(1.5 * (attempt + 1))
    return {"ok": False}


def send(chat_id, text, keyboard=None, markdown=False):
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if markdown:
        params["parse_mode"] = "Markdown"
    if keyboard:
        params["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    return api("sendMessage", **params)


def edit(chat_id, message_id, text, keyboard=None):
    params = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if keyboard:
        params["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    return api("editMessageText", **params)


def send_voice(chat_id, path, caption=None, duration=None, keyboard=None):
    with open(path, "rb") as fh:
        files = {"voice": ("voice.ogg", fh, "audio/ogg")}
        params = {"chat_id": chat_id}
        if caption:
            params["caption"] = caption[:1000]
        if duration:
            params["duration"] = int(duration)
        if keyboard:
            params["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
        return api("sendVoice", files=files, http_timeout=180, **params)


def send_audio(chat_id, path, title=None, caption=None, keyboard=None):
    with open(path, "rb") as fh:
        files = {"audio": (os.path.basename(path), fh, "audio/mpeg")}
        params = {"chat_id": chat_id}
        if title:
            params["title"] = title[:64]
        if caption:
            params["caption"] = caption[:1000]
        if keyboard:
            params["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
        return api("sendAudio", files=files, http_timeout=600, **params)


def download_file(file_id, dest):
    data = api("getFile", file_id=file_id)
    if not data.get("ok"):
        return None
    path = data["result"]["file_path"]
    url = f"https://api.telegram.org/file/bot{TOKEN}/{path}"
    with requests.get(url, stream=True, timeout=180) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(65536):
                fh.write(chunk)
    return dest


# ---------------------------------------------------------------- identity
def is_owner(user):
    if not user:
        return False
    if OWNER_ID and str(user.get("id")) == OWNER_ID:
        return True
    if OWNER_USERNAME and (user.get("username") or "").lower() == OWNER_USERNAME.lower():
        return True
    return False


def is_banned(user):
    with _state_lock:
        return str(user.get("id")) in _state.get("banned", [])


# ---------------------------------------------------------------- keyboards
def back_row():
    return [{"text": "رجوع", "callback_data": "s:main"}]


def main_keyboard(chat_id, owner=False):
    """Root menu: sections only."""
    rows = [
        [{"text": "التحويل إلى صوت", "callback_data": "s:conv"},
         {"text": "الملفات", "callback_data": "s:files"}],
        [{"text": "المحادثة مع الذكاء الاصطناعي", "callback_data": "s:ai"}],
        [{"text": "التنزيل", "callback_data": "s:dl"},
         {"text": "الإعدادات", "callback_data": "s:settings"}],
        [{"text": "المميزات", "callback_data": "m:features"},
         {"text": "عن البوت", "callback_data": "m:about"}],
    ]
    return {"inline_keyboard": rows}


def section_keyboard(chat_id, section, owner=False):
    prefs = get_prefs(chat_id)
    if section == "conv":
        rows = [
            [{"text": "أرسل النص الآن", "callback_data": "m:howto"}],
            [{"text": f"الصوت: {VOICES[prefs['voice']]['label']}", "callback_data": "m:voices"},
             {"text": f"السرعة: {SPEEDS[prefs['speed']]}", "callback_data": "m:speed"}],
            [{"text": "متابعة من حيث توقفت", "callback_data": "m:resume"},
             {"text": "إيقاف القراءة", "callback_data": "m:stop"}],
        ]
    elif section == "files":
        rows = [
            [{"text": "إرسال ملف للقراءة", "callback_data": "m:file"}],
            [{"text": "إرسال صورة لوصفها", "callback_data": "m:photohint"}],
        ]
    elif section == "ai":
        rows = [
            [{"text": "اسأل سؤالك", "callback_data": "m:ai"}],
            [{"text": "تغيير النموذج", "callback_data": "m:models"}],
        ]
    elif section == "dl":
        rows = [
            [{"text": "تنزيل الصوت فقط", "callback_data": "m:dl:audio"}],
            [{"text": "تنزيل الفيديو", "callback_data": "m:dl:video"}],
        ]
    elif section == "settings":
        rows = [
            [{"text": f"الصوت: {VOICES[prefs['voice']]['label']}", "callback_data": "m:voices"},
             {"text": f"السرعة: {SPEEDS[prefs['speed']]}", "callback_data": "m:speed"}],
            [{"text": "التواصل مع المطور", "callback_data": "m:dev"}],
        ]
        if owner:
            rows.append([{"text": "لوحة التحكم", "callback_data": "m:panel"}])
    else:
        return main_keyboard(chat_id, owner)
    rows.append(back_row())
    return {"inline_keyboard": rows}


SECTION_TITLES = {
    "conv": "التحويل إلى صوت",
    "files": "الملفات",
    "ai": "المحادثة مع الذكاء الاصطناعي",
    "dl": "التنزيل",
    "settings": "الإعدادات",
}


def voice_keyboard(chat_id):
    prefs = get_prefs(chat_id)
    rows = []
    for key, v in VOICES.items():
        mark = "• " if key == prefs["voice"] else ""
        rows.append([{"text": f"{mark}{v['label']}", "callback_data": f"v:{key}"}])
    return {"inline_keyboard": rows}


def speed_keyboard(chat_id):
    prefs = get_prefs(chat_id)
    row = []
    for key, label in SPEEDS.items():
        mark = "• " if key == prefs["speed"] else ""
        row.append({"text": f"{mark}{label}", "callback_data": f"s:{key}"})
    return {"inline_keyboard": [row]}


def panel_keyboard():
    with _state_lock:
        channels = list(_state.get("channels", []))
        users = len(_state.get("users", {}))
        banned = len(_state.get("banned", []))
    rows = [
        [{"text": "إضافة قناة اشتراك إجباري", "callback_data": "p:add"}],
        [{"text": "حذف قناة", "callback_data": "p:del"}],
        [{"text": f"المستخدمون: {users}", "callback_data": "p:users"}, {"text": f"المحظورون: {banned}", "callback_data": "p:bans"}],
        [{"text": "رسالة جماعية", "callback_data": "p:cast"}],
    ]
    if channels:
        rows.append([{"text": "القنوات المضافة: " + " ، ".join(c["title"] for c in channels), "callback_data": "p:none"}])
    return {"inline_keyboard": rows}


# ---------------------------------------------------------------- membership
def missing_channels(user_id):
    with _state_lock:
        channels = list(_state.get("channels", []))
    missing = []
    for ch in channels:
        try:
            data = api("getChatMember", chat_id=ch["id"], user_id=user_id)
            status = (data.get("result") or {}).get("status")
            if status in ("left", "kicked", None):
                missing.append(ch)
        except Exception:  # noqa: BLE001
            continue
    return missing


def gate(chat_id, user, reply_to=None):
    missing = missing_channels(user.get("id"))
    if not missing:
        return True
    rows = [[{"text": f"{ch['title']}", "url": ch.get("url") or "https://t.me/"}] for ch in missing]
    rows.append([{"text": "تحققت من الاشتراك", "callback_data": "chk"}])
    send(chat_id, "لاستخدام البوت، يرجى الاشتراك في القنوات التالية أولًا:", {"inline_keyboard": rows})
    return False


# ---------------------------------------------------------------- text work
ARABIC_RE = re.compile(r"[\u0600-\u06FF]")


def is_arabic(text):
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return True
    return len(ARABIC_RE.findall("".join(letters))) / max(1, len(letters)) >= 0.25


def clean_text(text):
    text = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\u061c\ufeff]", " ", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\s+([،؛:,.!?؟])", r"\1", text)
    text = re.sub(r"([،؛.!?؟])(?=[^\s\d])", r"\1 ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


SENT_SPLIT = re.compile(r"(?<=[.!?؟۔।،؛:])\s+|\n+")


def chunk_text(text, limit=CHUNK_CHARS):
    text = clean_text(text)
    sentences = [s.strip() for s in SENT_SPLIT.split(text) if s and s.strip()]
    chunks, cur = [], ""
    for s in sentences:
        while len(s) > limit:
            head, s = s[:limit], s[limit:]
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(head)
        if not cur:
            cur = s
        elif len(cur) + 1 + len(s) <= limit:
            cur = f"{cur} {s}"
        else:
            chunks.append(cur)
            cur = s
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


def extract_pdf(path):
    try:
        out = subprocess.run(["pdftotext", "-enc", "UTF-8", path, "-"], capture_output=True, timeout=180)
        text = out.stdout.decode("utf-8", "replace")
        if out.returncode == 0 and len(text.strip()) > 20:
            return text
    except Exception:  # noqa: BLE001
        pass
    from pypdf import PdfReader

    reader = PdfReader(path)
    return "\n".join((p.extract_text() or "") for p in reader.pages)


def extract_docx(path):
    import docx

    doc = docx.Document(path)
    out = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            out.append(" | ".join(c.text.strip() for c in row.cells))
    return "\n".join(out)


def extract_text_file(path):
    for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as fh:
                return fh.read()
        except UnicodeDecodeError:
            continue
    return ""


def extract(path, name):
    lower = (name or "").lower()
    if lower.endswith(".pdf"):
        return extract_pdf(path)
    if lower.endswith(".docx"):
        return extract_docx(path)
    if lower.endswith((".doc", ".rtf", ".odt", ".epub")):
        return None
    return extract_text_file(path)


# ---------------------------------------------------------------- synthesis
_tts_cache = {}
_tts_lock = threading.Lock()

PY_VOICE = {"hasnaa": "hasnaa3", "marwan": "marwan", "ahmed": "ahmed", "ryan": "ryan"}


def _py_engine(model, voice_name):
    import ptts

    key = (model, voice_name)
    with _tts_lock:
        engine = _tts_cache.get(key)
        if engine is None:
            for old_key in list(_tts_cache):
                if old_key[0] != model:
                    _tts_cache.pop(old_key, None)
            engine = ptts.TTS(
                model=os.path.join(MODELS, model),
                lang=model,
                quant="q4k",
                voice=voice_name,
            )
            _tts_cache[key] = engine
    return engine


def _write_wav(path, audio, sample_rate):
    import wave

    import numpy as np

    x = audio
    if x.dtype != np.int16:
        x = (np.clip(x, -1.0, 1.0) * 32767).astype(np.int16)
    with wave.open(path, "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(int(sample_rate))
        fh.writeframes(x.tobytes())


def synth(text, voice_key, lang, out_wav, speed="1"):
    """Binary first: it keeps memory flat on a 512 MB instance (no resident model)."""
    model = "en" if (voice_key == "ryan" or lang == "en") else "ar"
    started = time.time()
    v = VOICES[voice_key]
    voice_path = v["voice"] if model == "ar" or voice_key == "ryan" else VOICES["ryan"]["voice"]
    cmd = [
        PTTS, text, "-m", os.path.join(MODELS, model), "--weights", "model.q4k.gguf",
        "--quant", "q4k", "--lang", model, "-v", os.path.join(MODELS, voice_path), "-o", out_wav,
    ]
    with _synth_lock:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if proc.returncode == 0 and os.path.exists(out_wav):
            log(f"synthesised {len(text)} chars in {time.time() - started:.2f}s (binary)")
        else:
            log(proc.stderr[-1500:])
            log("binary failed, trying the python library")
            engine = _py_engine(model, PY_VOICE.get(voice_key, "hasnaa3"))
            audio = engine.synth(text)
            _write_wav(out_wav, audio, engine.sample_rate)
            log(f"synthesised {len(text)} chars in {time.time() - started:.2f}s (library)")
    if speed and speed != "1":
        tmp = out_wav + ".spd.wav"
        subprocess.run([FFMPEG, "-y", "-v", "error", "-i", out_wav, "-filter:a", f"atempo={speed}", tmp], check=True)
        os.replace(tmp, out_wav)
    return out_wav


def join_mp3(parts, out_mp3):
    if len(parts) == 1:
        os.replace(parts[0], out_mp3)
        log(f"single part -> {out_mp3}")
        return out_mp3
    listfile = out_mp3 + ".list.txt"
    with open(listfile, "w", encoding="utf-8") as fh:
        for path in parts:
            fh.write("file '%s'\n" % path.replace("'", "'\\''"))
    try:
        subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0",
                        "-i", listfile, "-c", "copy", out_mp3], check=True)
    finally:
        os.remove(listfile)
    log(f"joined {len(parts)} mp3 parts -> {out_mp3} ({os.path.getsize(out_mp3)} bytes)")
    return out_mp3


def to_mp3(wav_path, mp3_path):
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-i", wav_path, "-c:a", "libmp3lame",
         "-b:a", "64k", "-ar", "44100", "-ac", "1", mp3_path],
        check=True,
    )
    return mp3_path


def to_ogg(wav_path, ogg_path):
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-i", wav_path, "-c:a", "libopus", "-b:a", "32k",
         "-ar", "48000", "-ac", "1", ogg_path],
        check=True,
    )
    return ogg_path


# ---------------------------------------------------------------- handlers
WELCOME = (
    "مرحبًا بك في *ناطق* — Nateq.\n\n"
    "مساعد عربي يكتب لك ويقرأ لك: تكتب له أو ترسل له صورة أو ملفًا، "
    "فيجيبك كتابةً، ويستطيع أن يحوّل أي نص إلى ملف صوتي واحد بأحد أربعة أصوات.\n\n"
    "*ما يستطيع فعله الآن:*\n"
    "• يجيب عن أي سؤال كتابةً، ويقرأ لك الجواب بصوته إن طلبت.\n"
    "• يحوّل أي نص إلى ملف صوتي كامل، بأربعة أصوات وسرعة تختارها.\n"
    "• يقرأ ملفات PDF وWord والملفات النصية.\n"
    "• يصف أي صورة ترسلها.\n"
    "• ينزّل الصوت من رابط فيديو أو صوت.\n\n"
    "كل شيء من الأزرار في القائمة."
)

ABOUT = (
    "*ناطق — مساعد ذكي بالعربية*\n\n"
    "يكتب ويقرأ، ويعمل بالكامل من الأزرار:\n"
    "• يجيب عن أي سؤال كتابةً، ويقرأ الجواب بصوته عند الطلب.\n"
    "• يحوّل أي نص إلى ملف صوتي واحد كامل، بأربعة أصوات عربية.\n"
    "• يقرأ ملفات PDF وWord والنصوص.\n"
    "• يصف أي صورة ترسلها.\n"
    "• ينزّل الصوت من روابط الفيديو.\n\n"
    "الأصوات: مالك، حسناء، مروان، ريان. ولكل صوت سرعة قراءة تختارها.\n"
    "النص الطويل يصلك كاملًا في ملف صوتي واحد.\n\n"
    "من تطوير: " + DEV_NAME
)


FEATURES = (
    "*ما يستطيع ناطق فعله الآن*\n\n"
    "• يحوّل أي نص إلى ملف صوتي واحد كامل، بلا تقسيم.\n"
    "• أربعة أصوات عربية: مالك، حسناء، مروان، ريان.\n"
    "• سرعة قراءة تختارها لكل صوت.\n"
    "• يقرأ ملفات PDF وWord والملفات النصية.\n"
    "• النص الطويل يصلك كاملًا في ملف صوتي واحد.\n"
    "• يجيب عن أي سؤال كتابةً.\n"
    "• يقرأ لك الجواب بصوته بضغطة زر.\n"
    "• تختار نموذج الذكاء الاصطناعي من داخل قسم المحادثة.\n"
    "• يصف أي صورة ترسلها بالعربية.\n"
    "• يفرّغ الرسائل الصوتية إلى نص، حتى مئة رسالة في اليوم.\n"
    "• ينزّل الصوت من روابط الفيديو.\n"
    "• يعمل كله من الأزرار، بلا أوامر ولا كتابة معقّدة.\n\n"
    "ملاحظة صادقة: بعض روابط يوتيوب ترفض التنزيل من السيرفر، وجرّب رابطًا آخر.\n"
    "والصور التي يصفها هي الصور التي ترسلها كصورة، لا كملف."
)


# ---------------------------------------------------------------- reading jobs
_jobs = {}
_jobs_lock = threading.Lock()


def react(chat_id, message_id, emoji):
    if not message_id:
        return
    try:
        api("setMessageReaction", chat_id=chat_id, message_id=message_id,
            reaction=json.dumps([{"type": "emoji", "emoji": emoji}]))
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())


class Job:
    def __init__(self, chat_id, text, voice, speed, source_id=None):
        self.chat_id = chat_id
        self.text = text
        self.voice = voice
        self.speed = speed
        self.chunks = chunk_text(text)[:MAX_PARTS]
        self.idx = 0
        self.cancelled = False
        self.started = time.time()
        self.source_id = source_id
        self.ticker_stop = threading.Event()
        self.percent = 0
        self.notice_id = None
        self.dir = os.path.join(WORK, f"{chat_id}-{uuid.uuid4().hex[:12]}")
        os.makedirs(self.dir, exist_ok=True)


def job_keyboard():
    return {"inline_keyboard": [[
        {"text": "إعادة", "callback_data": "j:repeat"},
        {"text": "تغيير الصوت", "callback_data": "j:voice"},
        {"text": "إيقاف القراءة", "callback_data": "j:stop"},
    ]]}


def current_job(chat_id):
    with _jobs_lock:
        return _jobs.get(chat_id)


_chat_locks = {}
_chat_locks_guard = threading.Lock()


def _chat_lock(chat_id):
    with _chat_locks_guard:
        lock = _chat_locks.get(chat_id)
        if lock is None:
            lock = threading.Lock()
            _chat_locks[chat_id] = lock
        return lock


def _run_serialized(job):
    lock = _chat_lock(job.chat_id)
    if lock.locked():
        send(job.chat_id, "نصك في الانتظار، وسيبدأ تحويله بعد انتهاء النص الحالي.")
    with lock:
        run_job(job)


def start_job(chat_id, text, voice, speed, source_id=None):
    job = Job(chat_id, text, voice, speed, source_id)
    with _jobs_lock:
        _jobs[chat_id] = job
    threading.Thread(target=_run_serialized, args=(job,), daemon=True).start()
    return job


def progress_bar(percent):
    percent = max(0, min(100, int(percent)))
    filled = int(round(percent / 10))
    return "\u2588" * filled + "\u2591" * (10 - filled) + f"  {percent}%"


def _status(chat_id, message_id, text):
    if message_id:
        edit(chat_id, message_id, text)
    else:
        send(chat_id, text)


def _run_ticker(job, chat_id, notice_id, voice_label):
    started = time.time()
    while not job.ticker_stop.wait(20):
        elapsed = int(time.time() - started)
        if elapsed < 45 and not job.notice_id:
            continue
        if not job.notice_id:
            sent = send(chat_id, f"جارٍ التحويل إلى صوت {voice_label}\n{progress_bar(job.percent)}")
            job.notice_id = (sent or {}).get("result", {}).get("message_id")
        else:
            _status(chat_id, job.notice_id,
                    f"جارٍ التحويل إلى صوت {voice_label}\n{progress_bar(job.percent)}\n"
                    f"مضى {elapsed} ثانية.")


def run_job(job):
    chat_id = job.chat_id
    total = max(1, len(job.chunks))
    first = job.idx
    voice_label = VOICES[job.voice]["label"]
    log(f"job start: {len(job.text)} chars, {total} chunks, voice={job.voice}")
    for i, ch in enumerate(job.chunks):
        log(f"chunk {i + 1}/{total}: {len(ch)} chars, first10={ch[:10]!r}, last10={ch[-10:]!r}")
    react(chat_id, job.source_id, "\u23f3")
    notice_id = None
    threading.Thread(target=_run_ticker, args=(job, chat_id, notice_id, voice_label), daemon=True).start()
    parts = []
    failed = None
    try:
        while job.idx < total:
            if job.cancelled:
                break
            chunk = job.chunks[job.idx]
            lang = "en" if not is_arabic(chunk) else "ar"
            base = os.path.join(job.dir, f"part-{job.idx}")
            wav = base + ".wav"
            try:
                synth(chunk, job.voice, lang, wav, job.speed)
                if not os.path.exists(wav):
                    raise RuntimeError("لم يُكتب ملف الصوت")
                part_mp3 = base + ".mp3"
                to_mp3(wav, part_mp3)
                os.remove(wav)
                parts.append(part_mp3)
            except Exception as exc:  # noqa: BLE001
                log(traceback.format_exc())
                failed = exc
                break
            job.idx += 1
            set_prefs(chat_id, resume=job.idx if job.idx < total else 0)
            job.percent = int(job.idx * 100 / total)
            if job.notice_id:
                _status(chat_id, job.notice_id,
                        f"جارٍ التحويل إلى صوت {voice_label}\n{progress_bar(job.percent)}")

        audio_path = None
        if parts and not job.cancelled:
            try:
                mp3 = os.path.join(job.dir, "all.mp3")
                join_mp3(parts, mp3)
                audio_path = mp3
                for path in parts:
                    if os.path.exists(path) and path != mp3:
                        os.remove(path)
            except Exception as exc:  # noqa: BLE001
                log(traceback.format_exc())
                failed = failed or exc

        if job.cancelled:
            for path in parts:
                if os.path.exists(path):
                    os.remove(path)
            send(chat_id, "تم إيقاف التحويل.")
            send(chat_id, "أرسل نصًا جديدًا في أي وقت.", main_keyboard(chat_id, False))
            return

        if audio_path:
            caption = "تكملة من حيث توقفت" if first else None
            sent = send_audio(chat_id, audio_path, title="ناطق — تحويل النص إلى كلام",
                              caption=caption, keyboard=job_keyboard())
            try:
                os.remove(audio_path)
            except OSError:
                pass
            if sent.get("ok"):
                set_prefs(chat_id, resume=0)
                react(chat_id, job.source_id, "\U0001f44d")
            else:
                send(chat_id, "تعذر إرسال الملف الصوتي إلى تليجرام. أعد المحاولة بعد قليل.")
        elif failed is not None:
            send(chat_id, f"تعذر تحويل النص: {failed}. جرّب نصًا أقصر أو أعد المحاولة.")
        else:
            send(chat_id, "لم أتمكن من تجهيز الصوت. أعد المحاولة.")
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
        send(chat_id, "حدث خطأ غير متوقع أثناء التحويل. أعد المحاولة.")
    finally:
        job.ticker_stop.set()
        try:
            for name in os.listdir(job.dir):
                os.remove(os.path.join(job.dir, name))
            os.rmdir(job.dir)
        except OSError:
            pass


def resume_job(chat_id):
    prefs = get_prefs(chat_id)
    text = prefs.get("last_text")
    if not text:
        send(chat_id, "لا يوجد نص محفوظ لمتابعته. أرسل نصًا أو ملفًا أولًا.")
        return
    start = int(prefs.get("resume") or 0)
    job = Job(chat_id, text, prefs["voice"], prefs["speed"])
    if start >= len(job.chunks):
        send(chat_id, "تم تحويل هذا النص بالكامل. أرسل نصًا جديدًا.")
        return
    job.idx = start
    with _jobs_lock:
        _jobs[chat_id] = job
    send(chat_id, "أتابع من حيث توقفت.")
    threading.Thread(target=run_job, args=(job,), daemon=True).start()


def repeat_last(chat_id):
    job = current_job(chat_id)
    if not job or job.idx == 0:
        send(chat_id, "لا يوجد مقطع لإعادته.")
        return
    idx = max(0, job.idx - 1)
    chunk = job.chunks[idx]
    lang = "en" if not is_arabic(chunk) else "ar"
    base = os.path.join(WORK, f"{chat_id}-rep-{int(time.time() * 1000)}")
    wav, mp3 = base + ".wav", base + ".mp3"
    try:
        synth(chunk, job.voice, lang, wav, job.speed)
        to_mp3(wav, mp3)
        send_audio(chat_id, mp3, title="ناطق — إعادة",
                   caption=f"إعادة الجزء {idx + 1} من {len(job.chunks)}")
    except Exception as exc:  # noqa: BLE001
        send(chat_id, f"تعذرت الإعادة: {exc}")
    finally:
        for path in (wav, mp3):
            if os.path.exists(path):
                os.remove(path)


def stop_job(chat_id):
    job = current_job(chat_id)
    if not job:
        send(chat_id, "لا توجد قراءة جارية.")
        return
    job.cancelled = True


AI_SYSTEM = (
    "أنت مساعد ذكي عام. أجب بالعربية الفصحى بإيجاز وبخطوات عملية، "
    "وبكود عند الحاجة، بلا رموز تعبيرية. إن طلب المستخدم ملفات أو كودًا فاكتبه "
    "داخل كتلة كود محددة بثلاث علامات مائلة عكسية مع اسم اللغة."
)


AI_MODELS = {
    "groq": {"label": "Atlas", "kind": "groq"},
    "pollinations": {"label": "Nova", "kind": "openai",
                     "url": "https://text.pollinations.ai/openai", "model": "openai"},
    "gpt4omini": {"label": "Orion", "kind": "openai",
                  "url": "https://viscodev.x10.mx/gpt-4o-mini/api.php", "model": "gpt-4o-mini"},
    "gpt35": {"label": "Vertex", "kind": "openai",
              "url": "https://viscodev.x10.mx/GPT-3.5/api.php", "model": "GPT-3.5"},
    "gemini": {"label": "Pulse", "kind": "openai",
               "url": "https://bokachda.duckdns.org/ask-ai", "model": "gemini_3_7"},
    "qwen": {"label": "Prism", "kind": "openai",
             "url": "https://nexus-gateway.schoolofmindlight.workers.dev/chat", "model": "qwen/qwen3-32b"},
    "deepseek": {"label": "Apex", "kind": "openai",
                 "url": "https://nexus-gateway.schoolofmindlight.workers.dev/chat", "model": "deepseek/deepseek-chat"},
    "gpt5mini": {"label": "Falcon", "kind": "openai",
                 "url": "https://nexus-gateway.schoolofmindlight.workers.dev/chat", "model": "openai/gpt-5-mini"},
}


def model_keyboard(chat_id):
    prefs = get_prefs(chat_id)
    current = prefs.get("ai_model", "groq")
    rows = []
    for key, info in AI_MODELS.items():
        mark = "• " if key == current else ""
        rows.append([{"text": f"{mark}{info['label']}", "callback_data": f"m:setmodel:{key}"}])
    return {"inline_keyboard": rows}


def ask_openai_compatible(url, model, question):
    r = requests.post(url, json={
        "model": model,
        "messages": [{"role": "system", "content": AI_SYSTEM},
                     {"role": "user", "content": question}],
        "max_tokens": 700,
    }, timeout=90)
    data = r.json()
    if "choices" in data:
        return (data["choices"][0].get("message", {}).get("content") or "").strip()
    if isinstance(data, dict) and data.get("response"):
        return str(data["response"]).strip()
    log(f"provider {url} -> {str(data)[:200]}")
    return ""


GROQ_FALLBACKS = ["llama-3.1-8b-instant", "llama-3.3-70b-versatile",
                  "openai/gpt-oss-20b", "qwen/qwen3-32b", "gemma2-9b-it"]


def groq_models(key):
    try:
        r = requests.get("https://api.groq.com/openai/v1/models",
                         headers={"Authorization": f"Bearer {key}"}, timeout=30)
        if r.ok:
            ids = [m.get("id") for m in r.json().get("data", []) if m.get("id")]
            log(f"groq models available: {ids[:12]}")
            return ids
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
    return []


def ask_ai(question, chat_id=None):
    prefs = get_prefs(chat_id) if chat_id else {}
    chosen = prefs.get("ai_model", "groq")
    info = AI_MODELS.get(chosen)
    if info and info["kind"] == "openai":
        try:
            answer = ask_openai_compatible(info["url"], info["model"], question)
            if answer:
                log(f"ai answered via {chosen}")
                return answer
        except Exception:  # noqa: BLE001
            log(traceback.format_exc())
        log(f"{chosen} failed, falling back to groq")
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if key:
        models = [os.environ.get("GROQ_MODEL", "").strip()] if os.environ.get("GROQ_MODEL") else []
        available = groq_models(key)
        ordered = [m for m in models if m] + [m for m in GROQ_FALLBACKS if m in available]
        ordered += [m for m in available if m not in ordered and "whisper" not in m and "tts" not in m]
        for model in ordered[:4]:
            try:
                r = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": model,
                        "messages": [{"role": "system", "content": AI_SYSTEM},
                                     {"role": "user", "content": question}],
                        "max_tokens": 700,
                        "temperature": 0.3,
                    },
                    timeout=60,
                )
                data = r.json()
                if "choices" in data:
                    answer = data["choices"][0]["message"]["content"].strip()
                    if answer:
                        log(f"ai answered via groq/{model}")
                        return answer
                else:
                    log(f"groq {model} error: {str(data)[:300]}")
            except Exception:  # noqa: BLE001
                log(traceback.format_exc())
    try:
        r = requests.post(
            "https://text.pollinations.ai/openai",
            json={"model": "openai", "messages": [
                {"role": "system", "content": AI_SYSTEM},
                {"role": "user", "content": question}]},
            timeout=90,
        )
        if r.ok:
            data = r.json()
            answer = (data.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
            if answer:
                log("ai answered via pollinations/openai")
                return answer
        else:
            log(f"pollinations post status {r.status_code}")
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
    try:
        r = requests.get("https://text.pollinations.ai/" +
                         requests.utils.quote(question), timeout=90)
        if r.ok and r.text.strip():
            log("ai answered via pollinations get")
            return r.text.strip()
        log(f"pollinations get status {r.status_code}")
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
    return ""


_ASR_ERR = {"msg": "", "daily": False}


def transcribe(path):
    """Return the transcript, or "" and leave the reason in _ASR_ERR."""
    key = os.environ.get("GROQ_API_KEY", "").strip()
    _ASR_ERR["daily"] = False
    if not key:
        _ASR_ERR["msg"] = "لا يوجد مفتاح Groq"
        return ""
    ext = os.path.splitext(path)[1].lower()
    mime = {".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg",
            ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
            ".mp4": "video/mp4", ".webm": "audio/webm"}.get(ext, "audio/ogg")
    models = [os.environ.get("GROQ_ASR_MODEL", "").strip(), "whisper-large-v3-turbo",
              "whisper-large-v3"]
    seen = []
    for model in models:
        if not model or model in seen:
            continue
        seen.append(model)
        try:
            with open(path, "rb") as fh:
                r = requests.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {key}"},
                    files={"file": (os.path.basename(path), fh, mime)},
                    data={"model": model, "language": "ar", "response_format": "json"},
                    timeout=180,
                )
            if r.ok:
                text = (r.json().get("text") or "").strip()
                log(f"asr ok ({model}): {len(text)} chars")
                _ASR_ERR["msg"] = ""
                return text
            _ASR_ERR["msg"] = f"{model}: {r.status_code} {r.text[:220]}"
            body_low = (r.text or "").lower()
            _ASR_ERR["daily"] = (r.status_code == 429 and
                                 ("per day" in body_low or "rpd" in body_low))
            log(f"asr error {model} {r.status_code}: {r.text[:220]}")
            if r.status_code in (401, 403) or _ASR_ERR.get("daily"):
                break
        except Exception:  # noqa: BLE001
            _ASR_ERR["msg"] = f"{model}: {traceback.format_exc()[-180:]}"
            log(traceback.format_exc())
    return ""


_MODELS_CACHE = {"ids": [], "ts": 0.0}


def groq_model_ids():
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        return []
    if _MODELS_CACHE["ids"] and time.time() - _MODELS_CACHE["ts"] < 600:
        return _MODELS_CACHE["ids"]
    try:
        r = requests.get("https://api.groq.com/openai/v1/models",
                         headers={"Authorization": f"Bearer {key}"}, timeout=30)
        if r.ok:
            ids = [m.get("id", "") for m in r.json().get("data", [])]
            _MODELS_CACHE.update({"ids": ids, "ts": time.time()})
            return ids
        log(f"models error {r.status_code}: {r.text[:200]}")
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
    return []


def vision_candidates():
    env = os.environ.get("GROQ_VISION_MODEL", "").strip()
    picked = []
    for mid in groq_model_ids():
        low = mid.lower()
        if ("vision" in low or "llama-4" in low or "-vl" in low
                or "scout" in low or "maverick" in low or "pixtral" in low):
            picked.append(mid)
    out = []
    for mid in ([env] if env else []) + picked:
        if mid and mid not in out:
            out.append(mid)
    return out


_GEMINI_CACHE = {"ids": [], "ts": 0.0}


def gemini_model_ids():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return []
    if _GEMINI_CACHE["ids"] and time.time() - _GEMINI_CACHE["ts"] < 600:
        return _GEMINI_CACHE["ids"]
    try:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                         params={"key": key, "pageSize": 200}, timeout=30)
        if r.ok:
            ids = []
            for m in r.json().get("models", []):
                if "generateContent" in (m.get("supportedGenerationMethods") or []):
                    ids.append((m.get("name") or "").replace("models/", ""))
            _GEMINI_CACHE.update({"ids": ids, "ts": time.time()})
            return ids
        log(f"gemini models error {r.status_code}: {r.text[:200]}")
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
    return []


def gemini_candidates():
    env = os.environ.get("GEMINI_VISION_MODEL", "").strip()
    picked = []
    for mid in gemini_model_ids():
        low = mid.lower()
        if "image" in low or "tts" in low or "audio" in low or "embedding" in low:
            continue
        if "flash" in low or "pro" in low:
            picked.append(mid)
    picked.sort(key=lambda m: (0 if "2.5-flash" in m else 1 if "flash" in m else 2, len(m)))
    out = []
    for mid in ([env] if env else []) + picked:
        if mid and mid not in out:
            out.append(mid)
    return out[:4]


def gemini_describe(path, question):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return "", "", "لا يوجد مفتاح Gemini"
    try:
        import base64
        import mimetypes
        mime = mimetypes.guess_type(path)[0] or "image/jpeg"
        if mime not in ("image/jpeg", "image/png", "image/webp", "image/heic"):
            mime = "image/jpeg"
        with open(path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode()
        cands = gemini_candidates()
        if not cands:
            return "", "", "لا يوجد موديل Gemini متاح"
        last = ""
        for model in cands:
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    params={"key": key},
                    json={"contents": [{"parts": [
                        {"text": question},
                        {"inline_data": {"mime_type": mime, "data": b64}},
                    ]}]},
                    timeout=120,
                )
            except Exception:  # noqa: BLE001
                last = f"{model}: {traceback.format_exc()[-140:]}"
                continue
            if r.ok:
                try:
                    parts = r.json()["candidates"][0]["content"]["parts"]
                    txt = "".join(p.get("text", "") for p in parts).strip()
                except Exception:  # noqa: BLE001
                    txt = ""
                if txt:
                    log(f"gemini vision ok: {model}")
                    return txt, f"gemini:{model}", ""
                last = f"{model}: رد فارغ"
            else:
                last = f"{model}: {r.status_code} {r.text[:180]}"
                log(f"gemini vision fail: {last}")
                if r.status_code in (400, 403):
                    continue
        return "", "", last
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
        return "", "", traceback.format_exc()[-200:]


def describe_image(path, question="صف هذه الصورة بالعربية الفصحى بإيجاز."):
    """Return (text, model_used, error_text)."""
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        gtxt, gmodel, gerr = gemini_describe(path, question)
        if gtxt:
            return gtxt, gmodel, ""
        return "", "", gerr or "لا يوجد مفتاح Groq"
    try:
        size = os.path.getsize(path)
        if size > 3500000:
            return "", "", f"حجم الصورة كبير: {size} بايت"
        import base64
        with open(path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode()
        cands = vision_candidates()
        last = "لا يوجد موديل صور في مفتاح Groq"
        if not cands:
            log("no groq vision model listed")
        for model in cands:
            try:
                r = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": [
                            {"type": "text", "text": question},
                            {"type": "image_url",
                             "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        ]}],
                        "max_tokens": 500,
                    },
                    timeout=120,
                )
            except Exception:  # noqa: BLE001
                last = f"{model}: {traceback.format_exc()[-160:]}"
                log(f"vision exception: {last}")
                continue
            if r.ok:
                try:
                    txt = (r.json()["choices"][0]["message"]["content"] or "").strip()
                except Exception:  # noqa: BLE001
                    txt = ""
                if txt:
                    log(f"vision ok: {model}")
                    return txt, model, ""
                last = f"{model}: رد فارغ"
            else:
                last = f"{model}: {r.status_code} {r.text[:180]}"
                log(f"vision fail: {last}")
                if r.status_code in (401, 403):
                    break
        log(f"groq vision unavailable, trying gemini: {last[:120]}")
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
        last = traceback.format_exc()[-160:]
    gtxt, gmodel, gerr = gemini_describe(path, question)
    if gtxt:
        return gtxt, gmodel, ""
    return "", "", (last + " | " + gerr)[:400]


EXT_BY_LANG = {"python": "py", "py": "py", "javascript": "js", "js": "js", "json": "json",
               "html": "html", "css": "css", "bash": "sh", "sh": "sh", "sql": "sql",
               "php": "php", "java": "java", "kotlin": "kt", "text": "txt", "": "txt"}


def send_code_files(chat_id, answer):
    import re as _re
    import zipfile
    blocks = _re.findall(r"```([A-Za-z0-9_+-]*)\s*\n(.*?)```", answer, _re.S)
    if not blocks:
        return
    folder = os.path.join(WORK, f"files-{chat_id}-{int(time.time() * 1000)}")
    os.makedirs(folder, exist_ok=True)
    paths = []
    try:
        for i, (lang, code) in enumerate(blocks, 1):
            ext = EXT_BY_LANG.get(lang.lower(), "txt")
            path = os.path.join(folder, f"file{i}.{ext}")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(code.rstrip() + "\n")
            paths.append(path)
        if len(paths) == 1:
            send_document(chat_id, paths[0])
        else:
            zip_path = os.path.join(WORK, f"files-{chat_id}-{int(time.time() * 1000)}.zip")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for path in paths:
                    zf.write(path, os.path.basename(path))
            send_document(chat_id, zip_path)
            os.remove(zip_path)
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
    finally:
        for path in paths:
            if os.path.exists(path):
                os.remove(path)
        try:
            os.rmdir(folder)
        except OSError:
            pass


def send_document(chat_id, path):
    try:
        with open(path, "rb") as fh:
            files = {"document": (os.path.basename(path), fh)}
            api("sendDocument", files=files, http_timeout=300, chat_id=chat_id)
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())


def download_media(chat_id, url, mode, message_id=None):
    react(chat_id, message_id, "\u23f3")
    folder = os.path.join(WORK, f"dl-{chat_id}-{int(time.time() * 1000)}")
    os.makedirs(folder, exist_ok=True)
    try:
        fmt = "bestaudio/best" if mode == "audio" else "best[filesize<45M]/best"
        cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-playlist",
               "-f", fmt, "-o", os.path.join(folder, "%(title).60s.%(ext)s"), url]
        if mode == "audio":
            cmd[4:4] = ["-x", "--audio-format", "mp3"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        files = [os.path.join(folder, f) for f in os.listdir(folder)]
        if proc.returncode != 0 or not files:
            err = (proc.stderr or "").strip().splitlines()
            reason = "الموقع رفض التنزيل من السيرفر." if "Sign in to confirm" in (proc.stderr or "") else "تعذر التنزيل."
            send(chat_id, reason + (" " + err[-1][:200] if err else ""))
            return
        path = max(files, key=os.path.getsize)
        if os.path.getsize(path) > 50 * 1024 * 1024:
            send(chat_id, "الملف أكبر من حد تليجرام وهو 50 ميجابايت.")
            return
        send_document(chat_id, path)
        react(chat_id, message_id, "\U0001f44d")
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
        send(chat_id, "تعذر التنزيل.")
    finally:
        try:
            for f in os.listdir(folder):
                os.remove(os.path.join(folder, f))
            os.rmdir(folder)
        except OSError:
            pass


def handle_text(chat_id, text, message_id=None):
    prefs = get_prefs(chat_id)
    text = clean_text(text)
    if not text:
        return
    if len(text) > MAX_CHARS:
        send(chat_id, f"النص طويل بعض الشيء ({len(text)} حرفًا). الحد الأقصى في المرة الواحدة {MAX_CHARS} حرفًا، "
                      "أو أرسله كملف لأقرأه كاملًا.")
        return
    if prefs.get("dl_mode") and text.strip().startswith("http"):
        mode = prefs.get("dl_mode")
        set_prefs(chat_id, dl_mode=None)
        download_media(chat_id, text.strip(), mode, message_id)
        return

    if prefs.get("section") == "ai" or prefs.get("ai_mode"):
        set_prefs(chat_id, ai_mode=False)
        send(chat_id, "جارٍ التفكير…")
        answer = ask_ai(text, chat_id)
        if not answer:
            send(chat_id, "تعذر الوصول إلى خدمة الذكاء الاصطناعي الآن. أعد المحاولة بعد قليل.")
            return
        set_prefs(chat_id, last_text=answer, resume=0)
        send(chat_id, answer,
             {"inline_keyboard": [[{"text": "اقرأ الجواب بصوت", "callback_data": "ai:read"},
                                   {"text": "رجوع", "callback_data": "s:main"}]]})
        send_code_files(chat_id, answer)
        return
    set_prefs(chat_id, last_text=text, resume=0)
    start_job(chat_id, text, prefs["voice"], prefs["speed"])


def handle_document(chat_id, doc, user):
    name = doc.get("file_name") or "file"
    if (doc.get("file_size") or 0) > 20 * 1024 * 1024:
        send(chat_id, "الملف كبير جدًا. الحد الأقصى 20 ميجابايت.")
        return
    lower = name.lower()
    if lower.endswith((".doc", ".rtf", ".odt", ".epub")):
        send(chat_id, "هذه الصيغة غير مدعومة مباشرة. حوّل الملف إلى PDF أو docx ثم أرسله.")
        return
    notice = send(chat_id, f"جارٍ تنزيل الملف «{name}» وقراءته…")
    notice_id = (notice or {}).get("result", {}).get("message_id")
    local = os.path.join(WORK, f"{chat_id}-{int(time.time() * 1000)}-{re.sub(r'[^A-Za-z0-9._-]', '_', name)}")
    try:
        if not download_file(doc["file_id"], local):
            raise RuntimeError("download failed")
        text = extract(local, name)
        if text is None:
            raise RuntimeError("unsupported")
        text = clean_text(text)
        log(f"document {name}: extracted {len(text)} chars")
        if len(text) < 20:
            msg = "الملف لا يحتوي على نص قابل للقراءة، قد يكون صورة ممسوحة."
            if notice_id:
                edit(chat_id, notice_id, msg)
            else:
                send(chat_id, msg)
            return
        if notice_id:
            api("deleteMessage", chat_id=chat_id, message_id=notice_id)
        if len(text) > MAX_CHARS:
            send(chat_id, f"الملف طويل ({len(text)} حرفًا)، وسأقرأ أول {MAX_CHARS} حرفًا منه في هذه المرة.")
        handle_text(chat_id, text[:MAX_CHARS])
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
        msg = "لم أتمكن من قراءة هذا الملف. جرّب PDF أو docx أو ملفًا نصيًا."
        if notice_id:
            edit(chat_id, notice_id, msg)
        else:
            send(chat_id, msg)
    finally:
        if os.path.exists(local):
            os.remove(local)


def panel(chat_id, message_id=None):
    text = ("*لوحة التحكم*\n\n"
            "من هنا تتحكم في البوت: قنوات الاشتراك الإجباري، والمستخدمون، والحظر، والرسائل الجماعية.")
    kb = panel_keyboard()
    if message_id:
        edit(chat_id, message_id, text, kb)
    else:
        send(chat_id, text, kb, markdown=True)


def handle_callback(cq):
    chat_id = cq["message"]["chat"]["id"]
    user = cq.get("from") or {}
    data = cq.get("data", "")
    api("answerCallbackQuery", callback_query_id=cq["id"])
    message_id = cq["message"]["message_id"]

    if data == "m:features":
        try:
            api("editMessageText", chat_id=chat_id, message_id=message_id,
                text=FEATURES, parse_mode="Markdown",
                reply_markup=json.dumps({"inline_keyboard": [back_row()]}, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            send(chat_id, FEATURES, {"inline_keyboard": [back_row()]}, markdown=True)
        return

    if data.startswith("s:"):
        section = data.split(":", 1)[1]
        set_prefs(chat_id, section=None if section == "main" else section)
        owner = is_owner(user)
        kb = main_keyboard(chat_id, owner) if section == "main" else section_keyboard(chat_id, section, owner)
        title = "القائمة الرئيسية" if section == "main" else SECTION_TITLES.get(section, "القائمة")
        try:
            api("editMessageText", chat_id=chat_id, message_id=message_id,
                text=title, reply_markup=json.dumps(kb, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            log(traceback.format_exc())
        return

    if data.startswith("m:"):
        act = data.split(":", 1)[1]
        owner = is_owner(user)
        if act == "panel":
            if owner:
                panel(chat_id)
            return
        if act == "voices":
            send(chat_id, "اختر الصوت:", voice_keyboard(chat_id))
            return
        if act == "speed":
            send(chat_id, "اختر سرعة القراءة:", speed_keyboard(chat_id))
            return
        if act == "file":
            send(chat_id, "أرسل الملف نفسه من زر المشبك: PDF أو Word أو ملف نصي.")
            return
        if act == "howto":
            send(chat_id, "أرسل النص في رسالة، أو اضغط زر المشبك وأرسل ملفًا.")
            return
        if act == "resume":
            resume_job(chat_id)
            return
        if act == "stop":
            stop_job(chat_id)
            return
        if act == "dev":
            send(chat_id, f"*التواصل مع المطور*\n\n{DEV_NAME}\n{DEV_CONTACT}\n\n"
                          "لأي اقتراح أو مشكلة في البوت، تواصل معي على الحساب أعلاه.", markdown=True)
            return
        if act == "ai:read":
            prefs = get_prefs(chat_id)
            last = prefs.get("last_text") or ""
            if not last.strip():
                send(chat_id, "لا يوجد جواب سابق لأقرأه.")
                return
            send(chat_id, "جارٍ قراءة الجواب بصوت.")
            start_job(chat_id, last, prefs["voice"], prefs["speed"], None)
            return
        if act == "about":
            send(chat_id, ABOUT, markdown=True)
            return
        if act.startswith("dl:"):
            mode = act.split(":", 1)[1]
            set_prefs(chat_id, dl_mode=mode)
            send(chat_id, "أرسل رابط الفيديو الآن.")
            return
        if act == "photohint":
            send(chat_id, "أرسل الصورة نفسها من زر المشبك، وسأصفها لك كتابةً.")
            return
        if act == "models":
            send(chat_id, "اختر نموذج الذكاء الاصطناعي:", model_keyboard(chat_id))
            return
        if act.startswith("setmodel:"):
            key = act.split(":", 1)[1]
            if key in AI_MODELS:
                set_prefs(chat_id, ai_model=key)
                send(chat_id, f"تم اختيار النموذج: {AI_MODELS[key]['label']}.", main_keyboard(chat_id, owner))
            return
        if act == "ai":
            set_prefs(chat_id, ai_mode=True, section="ai")
            send(chat_id, "اكتب سؤالك، أي سؤال، وسأجيبك كتابةً.")
            return
        return

    if data.startswith("j:"):
        act = data.split(":", 1)[1]
        if act == "repeat":
            repeat_last(chat_id)
        elif act == "stop":
            stop_job(chat_id)
        elif act == "voice":
            send(chat_id, "اختر الصوت الذي تريد القراءة به:", voice_keyboard(chat_id))
        return

    if data == "chk":
        if gate(chat_id, user):
            send(chat_id, "تم تأكيد اشتراكك. أرسل النص أو الملف.", main_keyboard(chat_id, is_owner(user)))
        return

    if data.startswith("v:"):
        key = data.split(":", 1)[1]
        if key in VOICES:
            set_prefs(chat_id, voice=key)
            job = current_job(chat_id)
            if job:
                job.voice = key
            send(chat_id, f"تم تغيير الصوت إلى {VOICES[key]['label']}.", main_keyboard(chat_id, is_owner(user)))
        return

    if data.startswith("s:"):
        key = data.split(":", 1)[1]
        if key in SPEEDS:
            set_prefs(chat_id, speed=key)
            send(chat_id, f"تم تغيير السرعة إلى {SPEEDS[key]}.", main_keyboard(chat_id, is_owner(user)))
        return

    if not data.startswith("p:"):
        return
    if not is_owner(user):
        send(chat_id, "هذا الأمر لصاحب البوت فقط.")
        return

    action = data.split(":", 1)[1]
    if action == "none":
        return
    if action == "add":
        send(chat_id, "أرسل معرّف القناة أو رابطها (مثال: @mnb2t أو https://t.me/mnb2t أو -1001234567890).")
        set_prefs(chat_id, pending="add_channel")
        return
    if action == "del":
        with _state_lock:
            channels = list(_state.get("channels", []))
        if not channels:
            send(chat_id, "لا توجد قنوات مضافة.")
            return
        rows = [[{"text": f"حذف: {c['title']}", "callback_data": f"p:rm:{i}"}] for i, c in enumerate(channels)]
        edit(chat_id, message_id, "اختر القناة التي تريد حذفها:", {"inline_keyboard": rows})
        return
    if action.startswith("rm:"):
        idx = int(action.split(":", 1)[1])
        with _state_lock:
            channels = _state.get("channels", [])
            if 0 <= idx < len(channels):
                removed = channels.pop(idx)
            else:
                removed = None
        save_state()
        send(chat_id, f"تم حذف القناة: {removed['title']}" if removed else "غير موجودة.", main_keyboard(chat_id, True))
        return
    if action == "users":
        with _state_lock:
            users = dict(_state.get("users", {}))
        total = len(users)
        recent = sorted(users.items(), key=lambda kv: kv[1].get("last", 0), reverse=True)[:10]
        lines = [f"إجمالي المستخدمين: {total}", "", "آخر 10:"]
        for uid, info in recent:
            lines.append(f"• {info.get('name','')} @{info.get('username','')} — {uid}")
        send(chat_id, "\n".join(lines))
        return
    if action == "bans":
        with _state_lock:
            banned = list(_state.get("banned", []))
        send(chat_id, "المحظورون:\n" + ("\n".join(banned) if banned else "لا أحد") +
             "\n\nللحظر أو فك الحظر: /ban <id> أو /unban <id>")
        return
    if action == "cast":
        send(chat_id, "أرسل الرسالة التي تريد إرسالها إلى جميع المستخدمين كما هي.")
        set_prefs(chat_id, pending="broadcast")
        return


def broadcast(text):
    with _state_lock:
        users = list(_state.get("users", {}).keys())
    sent = 0
    for uid in users:
        res = api("sendMessage", chat_id=uid, text=text, disable_web_page_preview=True)
        if res.get("ok"):
            sent += 1
        time.sleep(0.05)
    return sent


def add_channel(chat_id, raw):
    raw = raw.strip()
    if raw.startswith("https://t.me/"):
        raw = "@" + raw.split("t.me/")[1].split("/")[0].split("?")[0]
    if raw and not raw.startswith(("@", "-")) and not raw.lstrip("-").isdigit():
        raw = "@" + raw
    data = api("getChat", chat_id=raw)
    if not data.get("ok"):
        send(chat_id, "لم أجد هذه القناة. تأكد من أن البوت عضو فيها ومن صحة المعرّف.")
        return False
    result = data["result"]
    title = result.get("title") or raw
    username = result.get("username")
    entry = {"id": result["id"], "title": title,
             "url": f"https://t.me/{username}" if username else None}
    with _state_lock:
        channels = _state.setdefault("channels", [])
        if any(c["id"] == entry["id"] for c in channels):
            send(chat_id, "القناة مضافة بالفعل.")
            return False
        channels.append(entry)
    save_state()
    send(chat_id, f"تمت إضافة قناة الاشتراك الإجباري: {title}", main_keyboard(chat_id, True))
    return True


_seen_updates = []
_seen_lock = threading.Lock()


def _already_handled(update):
    uid = update.get("update_id")
    if uid is None:
        return False
    with _seen_lock:
        if uid in _seen_updates:
            return True
        _seen_updates.append(uid)
        del _seen_updates[:-500]
    return False


def handle_update(update):
    if _already_handled(update):
        log(f"duplicate update {update.get('update_id')} ignored")
        return
    try:
        if "message" in update:
            msg = update["message"]
            chat_id = msg["chat"]["id"]
            user = msg.get("from") or {}
            if user.get("is_bot"):
                return
            note_user(user)
            if is_banned(user):
                send(chat_id, "أنت محظور من استخدام البوت.")
                return
            owner = is_owner(user)
            text = msg.get("text") or ""

            if "voice" in msg or "audio" in msg or "video_note" in msg:
                media = msg.get("voice") or msg.get("audio") or msg.get("video_note")
                if not gate(chat_id, user):
                    return
                react(chat_id, msg.get("message_id"), "\u23f3")
                local = os.path.join(WORK, f"voice-{chat_id}-{int(time.time() * 1000)}.ogg")
                try:
                    if download_file(media["file_id"], local):
                        heard = transcribe(local)
                        if heard:
                            send(chat_id, f"سمعت: {heard[:300]}")
                            handle_text(chat_id, heard, msg.get("message_id"))
                        elif _ASR_ERR.get("daily"):
                            send(chat_id, "وصل البوت إلى حد التفريغ اليومي، مئة رسالة صوتية في اليوم. "
                                          "يعود التفريغ بعد منتصف الليل بتوقيت غرينتش، أي الثانية صباحًا بتوقيتك. "
                                          "ويمكنك الآن إرسال ما تريد كتابةً، وسأقرؤه لك بصوتي كالمعتاد.")
                            if owner:
                                send(chat_id, f"سبب: {_ASR_ERR['msg'][:300]}")
                        else:
                            send(chat_id, "لم أستطع تفريغ الرسالة الصوتية. أرسلها نصًا أو أعد المحاولة.")
                            if owner:
                                send(chat_id, f"سبب: {_ASR_ERR['msg'][:400]}")
                except Exception:  # noqa: BLE001
                    log(traceback.format_exc())
                    send(chat_id, "تعذر التعامل مع الرسالة الصوتية.")
                finally:
                    if os.path.exists(local):
                        os.remove(local)
                return

            if "photo" in msg:
                if not gate(chat_id, user):
                    return
                react(chat_id, msg.get("message_id"), "\u23f3")
                photo = msg["photo"][-1]
                local = os.path.join(WORK, f"img-{chat_id}-{int(time.time() * 1000)}.jpg")
                try:
                    if download_file(photo["file_id"], local):
                        desc, used, verr = describe_image(local)
                        if desc:
                            send(chat_id, desc)
                            set_prefs(chat_id, last_text=desc, resume=0)
                            start_job(chat_id, desc, get_prefs(chat_id)["voice"],
                                      get_prefs(chat_id)["speed"], msg.get("message_id"))
                        else:
                            send(chat_id, "تعذر وصف الصورة الآن.")
                            if owner:
                                send(chat_id, f"سبب: {verr[:400]}")
                except Exception:  # noqa: BLE001
                    log(traceback.format_exc())
                finally:
                    if os.path.exists(local):
                        os.remove(local)
                return

            if text.startswith("/yt") and owner:
                url = text[3:].strip()
                if not url:
                    send(chat_id, "أرسل الرابط بعد الأمر.")
                    return
                send(chat_id, "جارٍ الاختبار…")
                try:
                    proc = subprocess.run(
                        [sys.executable, "-m", "yt_dlp", "--no-warnings", "--simulate",
                         "--print", "%(title)s | %(duration)s", url],
                        capture_output=True, text=True, timeout=120)
                    out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
                    send(chat_id, f"النتيجة ({proc.returncode}): {out[:800]}")
                except Exception as exc:  # noqa: BLE001
                    send(chat_id, f"فشل الاختبار: {exc}")
                return

            if text.startswith("/vtest") and owner:
                url = text[6:].strip()
                if not url:
                    send(chat_id, "أرسل رابط صورة بعد الأمر.")
                    return
                tmp = os.path.join(WORK, f"vt-{int(time.time()*1000)}.jpg")
                try:
                    rr = requests.get(url, timeout=60)
                    open(tmp, "wb").write(rr.content)
                    send(chat_id, f"حجم الصورة: {len(rr.content)} بايت")
                    desc, used, verr = describe_image(tmp)
                    if desc:
                        send(chat_id, f"الموديل: {used}\n{desc[:800]}")
                    else:
                        send(chat_id, f"فشل. آخر خطأ: {verr[:600]}")
                except Exception as exc:  # noqa: BLE001
                    send(chat_id, f"استثناء: {exc}")
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                return
            if text.startswith("/attest") and owner:
                phrase = "هذه رسالة صوتية للاختبار، اسمي ناطق."
                wav = os.path.join(WORK, f"at-{int(time.time()*1000)}.wav")
                ogg = wav[:-4] + ".ogg"
                local = os.path.join(WORK, f"atd-{int(time.time()*1000)}.ogg")
                try:
                    synth(phrase, "hasnaa", "ar", wav, "1")
                    proc = subprocess.run(["ffmpeg", "-y", "-i", wav, "-c:a", "libopus",
                                           "-b:a", "32k", "-ar", "48000", ogg],
                                          capture_output=True, timeout=180)
                    if not os.path.exists(ogg):
                        send(chat_id, f"ffmpeg فشل: {(proc.stderr or b'')[-200:]}")
                        return
                    with open(ogg, "rb") as fh:
                        up = api("sendVoice", files={"voice": ("test.ogg", fh, "audio/ogg")},
                                 chat_id=chat_id, caption="اختبار التفريغ")
                    voice = (up.get("result") or {}).get("voice")
                    if not voice:
                        send(chat_id, f"sendVoice فشل: {str(up)[:300]}")
                        return
                    got = download_file(voice["file_id"], local)
                    size = os.path.getsize(local) if got and os.path.exists(local) else 0
                    send(chat_id, f"تنزيل الرسالة الصوتية: {'نجح' if got else 'فشل'} | {size} بايت")
                    if not got:
                        return
                    heard = transcribe(local)
                    if heard:
                        send(chat_id, f"التفريغ نجح: {heard[:300]}")
                    else:
                        send(chat_id, f"التفريغ فشل: {_ASR_ERR['msg'][:400]}")
                except Exception as exc:  # noqa: BLE001
                    send(chat_id, f"استثناء: {exc}")
                finally:
                    for p in (wav, ogg, local):
                        if os.path.exists(p):
                            os.remove(p)
                return
            if text.startswith("/dtest") and owner:
                url = (text[6:].strip()
                       or "https://raw.githubusercontent.com/ahmedaumran702-ui/srtts-bot/main/test/sample-ar.pdf")
                tmp = os.path.join(WORK, f"dt-{int(time.time()*1000)}.pdf")
                try:
                    rr = requests.get(url, timeout=60)
                    with open(tmp, "wb") as fh:
                        fh.write(rr.content)
                    with open(tmp, "rb") as fh:
                        up = api("sendDocument", files={"document": ("sample-ar.pdf", fh)},
                                 chat_id=chat_id, caption="ملف اختبار")
                    doc = (up.get("result") or {}).get("document")
                    if not doc:
                        send(chat_id, f"sendDocument فشل: {str(up)[:300]}")
                        return
                    send(chat_id, f"الملف: {doc.get('file_name')} | {doc.get('file_size')} بايت")
                    handle_document(chat_id, doc, user)
                except Exception as exc:  # noqa: BLE001
                    send(chat_id, f"استثناء: {exc}")
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                return
            if text.startswith("/ptest") and owner:
                url = text[6:].strip() or "https://picsum.photos/seed/nateq/900/650"
                tmp = os.path.join(WORK, f"ps-{int(time.time()*1000)}.jpg")
                local = os.path.join(WORK, f"img-{int(time.time()*1000)}.jpg")
                try:
                    rr = requests.get(url, timeout=60)
                    with open(tmp, "wb") as fh:
                        fh.write(rr.content)
                    with open(tmp, "rb") as fh:
                        up = api("sendPhoto", files={"photo": fh}, chat_id=chat_id,
                                 caption="صورة اختبار")
                    photos = ((up.get("result") or {}).get("photo") or [])
                    if not photos:
                        send(chat_id, f"sendPhoto فشل: {str(up)[:300]}")
                        return
                    fid = photos[-1]["file_id"]
                    got = download_file(fid, local)
                    size = os.path.getsize(local) if got and os.path.exists(local) else 0
                    send(chat_id, f"تنزيل صورة تليجرام: {'نجح' if got else 'فشل'} | {size} بايت")
                    if not got:
                        return
                    desc, used, verr = describe_image(local)
                    if desc:
                        send(chat_id, f"الموديل: {used}\n{desc[:700]}")
                        set_prefs(chat_id, last_text=desc, resume=0)
                        start_job(chat_id, desc, get_prefs(chat_id)["voice"],
                                  get_prefs(chat_id)["speed"], None)
                    else:
                        send(chat_id, f"فشل الوصف: {verr[:400]}")
                except Exception as exc:  # noqa: BLE001
                    send(chat_id, f"استثناء: {exc}")
                finally:
                    for p in (tmp, local):
                        if os.path.exists(p):
                            os.remove(p)
                return
            if text.startswith("/gmodels") and owner:
                ids = gemini_model_ids()
                cands = gemini_candidates()
                body = (f"موديلات Gemini: {len(ids)}\n" + "\n".join(ids[:60])
                        + "\n\nمرشحة: " + (", ".join(cands) if cands else "لا شيء"))
                send(chat_id, body[:3500])
                return
            if text.startswith("/vmodels") and owner:
                ids = groq_model_ids()
                vis = vision_candidates()
                body = (f"عدد الموديلات: {len(ids)}\n"
                        + "\n".join(ids[:80])
                        + "\n\nمرشحة للصور: " + (", ".join(vis) if vis else "لا شيء"))
                send(chat_id, body[:3500])
                return
            if text.startswith("/id"):
                send(chat_id, f"معرّفك: {user.get('id')}\nاسم المستخدم: @{user.get('username','')}")
                return
            if text.startswith("/ban") or text.startswith("/unban"):
                if not owner:
                    return
                parts = text.split()
                if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
                    send(chat_id, "اكتب المعرّف بعد الأمر.")
                    return
                target = parts[1]
                with _state_lock:
                    banned = _state.setdefault("banned", [])
                    if text.startswith("/ban"):
                        if target not in banned:
                            banned.append(target)
                    elif target in banned:
                        banned.remove(target)
                save_state()
                send(chat_id, "تم.")
                return

            prefs = get_prefs(chat_id)
            pending = prefs.get("pending")
            if pending and owner and text and not text.startswith("/"):
                set_prefs(chat_id, pending=None)
                if pending == "add_channel":
                    add_channel(chat_id, text)
                    return
                if pending == "broadcast":
                    n = broadcast(text)
                    send(chat_id, f"أُرسلت إلى {n} مستخدمًا.", main_keyboard(chat_id, True))
                    return

            if "document" in msg:
                if not gate(chat_id, user):
                    return
                handle_document(chat_id, msg["document"], user)
                return

            reply = msg.get("reply_to_message") or {}
            if reply and text and not text.startswith(("/", "الصوت", "السرعة", "إرسال ملف", "عن البوت", "التواصل مع المطور", "لوحة التحكم", "متابعة", "إيقاف")):
                quoted = (reply.get("text") or reply.get("caption") or "").strip()
                if quoted and not quoted.startswith(("الصوت", "السرعة", "إرسال ملف", "عن البوت", "التواصل مع المطور", "لوحة التحكم", "متابعة", "إيقاف")):
                    text = quoted
                elif reply.get("document"):
                    if gate(chat_id, user):
                        handle_document(chat_id, reply["document"], user)
                    return

            if text.startswith("/start"):
                api("sendMessage", chat_id=chat_id, text="القائمة تحت الأزرار.",
                    reply_markup=json.dumps({"remove_keyboard": True}))
                send(chat_id, WELCOME, main_keyboard(chat_id, owner), markdown=True)
                return
            if text.startswith("/panel"):
                if owner:
                    panel(chat_id)
                return
            if text in ("لوحة التحكم",):
                if owner:
                    panel(chat_id)
                return
            if text in ("المميزات", "/features"):
                send(chat_id, FEATURES, {"inline_keyboard": [back_row()]}, markdown=True)
                return
            if text in ("عن البوت", "/about", "/help"):
                send(chat_id, ABOUT, main_keyboard(chat_id, owner), markdown=True)
                return
            if text in ("التواصل مع المطور", "/dev"):
                send(chat_id, f"*التواصل مع المطور*\n\n{DEV_NAME}\n{DEV_CONTACT}\n\n"
                              "لأي اقتراح أو مشكلة في البوت، تواصل معي على الحساب أعلاه.", markdown=True)
                return
            if text.startswith("الصوت") or text.startswith("/voices"):
                send(chat_id, "اختر الصوت:", voice_keyboard(chat_id))
                return
            if text.startswith("السرعة") or text.startswith("/speed"):
                send(chat_id, "اختر سرعة القراءة:", speed_keyboard(chat_id))
                return
            if text.startswith("إرسال ملف") or text.startswith("/file"):
                send(chat_id, "أرسل الملف نفسه لأقرأه لك: PDF أو docx أو نص.")
                return
            if text.startswith("متابعة") or text in ("/continue", "/resume"):
                resume_job(chat_id)
                return
            if text.startswith("إيقاف") or text == "/stop":
                stop_job(chat_id)
                return
            if text.startswith("/"):
                send(chat_id, WELCOME, main_keyboard(chat_id, owner), markdown=True)
                return
            if text.strip():
                if not gate(chat_id, user):
                    return
                handle_text(chat_id, text, msg.get("message_id"))

        elif "callback_query" in update:
            handle_callback(update["callback_query"])
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())


# ---------------------------------------------------------------- transports

COMMANDS = [
    {"command": "start", "description": "بدء البوت والقائمة"},
    {"command": "voices", "description": "اختيار الصوت"},
    {"command": "speed", "description": "سرعة القراءة"},
    {"command": "file", "description": "إرسال ملف لقراءته"},
    {"command": "resume", "description": "متابعة من حيث توقفت"},
    {"command": "stop", "description": "إيقاف التحويل"},
    {"command": "dev", "description": "التواصل مع المطور"},
    {"command": "about", "description": "عن البوت"},
]


def register_commands():
    api("setMyCommands", commands=json.dumps(COMMANDS, ensure_ascii=False))
    if OWNER_ID:
        api("setMyCommands",
            commands=json.dumps(COMMANDS + [{"command": "panel", "description": "لوحة التحكم"}],
                                ensure_ascii=False),
            scope=json.dumps({"type": "chat", "chat_id": int(OWNER_ID)}))


def run_polling():
    try:
        register_commands()
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
    api("deleteWebhook", drop_pending_updates=False)
    offset = None
    log("polling")
    while True:
        try:
            params = {"timeout": 30, "allowed_updates": json.dumps(["message", "callback_query"])}
            if offset:
                params["offset"] = offset
            data = api("getUpdates", http_timeout=45, **params)
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                threading.Thread(target=handle_update, args=(update,), daemon=True).start()
        except Exception:  # noqa: BLE001
            log(traceback.format_exc())
            time.sleep(2)


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        if not self.path.startswith(f"/hook/{SECRET}"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        self.send_response(200)
        self.end_headers()
        try:
            update = json.loads(body)
        except Exception:  # noqa: BLE001
            return
        threading.Thread(target=handle_update, args=(update,), daemon=True).start()

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok")


def run_webhook():
    try:
        register_commands()
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
    hook = f"{WEBHOOK_URL.rstrip('/')}/hook/{SECRET}"
    log(f"setWebhook {hook}: {api('setWebhook', url=hook, allowed_updates=json.dumps(['message', 'callback_query']))}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Hook).serve_forever()


def main():
    if not TOKEN:
        print("BOT_TOKEN is missing", file=sys.stderr)
        return 2
    if OWNER_ID:
        try:
            api("getChat", chat_id=OWNER_ID)
        except Exception:  # noqa: BLE001
            pass
    load_state()
    if BOT_MODE == "webhook" and WEBHOOK_URL:
        run_webhook()
    else:
        run_polling()
    return 0


if __name__ == "__main__":
    sys.exit(main())
