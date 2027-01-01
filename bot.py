#!/usr/bin/env python3
"""SRTTS Telegram bot - text and documents to voice, four voices.

Runs either as a long-polling worker (BOT_MODE=polling) or behind a webhook
(BOT_MODE=webhook with WEBHOOK_URL and PORT). Uses the ptts CLI for synthesis.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
BASE = os.environ.get("SRTTS_BASE", "/app")
PTTS = os.path.join(BASE, "bin", "ptts")
MODELS = os.path.join(BASE, "models")
WORK = os.environ.get("WORK_DIR", "/tmp/srtts-work")
BOT_MODE = os.environ.get("BOT_MODE", "polling").lower()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
SECRET = os.environ.get("WEBHOOK_SECRET", "srtts").strip() or "srtts"

MAX_CHARS = int(os.environ.get("MAX_CHARS", "6000"))
CHUNK_CHARS = int(os.environ.get("CHUNK_CHARS", "450"))
MAX_PARTS = int(os.environ.get("MAX_PARTS", "12"))

VOICES = {
    "hasnaa": {"label": "حسناء", "voice": "ar/voices/hasnaa3.safetensors", "lang": "ar"},
    "marwan": {"label": "مروان", "voice": "ar/voices/marwan.safetensors", "lang": "ar"},
    "ahmed": {"label": "أحمد", "voice": "ar/voices/ahmed.safetensors", "lang": "ar"},
    "ryan": {"label": "ريان", "voice": "en/voices/ryan.safetensors", "lang": "ar"},
}
SPEEDS = {"0.75": "٠٫٧٥×", "1": "١×", "1.25": "١٫٢٥×", "1.5": "١٫٥×"}

DEFAULT_STATE = {"voice": "hasnaa", "speed": "1", "caption": True}

_state = {}
_state_lock = threading.Lock()
_synth_lock = threading.Lock()

os.makedirs(WORK, exist_ok=True)


def log(msg):
    print(f"[srtts] {msg}", flush=True)


# ---------------------------------------------------------------- state
def get_state(chat_id):
    with _state_lock:
        st = _state.setdefault(chat_id, dict(DEFAULT_STATE))
        return dict(st)


def set_state(chat_id, **kw):
    with _state_lock:
        st = _state.setdefault(chat_id, dict(DEFAULT_STATE))
        st.update(kw)


# ---------------------------------------------------------------- telegram
def api(method, files=None, timeout=60, **params):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    for attempt in range(3):
        try:
            if files:
                r = requests.post(url, data=params, files=files, timeout=timeout)
            else:
                r = requests.post(url, data=params, timeout=timeout)
            data = r.json()
            if not data.get("ok"):
                log(f"{method} failed: {data}")
            return data
        except Exception as exc:  # noqa: BLE001
            log(f"{method} error ({attempt}): {exc}")
            time.sleep(1.5 * (attempt + 1))
    return {"ok": False}


def send(chat_id, text, keyboard=None, markdown=True):
    params = {"chat_id": chat_id, "text": text}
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


def send_voice(chat_id, path, caption=None, duration=None):
    with open(path, "rb") as fh:
        files = {"voice": ("voice.ogg", fh, "audio/ogg")}
        params = {"chat_id": chat_id}
        if caption:
            params["caption"] = caption[:1000]
        if duration:
            params["duration"] = int(duration)
        return api("sendVoice", files=files, timeout=180, **params)


def send_document(chat_id, path, caption=None):
    with open(path, "rb") as fh:
        files = {"document": (os.path.basename(path), fh, "audio/ogg")}
        params = {"chat_id": chat_id}
        if caption:
            params["caption"] = caption[:1000]
        return api("sendDocument", files=files, timeout=180, **params)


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


# ---------------------------------------------------------------- keyboards
def main_keyboard(chat_id):
    st = get_state(chat_id)
    return {
        "keyboard": [
            [{"text": f"🎙️ الصوت: {VOICES[st['voice']]['label']}"}, {"text": f"⚡ السرعة: {SPEEDS[st['speed']]}"}],
            [{"text": "📄 ابعت ملف وأنا أقراه"}, {"text": "ℹ️ عن البوت"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def voice_keyboard(chat_id):
    st = get_state(chat_id)
    rows = []
    for key, v in VOICES.items():
        mark = "✅ " if key == st["voice"] else ""
        rows.append([{"text": f"{mark}{v['label']}", "callback_data": f"v:{key}"}])
    return {"inline_keyboard": rows}


def speed_keyboard(chat_id):
    st = get_state(chat_id)
    row = []
    for key, label in SPEEDS.items():
        mark = "✅ " if key == st["speed"] else ""
        row.append({"text": f"{mark}{label}", "callback_data": f"s:{key}"})
    return {"inline_keyboard": [row]}


# ---------------------------------------------------------------- text work
ARABIC_RE = re.compile(r"[\u0600-\u06FF]")


def is_arabic(text):
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return True
    arabic = len(ARABIC_RE.findall("".join(letters)))
    return arabic / max(1, len(letters)) >= 0.25


def clean_text(text):
    # bidi and formatting controls that Arabic PDFs leave behind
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
    """pdftotext first: it returns Arabic in logical order, pypdf often does not."""
    try:
        out = subprocess.run(
            ["pdftotext", "-enc", "UTF-8", path, "-"],
            capture_output=True,
            timeout=180,
        )
        text = out.stdout.decode("utf-8", "replace")
        if out.returncode == 0 and len(text.strip()) > 20:
            return text
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        log(f"pdftotext failed: {exc}")
    from pypdf import PdfReader

    reader = PdfReader(path)
    parts = []
    for i, page in enumerate(reader.pages, 1):
        try:
            parts.append(page.extract_text() or "")
        except Exception as exc:  # noqa: BLE001
            log(f"pdf page {i}: {exc}")
    return "\n".join(parts)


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
def model_dir(lang):
    return os.path.join(MODELS, lang)


def synth(text, voice_key, lang, out_wav, speed="1"):
    v = VOICES[voice_key]
    model = "en" if lang == "en" else "ar"
    # the English checkpoint only carries the English voice
    if model == "en" and voice_key != "ryan":
        voice_path = VOICES["ryan"]["voice"]
    else:
        voice_path = v["voice"]
    cmd = [
        PTTS,
        text,
        "-m",
        model_dir(model),
        "--weights",
        "model.q4k.gguf",
        "--quant",
        "q4k",
        "--lang",
        model,
        "-v",
        os.path.join(MODELS, voice_path),
        "-o",
        out_wav,
    ]
    with _synth_lock:
        started = time.time()
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            log(proc.stderr[-2000:])
            raise RuntimeError("synthesis failed")
        log(f"synthesised {len(text)} chars in {time.time() - started:.2f}s")
    if speed and speed != "1":
        tmp = out_wav + ".spd.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", out_wav, "-filter:a", f"atempo={speed}", tmp],
            check=True,
        )
        os.replace(tmp, out_wav)
    return out_wav


def to_ogg(wav_path, ogg_path):
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            wav_path,
            "-c:a",
            "libopus",
            "-b:a",
            "32k",
            "-ar",
            "48000",
            "-ac",
            "1",
            ogg_path,
        ],
        check=True,
    )
    return ogg_path


def duration_of(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return float(out.stdout.strip())
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- handlers
WELCOME = (
    "أهلا بيك في *بوت تحويل النص إلى كلام*.\n\n"
    "ابعتلي أي نص وأنا أحوّله لرسالة صوتية، أو ابعتلي ملف وأنا أقرأه لك: "
    "PDF، وورد (docx)، أو ملف نصي.\n\n"
    "الأصوات: حسناء، مروان، أحمد، ريان.\n"
    "تقدر تغيّر الصوت والسرعة من الأزرار تحت."
)

ABOUT = (
    "*بوت تحويل النص إلى كلام*\n\n"
    "• أي نص إلى رسالة صوتية\n"
    "• ملفات PDF ووورد والنصوص\n"
    "• أربعة أصوات عربية، وسرعة قراءة قابلة للتغيير\n\n"
    "النصوص الطويلة بتتقسّم لأجزاء، وكل جزء بيوصلك كرسالة صوتية لوحده."
)


def handle_text(chat_id, text, message_id=None):
    st = get_state(chat_id)
    text = clean_text(text)
    if not text:
        return
    if len(text) > MAX_CHARS:
        send(
            chat_id,
            f"النص طويل شوية ({len(text)} حرف). أقصى حد في المرة الواحدة {MAX_CHARS} حرف. "
            "قسّمه على مرتين، أو ابعته كملف وأنا أقرأه كله.",
            main_keyboard(chat_id),
        )
        return
    chunks = chunk_text(text)[:MAX_PARTS]
    notice = None
    if message_id:
        notice = edit(chat_id, message_id, f"بجهّز الصوت بصوت {VOICES[st['voice']]['label']}…")
    else:
        notice = send(chat_id, f"بجهّز الصوت بصوت {VOICES[st['voice']]['label']}…")
    notice_id = (notice or {}).get("result", {}).get("message_id")
    try:
        for idx, chunk in enumerate(chunks, 1):
            lang = "en" if not is_arabic(chunk) else "ar"
            base = os.path.join(WORK, f"{chat_id}-{int(time.time() * 1000)}-{idx}")
            wav, ogg = base + ".wav", base + ".ogg"
            try:
                synth(chunk, st["voice"], lang, wav, st["speed"])
                to_ogg(wav, ogg)
                caption = None
                if st.get("caption") and len(chunks) > 1:
                    caption = f"الجزء {idx} من {len(chunks)}"
                send_voice(chat_id, ogg, caption=caption, duration=duration_of(ogg))
            finally:
                for p in (wav, ogg):
                    if os.path.exists(p):
                        os.remove(p)
        if notice_id:
            api("deleteMessage", chat_id=chat_id, message_id=notice_id)
    except Exception as exc:  # noqa: BLE001
        log(traceback.format_exc())
        msg = f"حصلت مشكلة وأنا بحوّل النص لصوت: {exc}"
        if notice_id:
            edit(chat_id, notice_id, msg)
        else:
            send(chat_id, msg)


def handle_document(chat_id, doc):
    name = doc.get("file_name") or "file"
    size = doc.get("file_size") or 0
    if size > 20 * 1024 * 1024:
        send(chat_id, "الملف كبير جدا. أقصى حجم 20 ميجا.", main_keyboard(chat_id))
        return
    lower = name.lower()
    if lower.endswith((".doc", ".rtf", ".odt", ".epub")):
        send(
            chat_id,
            "الصيغة دي مش مدعومة مباشرة. حوّل الملف إلى PDF أو docx وابعته تاني.",
            main_keyboard(chat_id),
        )
        return
    notice = send(chat_id, f"بنزّل الملف «{name}» وبقرأه…")
    notice_id = (notice or {}).get("result", {}).get("message_id")
    local = os.path.join(WORK, f"{chat_id}-{int(time.time() * 1000)}-{re.sub(r'[^A-Za-z0-9._-]', '_', name)}")
    try:
        if not download_file(doc["file_id"], local):
            raise RuntimeError("download failed")
        text = extract(local, name)
        if text is None:
            raise RuntimeError("unsupported")
        text = clean_text(text)
        if len(text) < 20:
            if notice_id:
                edit(chat_id, notice_id, "الملف مفيهوش نص أقرأه. لو الملف صور ممسوحة، محتاج نسخة فيها نص.")
            return
        if notice_id:
            api("deleteMessage", chat_id=chat_id, message_id=notice_id)
        handle_text(chat_id, text[:MAX_CHARS * 4])
    except Exception as exc:  # noqa: BLE001
        log(traceback.format_exc())
        msg = "مش قادر أقرأ الملف ده. جرّب PDF أو docx أو ملف نصي."
        if notice_id:
            edit(chat_id, notice_id, msg)
        else:
            send(chat_id, msg)
    finally:
        if os.path.exists(local):
            os.remove(local)


def handle_update(update):
    try:
        if "message" in update:
            msg = update["message"]
            chat_id = msg["chat"]["id"]
            if "document" in msg:
                handle_document(chat_id, msg["document"])
                return
            text = msg.get("text") or ""
            reply = msg.get("reply_to_message") or {}
            if reply and text and not text.startswith(("/", "🎙️", "⚡", "📄", "ℹ️")):
                quoted = (reply.get("text") or reply.get("caption") or "").strip()
                if quoted and not quoted.startswith(("🎙️", "⚡", "📄", "ℹ️")):
                    text = quoted
                elif reply.get("document"):
                    handle_document(chat_id, reply["document"])
                    return
            if text.startswith("/start"):
                send(chat_id, WELCOME, main_keyboard(chat_id))
                return
            if text in ("ℹ️ عن البوت", "/about", "/help"):
                send(chat_id, ABOUT, main_keyboard(chat_id))
                return
            if text.startswith("🎙️"):
                send(chat_id, "اختار الصوت:", {"inline_keyboard": voice_keyboard(chat_id)["inline_keyboard"]})
                return
            if text.startswith("⚡"):
                send(chat_id, "اختار سرعة القراءة:", speed_keyboard(chat_id))
                return
            if text.startswith("📄"):
                send(chat_id, "ابعتلي الملف نفسه وأنا أقرأه لك. PDF، docx، أو نص.")
                return
            if text.startswith("/"):
                send(chat_id, WELCOME, main_keyboard(chat_id))
                return
            if text.strip():
                handle_text(chat_id, text, msg.get("message_id"))
        elif "callback_query" in update:
            cq = update["callback_query"]
            chat_id = cq["message"]["chat"]["id"]
            data = cq.get("data", "")
            api("answerCallbackQuery", callback_query_id=cq["id"])
            if data.startswith("v:"):
                key = data.split(":", 1)[1]
                if key in VOICES:
                    set_state(chat_id, voice=key)
                    send(chat_id, f"الصوت بقى *{VOICES[key]['label']}*.", main_keyboard(chat_id))
            elif data.startswith("s:"):
                key = data.split(":", 1)[1]
                if key in SPEEDS:
                    set_state(chat_id, speed=key)
                    send(chat_id, f"السرعة بقت *{SPEEDS[key]}*.", main_keyboard(chat_id))
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())


# ---------------------------------------------------------------- transports
def run_polling():
    offset = None
    log("polling")
    while True:
        try:
            params = {"timeout": 30}
            if offset:
                params["offset"] = offset
            data = api("getUpdates", timeout=45, **params)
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
    hook = f"{WEBHOOK_URL.rstrip('/')}/hook/{SECRET}"
    res = api("setWebhook", url=hook, allowed_updates=json.dumps(["message", "callback_query"]))
    log(f"setWebhook {hook}: {res}")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Hook)
    log(f"webhook server on {PORT}")
    server.serve_forever()


def main():
    if not TOKEN:
        print("BOT_TOKEN is missing", file=sys.stderr)
        return 2
    if BOT_MODE == "webhook" and WEBHOOK_URL:
        run_webhook()
    else:
        run_polling()
    return 0


if __name__ == "__main__":
    sys.exit(main())
