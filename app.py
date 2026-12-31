import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
import requests
from flask import Flask, jsonify, request, Response, send_from_directory, stream_with_context

# ========== НАСТРОЙКИ ==========
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "9263787328:AAErvw_GelM74-wldznb76XqgJcfTx-DI4A").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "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").strip()

TG_URL = "https://api.telegram.org/bot" + TG_TOKEN
TG_FILE_URL = "https://api.telegram.org/file/bot" + TG_TOKEN
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
IMG_AI_URL = "https://image.pollinations.ai/prompt/"
VIDEO_GATEWAY = "https://sharktide-lightning.hf.space"

RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()
if not WEBAPP_URL and RENDER_URL:
    WEBAPP_URL = RENDER_URL + "/app"

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEBAPP_DIR = os.path.join(APP_DIR, "webapp")

BASE_DIR = os.environ.get("STORAGE_DIR", "/tmp")
os.makedirs(BASE_DIR, exist_ok=True)
STORAGE_FILE = os.path.join(BASE_DIR, "chats_storage.json")

# ========== ДАННЫЕ ==========
OWNER_ID = 0
user_memory = {}
user_state = {}
user_voice = {}
user_detail_mode = {}
user_incognito = {}
user_msg_ids = {}
chat_meta = {}
video_tokens = {}
VIDEO_TOKENS_LOCK = threading.Lock()

MAX_HISTORY = 16
MAX_DOC_CHARS = 6000
MAX_MSG_CHARS = 3500
MAX_TOTAL_CHARS = 11000
MAX_TRACKED_MSGS = 200
STORAGE_LOCK = threading.RLock()

BOT_STATUS = {"last_poll": 0, "last_error": "", "started": time.time()}

VOICE_PROFILES = {
    "ru": {"label": "🇷🇺 Русский диктор", "tl": "ru", "slow": False},
    "en_us": {"label": "🇺🇸 Английский (US)", "tl": "en", "slow": False},
    "en_uk": {"label": "🇬🇧 Британский (UK)", "tl": "en-uk", "slow": False},
    "ja": {"label": "🇯🇵 Японский акцент", "tl": "ja", "slow": False},
    "slow": {"label": "🐢 Медленный (RU)", "tl": "ru", "slow": True},
}

IMAGE_STYLES = {
    "🎨 Без стиля": "",
    "📸 Реализм 8K": ", photorealistic, ultra detailed, 8k resolution, cinematic lighting",
    "🎌 Аниме": ", anime style, studio ghibli, vibrant colors, crisp lineart",
    "🧊 3D Рендер": ", 3d render, unreal engine 5, octane render, isometric",
    "👾 Пиксель-арт": ", pixel art, 16-bit retro game aesthetic, sharp pixels",
    "🌃 Киберпанк": ", cyberpunk neon aesthetic, dark futuristic city, glowing lights"
}

# ========== МОДЕЛИ GROQ ==========
_models_cache = {"ts": 0.0, "text": [], "vision": [], "all": []}

def fetch_groq_models(force=False):
    now = time.time()
    if not force and now - _models_cache["ts"] < 3600 and _models_cache["text"]:
        return _models_cache
    try:
        r = requests.get(GROQ_MODELS_URL, headers={"Authorization": f"Bearer {GROQ_API_KEY}"}, timeout=(5, 15))
        if r.status_code == 200:
            ids = [m.get("id") for m in r.json().get("data", []) if isinstance(m, dict) and m.get("id")]
            vision_kw = ("vision", "scout", "maverick", "vl", "qwen", "llava", "pixtral")
            bad_kw = ("whisper", "tts", "guard", "playai", "embed", "rerank")
            vision = [m for m in ids if any(k in m.lower() for k in vision_kw) and not any(b in m.lower() for b in bad_kw)]
            text = [m for m in ids if not any(k in m.lower() for k in vision_kw) and not any(b in m.lower() for b in bad_kw)]
            pref_text = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3-32b", "llama-3.3-70b-versatile", "llama-3.1-8b-instant"]
            pref_vision = ["meta-llama/llama-4-scout-17b-16e-instruct", "meta-llama/llama-4-maverick-17b-128e-instruct", "qwen/qwen2.5-vl-32b-instruct"]
            ordered_text = [m for m in pref_text if m in text] + [m for m in text if m not in pref_text]
            ordered_vision = [m for m in pref_vision if m in vision] + [m for m in vision if m not in pref_vision]
            _models_cache.update({"ts": now, "all": ids, "text": ordered_text[:5], "vision": ordered_vision[:4]})
            print("[groq] models:", _models_cache["text"][:2], "| vision:", _models_cache["vision"][:2], flush=True)
            return _models_cache
        print(f"[groq] models HTTP {r.status_code}: {r.text[:150]}", flush=True)
    except Exception as e:
        print(f"[groq] models error: {e}", flush=True)
    _models_cache.update({
        "ts": now, "all": [],
        "text": ["openai/gpt-oss-120b", "llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "vision": ["meta-llama/llama-4-scout-17b-16e-instruct", "meta-llama/llama-4-maverick-17b-128e-instruct"]
    })
    return _models_cache

# ========== ХРАНИЛИЩЕ ==========
def make_user_code(chat_id, username):
    h = hashlib.sha256(f"{chat_id}|{username or 'guest'}|tg-bot-secret-v1".encode()).digest()
    b32 = base64.b32encode(h[:5]).decode().replace("=", "")
    return f"TG-{b32[:4]}-{b32[4:8]}"

def get_user_code(chat_id):
    meta = chat_meta.setdefault(chat_id, {})
    if not meta.get("code"):
        meta["code"] = make_user_code(chat_id, meta.get("username"))
    return meta["code"]

def is_owner(chat_id):
    return OWNER_ID == 0 or chat_id == OWNER_ID

def load_storage():
    global user_memory, user_voice, user_detail_mode, user_incognito, chat_meta, OWNER_ID
    if not os.path.exists(STORAGE_FILE):
        return
    try:
        with STORAGE_LOCK:
            with open(STORAGE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            meta_g = data.pop("_meta", {}) if isinstance(data, dict) else {}
            try:
                OWNER_ID = int(meta_g.get("owner_id", 0) or 0)
            except Exception:
                OWNER_ID = 0
            for cid_s, ch in data.items():
                try:
                    cid = int(cid_s)
                except Exception:
                    continue
                if ch.get("history"):
                    user_memory[cid] = ch["history"]
                if ch.get("voice"):
                    user_voice[cid] = ch["voice"]
                if ch.get("detail_mode"):
                    user_detail_mode[cid] = ch["detail_mode"]
                if ch.get("incognito"):
                    user_incognito[cid] = ch["incognito"]
                chat_meta[cid] = {
                    "username": ch.get("username"), "first_name": ch.get("first_name"),
                    "last_seen": ch.get("last_seen"), "count": ch.get("count", 0), "code": ch.get("code"),
                }
        print(f"[storage] loaded {len(chat_meta)} chats, owner={OWNER_ID}", flush=True)
    except Exception as e:
        print(f"[storage load error] {e}", flush=True)

def save_storage():
    with STORAGE_LOCK:
        data = {"_meta": {"owner_id": OWNER_ID}}
        all_cids = set(user_memory) | set(chat_meta) | set(user_voice) | set(user_detail_mode) | set(user_incognito)
        for cid in all_cids:
            meta = chat_meta.get(cid, {})
            data[str(cid)] = {
                "history": user_memory.get(cid, []), "voice": user_voice.get(cid),
                "detail_mode": user_detail_mode.get(cid, False), "incognito": user_incognito.get(cid, False),
                "username": meta.get("username"), "first_name": meta.get("first_name"),
                "last_seen": meta.get("last_seen"), "count": meta.get("count", 0), "code": meta.get("code"),
            }
        try:
            with open(STORAGE_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[storage save error] {e}", flush=True)

def log_message(chat_id, msg, kind):
    fu = msg.get("from", {}) or {}
    username = fu.get("username")
    fname = fu.get("first_name", "?")
    label = f"@{username}" if username else str(fname)
    if kind == "text":
        c = "[ТЕКСТ] " + (msg.get("text") or "")
    elif kind == "photo":
        c = "[ФОТО] " + (msg.get("caption") or "")
    elif kind == "document":
        c = f"[ФАЙЛ {msg.get('document', {}).get('file_name', '?')}] " + (msg.get("caption") or "")
    elif kind == "voice":
        c = "[ГОЛОСОВОЕ]"
    else:
        c = f"[{kind}]"
    c = c.replace("\n", " ")[:300]
    tag = " [OWNER]" if chat_id == OWNER_ID else ""
    print(f"[{time.strftime('%H:%M:%S')}] CHAT {chat_id}{tag} | {label} | {c}", flush=True)

def update_chat_meta(chat_id, msg, incognito):
    if incognito:
        return
    fu = msg.get("from", {}) or {}
    meta = chat_meta.setdefault(chat_id, {})
    meta["username"] = fu.get("username")
    meta["first_name"] = fu.get("first_name", "?")
    meta["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
    meta["count"] = meta.get("count", 0) + 1
    if not meta.get("code"):
        meta["code"] = make_user_code(chat_id, meta.get("username"))

# ========== КЛАВИАТУРЫ ==========
def get_main_keyboard(chat_id):
    inc = "🕶 Инкогнито: ВКЛ" if user_incognito.get(chat_id, False) else "🕶 Инкогнито: ВЫКЛ"
    kb = [
        [{"text": "🧹 Очистить память"}, {"text": "🗑 Удалить всё"}],
        [{"text": inc}, {"text": "🎨 Нарисовать картинку"}],
        [{"text": "🎬 Создать видео"}, {"text": "🔊 Озвучить текст"}],
        [{"text": "🎙 Выбор голоса"}, {"text": "📏 Режим ответа"}],
        [{"text": "📁 Создать файл"}, {"text": "🏷 Теги <>"}],
        [{"text": "💾 Сохранить чат"}, {"text": "🆔 Мой код"}],
        [{"text": "🌐 Приложение"}, {"text": "ℹ️ Помощь и команды"}]
    ]
    if is_owner(chat_id):
        kb.insert(5, [{"text": "📋 Список чатов"}, {"text": "📤 Сохранить все чаты"}])
    return {"keyboard": kb, "resize_keyboard": True}

# ========== TELEGRAM API ==========
def tg_post(method, payload, timeout=(5, 15), files=None):
    try:
        if files:
            return requests.post(f"{TG_URL}/{method}", data=payload, files=files, timeout=timeout).json()
        return requests.post(f"{TG_URL}/{method}", json=payload, timeout=timeout).json()
    except Exception as e:
        print(f"[tg_post {method} error] {e}", flush=True)
        return {"ok": False, "error": str(e)}

def track_message(chat_id, message_id):
    if not message_id:
        return
    lst = user_msg_ids.setdefault(chat_id, [])
    lst.append(message_id)
    if len(lst) > MAX_TRACKED_MSGS:
        del lst[:-MAX_TRACKED_MSGS]

def send_msg(chat_id, text, parse_mode=None, reply_markup=None):
    if not text or not text.strip():
        return
    payload = {"chat_id": chat_id, "text": text[:4096]}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = tg_post("sendMessage", payload)
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))
    elif parse_mode:
        clean = re.sub(r"<[^>]+>", "", text)
        fb = {"chat_id": chat_id, "text": clean[:4096]}
        if reply_markup:
            fb["reply_markup"] = reply_markup
        res2 = tg_post("sendMessage", fb)
        if res2.get("ok"):
            track_message(chat_id, res2.get("result", {}).get("message_id"))

def download_tg_file(file_id):
    info = requests.get(f"{TG_URL}/getFile", params={"file_id": file_id}, timeout=(5, 15)).json()
    fp = info["result"]["file_path"]
    return requests.get(f"{TG_FILE_URL}/{fp}", timeout=(5, 30)).content

def delete_all_messages(chat_id):
    ids = user_msg_ids.pop(chat_id, [])
    for mid in ids:
        tg_post("deleteMessage", {"chat_id": chat_id, "message_id": mid}, timeout=(3, 8))

# ========== УТИЛИТЫ ==========
def has_cyrillic(s):
    return bool(re.search(r"[а-яА-ЯёЁ]", s or ""))

def is_ai_error(s):
    if not s:
        return True
    return s.strip()[:80].startswith(("Ошибка", "⚠️", "[STT"))

def parse_tags(text):
    flags = {"voice": False, "video": False, "mode": None, "file": None}
    clean = text or ""
    if "<voice>" in clean:
        flags["voice"] = True
        clean = clean.replace("<voice>", "")
    if "<video>" in clean:
        flags["video"] = True
        clean = clean.replace("<video>", "")
    if "<k>" in clean:
        flags["mode"] = False
        clean = clean.replace("<k>", "")
    elif "<n>" in clean:
        flags["mode"] = True
        clean = clean.replace("<n>", "")
    m = re.search(r"<file\s+form=([a-zA-Z0-9]+)>", clean)
    if m:
        flags["file"] = m.group(1).lower()
        clean = re.sub(r"<file\s+form=[a-zA-Z0-9]+>", "", clean)
    return clean.strip(), flags

def compact_content(content, max_chars=MAX_MSG_CHARS):
    if isinstance(content, list):
        out = []
        for item in content:
            if item.get("type") == "text":
                t = item.get("text", "")
                if len(t) > max_chars:
                    t = t[:max_chars // 2] + "\n...[обрезано]...\n" + t[-max_chars // 2:]
                out.append({"type": "text", "text": t})
            else:
                out.append(item)
        return out
    s = str(content)
    if len(s) > max_chars:
        return s[:max_chars // 2] + "\n...[обрезано]...\n" + s[-max_chars // 2:]
    return s

def build_compact_history(chat_id):
    history = user_memory.get(chat_id, [])[-MAX_HISTORY:]
    compacted, total = [], 0
    for m in reversed(history):
        c = compact_content(m["content"])
        clen = len(str(c))
        if total + clen > MAX_TOTAL_CHARS and compacted:
            break
        compacted.append({"role": m["role"], "content": c})
        total += clen
    compacted.reverse()
    return compacted

def get_system_prompt(chat_id, mode_override=None, user_prompt=""):
    is_detailed = mode_override if mode_override is not None else user_detail_mode.get(chat_id, False)
    length_rule = (
        "Давай максимально подробные, глубокие и развёрнутые ответы с примерами и объяснениями. "
        if is_detailed else
        "Обычный текст держи кратким (1-3 предложения). "
    )
    lang_rule = (
        "КРИТИЧЕСКОЕ ПРАВИЛО ЯЗЫКА: пользователь пишет на русском. Отвечай ТОЛЬКО на русском языке. "
        "Запрещено смешивать языки. Английские слова допустимы только внутри кода/технологий. "
        if has_cyrillic(user_prompt) else
        "Отвечай строго на языке последнего сообщения пользователя, не смешивай языки. "
    )
    video_rule = (
        "Если пользователь спрашивает про генерацию видео или просит сделать видео — обязательно предупреди, "
        "что генерация видео может занять несколько минут (обычно 1–3 минуты), и для этого нужно добавить тег <video>. "
    )
    return (
        "Ты — Syntix, хамелеон в общении и крутой программист. " + lang_rule +
        "Копируй тон и сленг собеседника, но без смены языка. " + length_rule + video_rule +
        "Если просят написать код, обязательно оформляй его в блок тройных кавычек ```язык ... ```."
    )

# ========== GROQ AI ==========
def ask_ai(chat_id, prompt, image_b64=None, mode_override=None):
    incognito = user_incognito.get(chat_id, False)
    if image_b64:
        user_content = [
            {"type": "text", "text": prompt or "Что на картинке?"},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}}
        ]
    else:
        user_content = prompt
    if incognito:
        history_msgs = [{"role": "user", "content": user_content}]
    else:
        if chat_id not in user_memory:
            user_memory[chat_id] = []
        user_memory[chat_id].append({"role": "user", "content": user_content})
        user_memory[chat_id] = user_memory[chat_id][-MAX_HISTORY:]
        history_msgs = build_compact_history(chat_id)
    messages = [{"role": "system", "content": get_system_prompt(chat_id, mode_override, prompt)}] + history_msgs
    info = fetch_groq_models()
    models = list(info["vision"] if image_b64 else info["text"])
    if not models:
        models = ["openai/gpt-oss-120b", "llama-3.3-70b-versatile"] if not image_b64 else ["meta-llama/llama-4-scout-17b-16e-instruct"]
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    last_err = ""
    for model in models[:2]:
        payload = {"model": model, "messages": messages, "temperature": 0.7, "max_tokens": 2048}
        try:
            resp = requests.post(GROQ_URL, json=payload, headers=headers, timeout=(5, 25))
            if resp.status_code == 200:
                answer = resp.json()["choices"][0]["message"]["content"]
                if answer and answer.strip():
                    if not incognito:
                        user_memory[chat_id].append({"role": "assistant", "content": answer.strip()})
                    return answer.strip()
            elif resp.status_code == 429:
                return "⚠️ Лимит Groq API (429). Подожди минуту или проверь дневной лимит ключа."
            elif resp.status_code in (401, 403):
                return f"⚠️ Ошибка ключа Groq ({resp.status_code}). Проверь GROQ_API_KEY."
            else:
                last_err = f"Ошибка Groq ({resp.status_code}): {resp.text[:180]}"
        except requests.exceptions.Timeout:
            last_err = f"⚠️ Таймаут Groq ({model}) — ИИ не ответил вовремя."
        except Exception as e:
            last_err = f"Ошибка сети Groq: {e}"
    return last_err or "⚠️ Groq не ответил."

# ========== ГЕНЕРАЦИЯ КОНТЕНТА ==========
def generate_image_bytes(prompt, style_suffix=""):
    encoded = urllib.parse.quote(prompt + style_suffix)
    url = f"{IMG_AI_URL}{encoded}?width=1024&height=1024&seed={int(time.time())}&model=flux&nologo=true"
    try:
        r = requests.get(url, timeout=(5, 45))
        ct = (r.headers.get("Content-Type") or "").lower()
        if r.status_code == 200 and "image" in ct:
            return r.content, None
        return None, f"HTTP {r.status_code}"
    except Exception as e:
        return None, str(e)

def generate_voice_bytes(chat_id, text):
    try:
        clean = re.sub(r"```[\s\S]*?```", " код в сообщении ", text)
        clean = re.sub(r"[*`#_]", "", clean).strip() or "Готово!"
        profile = VOICE_PROFILES.get(user_voice.get(chat_id, "ru"), VOICE_PROFILES["ru"])
        tl = profile["tl"]
        if user_voice.get(chat_id, "ru") == "ru" and not has_cyrillic(clean):
            tl = "en"
        words = clean.split()
        chunks, cur = [], ""
        for w in words:
            if len(cur) + len(w) + 1 <= 180:
                cur = f"{cur} {w}".strip()
            else:
                if cur:
                    chunks.append(cur)
                cur = w
        if cur:
            chunks.append(cur)
        audio = bytearray()
        for ch in chunks[:10]:
            r = requests.get("https://translate.google.com/translate_tts",
                             params={"ie": "UTF-8", "q": ch, "tl": tl, "client": "tw-ob",
                                     "ttsspeed": "0.24" if profile["slow"] else "1"},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=(5, 15))
            if r.status_code == 200:
                audio.extend(r.content)
        return bytes(audio) if audio else None
    except Exception:
        return None

def generate_video_url(prompt):
    payload = {"model": "wan-fast", "prompt": prompt, "duration": 4, "aspect_ratio": "16:9"}
    try:
        resp = requests.post(f"{VIDEO_GATEWAY}/gen/videos/generations", json=payload, timeout=(10, 300))
        if resp.status_code not in (200, 201, 202):
            return None, f"HTTP {resp.status_code}"
        data = resp.json()
        url = data.get("url") or data.get("video_url") or (data.get("data") or {}).get("url")
        if not url and data.get("id"):
            url = f"{VIDEO_GATEWAY}/gen/videos/{data['id']}/content"
        if not url:
            return None, "no url"
        return url, None
    except Exception as e:
        return None, str(e)

# ========== ОТПРАВКА В TELEGRAM ==========
def send_as_file(chat_id, content, ext):
    if is_ai_error(content):
        send_msg(chat_id, content, reply_markup=get_main_keyboard(chat_id))
        return
    tg_post("sendChatAction", {"chat_id": chat_id, "action": "upload_document"}, timeout=(3, 8))
    ext = ext.lower().lstrip(".")
    if ext not in {"txt", "md", "log", "csv"}:
        blocks = re.findall(r"```(?:[a-zA-Z0-9_+-]*)\n([\s\S]*?)```", content)
        if blocks:
            content = "\n\n".join(blocks)
    file_obj = io.BytesIO(content.encode("utf-8"))
    file_obj.name = f"result_{int(time.time())}.{ext}"
    res = tg_post("sendDocument", {"chat_id": chat_id, "caption": f"📎 Готово! Файл .{ext}"},
                  files={"document": (file_obj.name, file_obj)}, timeout=(5, 30))
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))

def _history_to_text(history):
    lines = []
    for i, m in enumerate(history, 1):
        role = "👤 ПОЛЬЗОВАТЕЛЬ" if m["role"] == "user" else "🤖 ИИ"
        content = m["content"]
        if isinstance(content, list):
            parts = []
            for item in content:
                if item.get("type") == "text":
                    parts.append(item.get("text", ""))
                elif item.get("type") == "image_url":
                    parts.append("[ИЗОБРАЖЕНИЕ]")
            content = " ".join(parts)
        lines.append(f"--- [{i}] {role} ---\n{content}\n")
    return "\n".join(lines)

def content_to_text(c):
    if isinstance(c, list):
        parts = []
        for item in c:
            if item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif item.get("type") == "image_url":
                parts.append("[ИЗОБРАЖЕНИЕ]")
        return " ".join(parts)
    return str(c)

def export_history(chat_id):
    history = user_memory.get(chat_id, [])
    if not history:
        send_msg(chat_id, "📜 История пуста.", reply_markup=get_main_keyboard(chat_id))
        return
    code = get_user_code(chat_id)
    meta = chat_meta.get(chat_id, {})
    header = (
        f"=== ИСТОРИЯ ЧАТА SYNTIX ===\nДата: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"Chat ID: {chat_id}\nКод: {code}\n"
        f"Юзер: @{meta.get('username') or '-'} / {meta.get('first_name') or '-'}\n"
        f"Сообщений: {len(history)}\n{'=' * 40}\n\n"
    )
    file_obj = io.BytesIO((header + _history_to_text(history)).encode("utf-8"))
    file_obj.name = f"chat_{code}_{int(time.time())}.txt"
    tg_post("sendChatAction", {"chat_id": chat_id, "action": "upload_document"}, timeout=(3, 8))
    note = " (инкогнито ВКЛ)" if user_incognito.get(chat_id, False) else ""
    res = tg_post("sendDocument",
                  {"chat_id": chat_id, "caption": f"📜 Чат {code} ({len(history)} сообщений){note}\n💾 Тапни файл → «Сохранить в Файлы»."},
                  files={"document": (file_obj.name, file_obj)}, timeout=(5, 30))
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))

def list_chats(chat_id):
    if not chat_meta:
        send_msg(chat_id, "📋 Чатов пока нет.", reply_markup=get_main_keyboard(chat_id))
        return
    lines = ["📋 Все чаты:\n"]
    items = sorted(chat_meta.items(), key=lambda x: x[1].get("last_seen") or "", reverse=True)
    for cid, meta in items:
        code = meta.get("code") or get_user_code(cid)
        uname = f"@{meta['username']}" if meta.get("username") else (meta.get("first_name") or "?")
        mark = " 👑" if cid == OWNER_ID else ""
        lines.append(f"• {code} — {uname}{mark} — id {cid} — сообщений: {meta.get('count', 0)} — {meta.get('last_seen') or '?'}")
    lines.append(f"\nВсего: {len(chat_meta)}")
    send_msg(chat_id, "\n".join(lines), reply_markup=get_main_keyboard(chat_id))

def export_all_chats(chat_id):
    if not chat_meta:
        send_msg(chat_id, "📤 Нечего сохранять.", reply_markup=get_main_keyboard(chat_id))
        return
    lines = [f"=== ЭКСПОРТ ВСЕХ ЧАТОВ SYNTIX ===\nДата: {time.strftime('%Y-%m-%d %H:%M:%S')}\nВсего: {len(chat_meta)}\n"]
    for cid, meta in chat_meta.items():
        code = meta.get("code") or get_user_code(cid)
        lines.append(f"### ЧАТ {code} | id {cid} | @{meta.get('username') or '-'} | сообщений: {meta.get('count', 0)}")
        lines.append(_history_to_text(user_memory.get(cid, [])) or "  (пусто)")
        lines.append("-" * 40 + "\n")
    file_obj = io.BytesIO("\n".join(lines).encode("utf-8"))
    file_obj.name = f"all_chats_{int(time.time())}.txt"
    res = tg_post("sendDocument", {"chat_id": chat_id, "caption": f"📤 Все чаты ({len(chat_meta)})"},
                  files={"document": (file_obj.name, file_obj)}, timeout=(5, 30))
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))

def send_voice(chat_id, text):
    if is_ai_error(text):
        return
    tg_post("sendChatAction", {"chat_id": chat_id, "action": "record_voice"}, timeout=(3, 8))
    audio = generate_voice_bytes(chat_id, text)
    if audio:
        res = tg_post("sendVoice", {"chat_id": chat_id},
                      files={"voice": ("voice.mp3", audio)}, timeout=(5, 30))
        if res.get("ok"):
            track_message(chat_id, res.get("result", {}).get("message_id"))
    else:
        send_msg(chat_id, "Не удалось озвучить.", reply_markup=get_main_keyboard(chat_id))

def split_text(text, limit=4000):
    chunks = []
    while len(text) > limit:
        i = text.rfind("\n", 0, limit)
        if i == -1:
            i = limit
        chunks.append(text[:i])
        text = text[i:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks

def md_to_html(text):
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"\[([^\]]+)\]\((https?://[^\)]+)\)", r'<a href="\2">\1</a>', text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)
    return text

def send_smart_reply(chat_id, full_text):
    if is_ai_error(full_text):
        send_msg(chat_id, full_text, reply_markup=get_main_keyboard(chat_id))
        return
    parts = re.split(r"(```[\s\S]*?```)", full_text)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if part.startswith("```") and part.endswith("```"):
            lines = part.split("\n")
            lang = lines[0][3:].strip()
            code = "\n".join(lines[1:-1]) if len(lines) > 2 else part[3:-3]
            for c in split_text(code, limit=3950):
                send_msg(chat_id, f"```{lang}\n{c}\n```", parse_mode="Markdown")
        else:
            for chunk in split_text(md_to_html(part), limit=3500):
                send_msg(chat_id, chunk, parse_mode="HTML")

def send_image(chat_id, prompt, style_suffix=""):
    tg_post("sendChatAction", {"chat_id": chat_id, "action": "upload_photo"}, timeout=(3, 8))
    img, err = generate_image_bytes(prompt, style_suffix)
    if err or not img:
        send_msg(chat_id, f"Ошибка генерации ({err})", reply_markup=get_main_keyboard(chat_id))
        return
    res = tg_post("sendPhoto",
                  {"chat_id": chat_id, "caption": f"🎨 {prompt}",
                   "reply_markup": json.dumps(get_main_keyboard(chat_id), ensure_ascii=False)},
                  files={"photo": ("image.jpg", img)}, timeout=(5, 30))
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))

def send_video(chat_id, prompt):
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        send_msg(chat_id, "🎬 Напиши, какое видео сгенерировать (промпт).", reply_markup=get_main_keyboard(chat_id))
        return
    send_msg(
        chat_id,
        f"🎬 Запускаю генерацию видео:\n«{clean_prompt}»\n\n"
        "⏳ Внимание: генерация видео может занять несколько минут (обычно 1–3 минуты). "
        "Пожалуйста, подожди — как только ролик будет готов, я сразу пришлю его в этот чат!",
        reply_markup=get_main_keyboard(chat_id)
    )
    tg_post("sendChatAction", {"chat_id": chat_id, "action": "upload_video"}, timeout=(3, 8))
    url, err = generate_video_url(clean_prompt)
    if err or not url:
        send_msg(chat_id, f"⚠️ Не удалось сгенерировать видео ({err}). Попробуй позже.", reply_markup=get_main_keyboard(chat_id))
        return
    try:
        vr = requests.get(url, timeout=(10, 300))
        if vr.status_code != 200 or len(vr.content) < 2000:
            send_msg(chat_id, "⚠️ Видео не скачалось (пустой ответ). Попробуй ещё раз.", reply_markup=get_main_keyboard(chat_id))
            return
        video_bytes = vr.content
    except requests.exceptions.Timeout:
        send_msg(chat_id, "⚠️ Таймаут: генерация видео заняла слишком много времени. Попробуй позже.", reply_markup=get_main_keyboard(chat_id))
        return
    except Exception as e:
        send_msg(chat_id, f"⚠️ Ошибка генерации видео: {e}", reply_markup=get_main_keyboard(chat_id))
        return
    res = tg_post("sendVideo", {"chat_id": chat_id, "caption": f"🎬 Видео готово!\nПромпт: {clean_prompt}"},
                  files={"video": ("video.mp4", video_bytes)}, timeout=(10, 90))
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))
        return
    res2 = tg_post("sendDocument", {"chat_id": chat_id, "caption": f"🎬 Видео готово (файлом)!\nПромпт: {clean_prompt}"},
                   files={"document": ("video.mp4", video_bytes)}, timeout=(10, 90))
    if res2.get("ok"):
        track_message(chat_id, res2.get("result", {}).get("message_id"))
    else:
        send_msg(chat_id, "⚠️ Видео сгенерировано, но не удалось отправить в Telegram.", reply_markup=get_main_keyboard(chat_id))

# ========== ТЕКСТЫ ==========
TAGS_TEXT = (
    "🏷 **Теги Syntix:**\n\n"
    "`<voice>` — озвучить ответ\n"
    "`<k>` — кратко\n"
    "`<n>` — подробно\n"
    "`<file form=py>` — создать файл (`py`, `js`, `html`, `txt`, `md`, `json`...)\n"
    "`<video>` — сгенерировать видео по запросу\n\n"
    "**Примеры:**\n"
    "• `Напиши сортировку <file form=py> <k>`\n"
    "• `Кот танцует на столе <video>`\n\n"
    "⚠️ Генерация видео может занять несколько минут (обычно 1–3 минуты)."
)

HELP_TEXT = (
    "🚀 **Syntix:**\n\n"
    "• Текст и фото → Groq AI\n"
    "• `<voice>`, `<k>`, `<n>`, `<file form=py>`\n"
    "• `<video>` или `/video промпт` — генерация видео\n"
    "  ⏳ Генерация видео может занять несколько минут (обычно 1–3 мин)\n"
    "• 💾 Сохранить чат, 🆔 Мой код, 🕶 Инкогнито\n"
    "• 🌐 Приложение — открыть веб-интерфейс внутри Telegram\n"
    "• `/status` — проверить состояние бота"
)

# ========== ОБРАБОТКА СООБЩЕНИЙ БОТА ==========
def handle_message(msg):
    chat_id = msg["chat"]["id"]
    track_message(chat_id, msg.get("message_id"))
    if "photo" in msg:
        kind = "photo"
    elif "document" in msg:
        kind = "document"
    elif "voice" in msg or "audio" in msg:
        kind = "voice"
    elif "text" in msg:
        kind = "text"
    else:
        kind = "other"
    log_message(chat_id, msg, kind)
    update_chat_meta(chat_id, msg, user_incognito.get(chat_id, False))
    try:
        if "photo" in msg:
            tg_post("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=(3, 8))
            img_b64 = base64.b64encode(download_tg_file(msg["photo"][-1]["file_id"])).decode()
            caption = msg.get("caption", "Опиши, что на фото.")
            send_smart_reply(chat_id, ask_ai(chat_id, caption, image_b64=img_b64))
            return
        if "document" in msg:
            tg_post("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=(3, 8))
            doc = msg["document"]
            fname = doc.get("file_name", "file.txt")
            raw = download_tg_file(doc["file_id"]).decode("utf-8", errors="replace")
            content = raw[:MAX_DOC_CHARS] + ("\n...[обрезано]..." if len(raw) > MAX_DOC_CHARS else "")
            caption = msg.get("caption", "Проанализируй файл.")
            prompt = f"Файл `{fname}`.\nЗадача: {caption}\n\n```\n{content}\n```"
            send_smart_reply(chat_id, ask_ai(chat_id, prompt))
            return
        if "voice" in msg or "audio" in msg:
            send_msg(chat_id, "❌ Голосовые пока отключены.", reply_markup=get_main_keyboard(chat_id))
            return
        if "text" not in msg:
            return
        text = msg["text"]

        if text == "/start":
            user_state.pop(chat_id, None)
            became_owner = False
            if OWNER_ID == 0:
                OWNER_ID = chat_id
                became_owner = True
            code = get_user_code(chat_id)
            extra = f"\n\n👑 Ты владелец Syntix (id {chat_id})." if became_owner else ""
            send_msg(chat_id,
                     f"Йоу! Я Syntix. Твой код: `{code}`{extra}\n"
                     "Теги: `<voice>` `<k>` `<n>` `<file form=py>` `<video>`.\n"
                     "🎬 Видео можно сделать кнопкой или тегом `<video>` (займёт несколько минут).\n"
                     "🌐 Открой приложение кнопкой в меню или ниже.",
                     parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
            if WEBAPP_URL:
                inline = {"inline_keyboard": [[{"text": "🌐 Открыть приложение Syntix", "web_app": {"url": WEBAPP_URL}}]]}
                send_msg(chat_id, "Веб-приложение:", reply_markup=inline)
        elif text in ("/help", "ℹ️ Помощь и команды"):
            send_msg(chat_id, HELP_TEXT, parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
        elif text == "/status":
            send_msg(chat_id,
                     f"✅ Бот жив\nПоследний poll: {time.time() - BOT_STATUS['last_poll']:.1f} сек назад\n"
                     f"Ошибка: {BOT_STATUS['last_error'] or 'нет'}\nМодели: {fetch_groq_models().get('text')[:2]}",
                     reply_markup=get_main_keyboard(chat_id))
        elif text in ("/tags", "🏷 Теги <>"):
            send_msg(chat_id, TAGS_TEXT, parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
        elif text in ("/mycode", "🆔 Мой код"):
            send_msg(chat_id, f"🆔 Твой код: `{get_user_code(chat_id)}`", parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
        elif text in ("/savechat", "💾 Сохранить чат"):
            export_history(chat_id)
        elif text in ("/chats", "📋 Список чатов"):
            if is_owner(chat_id):
                list_chats(chat_id)
            else:
                send_msg(chat_id, "⛔ Только для владельца.", reply_markup=get_main_keyboard(chat_id))
        elif text in ("/saveall", "📤 Сохранить все чаты"):
            if is_owner(chat_id):
                export_all_chats(chat_id)
            else:
                send_msg(chat_id, "⛔ Только для владельца.", reply_markup=get_main_keyboard(chat_id))
        elif text.startswith("🕶 Инкогнито") or text == "/incognito":
            user_incognito[chat_id] = not user_incognito.get(chat_id, False)
            state = "ВКЛЮЧЁН" if user_incognito[chat_id] else "ВЫКЛЮЧЕН"
            send_msg(chat_id, f"🕶 Инкогнито {state}.", reply_markup=get_main_keyboard(chat_id))
        elif text in ("/deleteall", "/delete_all", "🗑 Удалить всё"):
            user_state[chat_id] = "wait_delete_confirm"
            kb = {"keyboard": [[{"text": "✅ Да, удалить всё"}, {"text": "❌ Отмена"}]],
                  "resize_keyboard": True, "one_time_keyboard": True}
            send_msg(chat_id, "⚠️ Удалить всю историю и настройки этого чата?", reply_markup=kb)
        elif text in ("/clear", "🧹 Очистить память"):
            user_memory[chat_id] = []
            send_msg(chat_id, "Память очищена.", reply_markup=get_main_keyboard(chat_id))
        elif text in ("/mode", "📏 Режим ответа"):
            user_detail_mode[chat_id] = not user_detail_mode.get(chat_id, False)
            name = "📖 Подробный" if user_detail_mode[chat_id] else "⚡ Краткий"
            send_msg(chat_id, f"Режим: **{name}**", parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
        elif text in ("/setvoice", "🎙 Выбор голоса"):
            user_state[chat_id] = "wait_voice_choice"
            kb = {"keyboard": [
                [{"text": "🇷🇺 Русский диктор"}, {"text": "🐢 Медленный (RU)"}],
                [{"text": "🇺🇸 Английский (US)"}, {"text": "🇬🇧 Британский (UK)"}],
                [{"text": "🇯🇵 Японский акцент"}, {"text": "🔙 Назад в меню"}]
            ], "resize_keyboard": True}
            send_msg(chat_id, "Выбери голос:", reply_markup=kb)
        elif text in ("/img", "🎨 Нарисовать картинку"):
            user_state[chat_id] = "wait_image_prompt"
            send_msg(chat_id, "🎨 Напиши промпт для картинки:", reply_markup=get_main_keyboard(chat_id))
        elif text in ("/video", "🎬 Создать видео"):
            user_state[chat_id] = "wait_video_prompt"
            send_msg(chat_id,
                     "🎬 Напиши промпт для видео (например: «кот в космосе, неон, кино»).\n"
                     "⏳ Учти: генерация видео может занять несколько минут (обычно 1–3 мин).",
                     reply_markup=get_main_keyboard(chat_id))
        elif text == "🔊 Озвучить текст":
            user_state[chat_id] = "wait_voice_text"
            send_msg(chat_id, "🔊 Пришли текст:", reply_markup=get_main_keyboard(chat_id))
        elif text == "📁 Создать файл":
            user_state[chat_id] = "wait_file_format"
            kb = {"keyboard": [[{"text": "py"}, {"text": "js"}], [{"text": "html"}, {"text": "txt"}], [{"text": "🔙 Назад в меню"}]],
                  "resize_keyboard": True}
            send_msg(chat_id, "📁 Формат файла:", reply_markup=kb)
        elif text == "🌐 Приложение":
            if WEBAPP_URL:
                inline = {"inline_keyboard": [[{"text": "🌐 Открыть приложение Syntix", "web_app": {"url": WEBAPP_URL}}]]}
                send_msg(chat_id, "Нажми кнопку ниже:", reply_markup=inline)
            else:
                send_msg(chat_id, "⚠️ Веб-приложение не настроено (нет WEBAPP_URL / RENDER_EXTERNAL_URL).", reply_markup=get_main_keyboard(chat_id))
        elif text.startswith("/img "):
            send_image(chat_id, text[5:].strip())
        elif text.startswith("/voice "):
            send_voice(chat_id, text[7:].strip())
        elif text.startswith("/video "):
            send_video(chat_id, text[7:].strip())
        elif user_state.get(chat_id) == "wait_delete_confirm":
            if text == "✅ Да, удалить всё":
                delete_all_messages(chat_id)
                for d in (user_memory, user_voice, user_detail_mode, user_incognito, chat_meta):
                    d.pop(chat_id, None)
                user_state.pop(chat_id, None)
                send_msg(chat_id, "🗑 Удалено.", reply_markup=get_main_keyboard(chat_id))
            else:
                user_state.pop(chat_id, None)
                send_msg(chat_id, "Отмена.", reply_markup=get_main_keyboard(chat_id))
        elif user_state.get(chat_id) == "wait_voice_choice":
            user_state.pop(chat_id, None)
            key = next((k for k, v in VOICE_PROFILES.items() if v["label"] == text), None)
            if key:
                user_voice[chat_id] = key
                send_msg(chat_id, f"Голос: **{text}**", parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
            else:
                send_msg(chat_id, "Ок.", reply_markup=get_main_keyboard(chat_id))
        elif user_state.get(chat_id) == "wait_image_prompt":
            user_state[chat_id] = "wait_image_style"
            user_state[f"{chat_id}_prompt"] = text
            kb = {"keyboard": [[{"text": s}] for s in IMAGE_STYLES] + [[{"text": "🔙 Назад в меню"}]],
                  "resize_keyboard": True}
            send_msg(chat_id, "Выбери стиль:", reply_markup=kb)
        elif user_state.get(chat_id) == "wait_image_style":
            prompt = user_state.pop(f"{chat_id}_prompt", "")
            user_state.pop(chat_id, None)
            if text in IMAGE_STYLES:
                send_image(chat_id, prompt, IMAGE_STYLES[text])
            else:
                send_msg(chat_id, "Отмена.", reply_markup=get_main_keyboard(chat_id))
        elif user_state.get(chat_id) == "wait_video_prompt":
            user_state.pop(chat_id, None)
            send_video(chat_id, text)
        elif user_state.get(chat_id) == "wait_voice_text":
            user_state.pop(chat_id, None)
            send_voice(chat_id, text)
        elif user_state.get(chat_id) == "wait_file_format":
            if text == "🔙 Назад в меню":
                user_state.pop(chat_id, None)
                send_msg(chat_id, "Отмена.", reply_markup=get_main_keyboard(chat_id))
            else:
                ext = text.strip().lower().lstrip(".")
                user_state[chat_id] = "wait_file_content"
                user_state[f"{chat_id}_ext"] = ext
                send_msg(chat_id, f"Содержимое .{ext}:", reply_markup=get_main_keyboard(chat_id))
        elif user_state.get(chat_id) == "wait_file_content":
            ext = user_state.pop(f"{chat_id}_ext", "txt")
            user_state.pop(chat_id, None)
            send_as_file(chat_id, text, ext)
        else:
            tg_post("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=(3, 8))
            clean, flags = parse_tags(text)
            want_voice = flags["voice"]
            want_video = flags["video"]
            mode_override = flags["mode"]
            want_file = flags["file"]
            if want_video:
                if not clean:
                    send_msg(chat_id, "🎬 Напиши промпт для видео после тега `<video>` или без него.", reply_markup=get_main_keyboard(chat_id))
                else:
                    send_video(chat_id, clean)
                return
            if not clean:
                clean = "Расскажи что-нибудь интересное."
            answer = ask_ai(chat_id, clean, mode_override=mode_override)
            if want_file:
                if is_ai_error(answer):
                    send_msg(chat_id, answer, reply_markup=get_main_keyboard(chat_id))
                else:
                    blocks = re.findall(r"```[a-zA-Z0-9_+-]*\n([\s\S]*?)```", answer)
                    send_as_file(chat_id, blocks[0] if blocks else answer, want_file)
            else:
                send_smart_reply(chat_id, answer)
            if want_voice and not is_ai_error(answer):
                send_voice(chat_id, answer)
    except Exception as e:
        print(f"[handle_message ERROR] {e}\n{traceback.format_exc()}", flush=True)
        send_msg(chat_id, f"⚠️ Внутренняя ошибка: {e}", reply_markup=get_main_keyboard(chat_id))
    finally:
        save_storage()

# ========== ЦИКЛ ПОЛЛИНГА ==========
POOL = ThreadPoolExecutor(max_workers=4)
_bot_thread = None

def run_bot_loop():
    global OWNER_ID
    load_storage()
    fetch_groq_models(force=True)
    try:
        r = requests.post(f"{TG_URL}/deleteWebhook", timeout=(5, 15)).json()
        print(f"[init] deleteWebhook: {r.get('ok')} {r.get('description', '')}", flush=True)
    except Exception as e:
        print(f"[init] deleteWebhook error: {e}", flush=True)
    if WEBAPP_URL:
        try:
            r = requests.post(f"{TG_URL}/setChatMenuButton",
                              json={"menu_button": {"type": "web_app", "text": "Syntix", "web_app": {"url": WEBAPP_URL}}},
                              timeout=(5, 15)).json()
            print("[init] setChatMenuButton:", r.get("ok"), r.get("description", ""), flush=True)
        except Exception as e:
            print("[init] setChatMenuButton error:", e, flush=True)
    print(f"✅ Syntix запущен! Владелец: {OWNER_ID or 'не задан'} | WebApp: {WEBAPP_URL or 'не задан'}", flush=True)
    offset = 0
    while True:
        try:
            resp = requests.get(f"{TG_URL}/getUpdates", params={"offset": offset, "timeout": 15}, timeout=(5, 22)).json()
            BOT_STATUS["last_poll"] = time.time()
            if not resp.get("ok"):
                err = resp.get("error_code")
                desc = resp.get("description", "")
                BOT_STATUS["last_error"] = f"{err}: {desc}"
                print(f"⚠️ Telegram error {err}: {desc}", flush=True)
                time.sleep(5 if err == 409 else 3)
                continue
            BOT_STATUS["last_error"] = ""
            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                if update.get("callback_query"):
                    tg_post("answerCallbackQuery", {"callback_query_id": update["callback_query"]["id"]}, timeout=(3, 8))
                    continue
                msg = update.get("message")
                if msg:
                    POOL.submit(handle_message, msg)
        except requests.exceptions.Timeout:
            BOT_STATUS["last_poll"] = time.time()
        except Exception as e:
            BOT_STATUS["last_error"] = str(e)
            print(f"[LOOP ERROR] {e}", flush=True)
            time.sleep(3)

def watchdog():
    global _bot_thread
    while True:
        try:
            if _bot_thread is None or not _bot_thread.is_alive():
                print("[watchdog] запуск/перезапуск run_bot_loop...", flush=True)
                _bot_thread = threading.Thread(target=run_bot_loop, daemon=True)
                _bot_thread.start()
            elif BOT_STATUS["last_poll"] and time.time() - BOT_STATUS["last_poll"] > 90:
                print("[watchdog] поллинг завис >90с, перезапуск...", flush=True)
                _bot_thread = threading.Thread(target=run_bot_loop, daemon=True)
                _bot_thread.start()
        except Exception as e:
            print(f"[watchdog ERROR] {e}", flush=True)
        time.sleep(30)

def keep_alive():
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        print("[keep_alive] RENDER_EXTERNAL_URL не задан", flush=True)
        return
    while True:
        time.sleep(600)
        try:
            requests.get(f"{url}/health", timeout=(5, 15))
            print("[keep_alive] ping OK", flush=True)
        except Exception as e:
            print(f"[keep_alive] error: {e}", flush=True)

# ========== АВТОРИЗАЦИЯ WEBAPP ==========
def verify_init_data(init_data):
    if not init_data:
        return None
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        hash_val = parsed.pop("hash", None)
        if not hash_val:
            return None
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", TG_TOKEN.encode("utf-8"), hashlib.sha256).digest()
        computed = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(computed, hash_val):
            return None
        return json.loads(parsed.get("user", "{}"))
    except Exception:
        return None

def get_auth_chat_id():
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if not init_data and request.is_json:
        data = request.get_json(silent=True) or {}
        init_data = data.get("initData", "")
    user = verify_init_data(init_data)
    if user and user.get("id"):
        return int(user["id"])
    if os.environ.get("DEV_ALLOW_NO_AUTH") == "1":
        dbg = request.headers.get("X-Debug-Chat-Id", "")
        if dbg.isdigit():
            return int(dbg)
    return None

# ========== FLASK ==========
app = Flask(__name__)

@app.route("/")
def index():
    return "Syntix bot is running"

@app.route("/health")
def health():
    alive = bool(_bot_thread and _bot_thread.is_alive())
    return jsonify({
        "ok": True, "bot_alive": alive,
        "last_poll_ago": round(time.time() - BOT_STATUS["last_poll"], 1) if BOT_STATUS["last_poll"] else None,
        "last_error": BOT_STATUS["last_error"],
    }), 200 if alive else 500

@app.route("/app")
def webapp_index():
    return send_from_directory(WEBAPP_DIR, "index.html")

@app.route("/app/<path:filename>")
def webapp_static(filename):
    return send_from_directory(WEBAPP_DIR, filename)

@app.route("/api/me")
def api_me():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    return jsonify(ok=True, chat_id=chat_id, code=get_user_code(chat_id),
                   mode=bool(user_detail_mode.get(chat_id, False)),
                   incognito=bool(user_incognito.get(chat_id, False)),
                   owner=is_owner(chat_id))

@app.route("/api/history")
def api_history():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    msgs = [{"role": m["role"], "text": content_to_text(m["content"])} for m in user_memory.get(chat_id, [])]
    return jsonify(ok=True, messages=msgs)

@app.route("/api/ask", methods=["POST"])
def api_ask():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="empty"), 400
    clean, flags = parse_tags(text)
    if flags["video"]:
        return jsonify(ok=True, type="video", prompt=clean or text)
    if not clean:
        clean = "Расскажи что-нибудь интересное."
    answer = ask_ai(chat_id, clean, mode_override=flags["mode"])
    if flags["file"]:
        blocks = re.findall(r"```[a-zA-Z0-9_+-]*\n([\s\S]*?)```", answer)
        content = blocks[0] if blocks else answer
        return jsonify(ok=True, type="file", content=content, ext=flags["file"], answer=answer)
    return jsonify(ok=True, type="text", answer=answer, voice=flags["voice"])

@app.route("/api/image", methods=["POST"])
def api_image():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    style_label = data.get("style") or "🎨 Без стиля"
    if not prompt:
        return jsonify(ok=False, error="empty"), 400
    suffix = IMAGE_STYLES.get(style_label, "")
    img, err = generate_image_bytes(prompt, suffix)
    if err or not img:
        return jsonify(ok=False, error=err or "image failed"), 500
    b64 = base64.b64encode(img).decode()
    return jsonify(ok=True, data_uri=f"data:image/jpeg;base64,{b64}")

@app.route("/api/video", methods=["POST"])
def api_video():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify(ok=False, error="empty"), 400
    url, err = generate_video_url(prompt)
    if err or not url:
        return jsonify(ok=False, error=err or "video failed"), 500
    token = secrets.token_urlsafe(16)
    with VIDEO_TOKENS_LOCK:
        now = time.time()
        for k in [k for k, v in video_tokens.items() if v[2] < now]:
            video_tokens.pop(k, None)
        video_tokens[token] = (chat_id, url, now + 600)
    return jsonify(ok=True, proxy_url=f"/api/video_proxy?token={token}")

@app.route("/api/video_proxy")
def api_video_proxy():
    token = request.args.get("token", "")
    with VIDEO_TOKENS_LOCK:
        info = video_tokens.pop(token, None)
    if not info:
        return "invalid", 403
    cid, url, exp = info
    if time.time() > exp:
        return "expired", 403
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not (host == "sharktide-lightning.hf.space" or host.endswith(".hf.space")):
        return "forbidden", 403
    try:
        r = requests.get(url, stream=True, timeout=(10, 300))
        if r.status_code != 200:
            return f"upstream {r.status_code}", 502
        ct = r.headers.get("Content-Type", "video/mp4")
        return Response(stream_with_context(r.iter_content(chunk_size=8192)), content_type=ct)
    except Exception as e:
        return str(e), 500

@app.route("/api/voice", methods=["POST"])
def api_voice():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="empty"), 400
    audio = generate_voice_bytes(chat_id, text)
    if not audio:
        return jsonify(ok=False, error="voice failed"), 500
    return Response(audio, mimetype="audio/mpeg")

@app.route("/api/clear", methods=["POST"])
def api_clear():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    user_memory[chat_id] = []
    save_storage()
    return jsonify(ok=True)

@app.route("/api/incognito", methods=["POST"])
def api_incognito():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    user_incognito[chat_id] = not user_incognito.get(chat_id, False)
    save_storage()
    return jsonify(ok=True, incognito=user_incognito[chat_id])

@app.route("/api/mode", methods=["POST"])
def api_mode():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    user_detail_mode[chat_id] = not user_detail_mode.get(chat_id, False)
    save_storage()
    return jsonify(ok=True, mode=user_detail_mode[chat_id])

@app.route("/api/tags")
def api_tags():
    return jsonify(ok=True, text=TAGS_TEXT)

@app.route("/api/export")
def api_export():
    chat_id = get_auth_chat_id()
    if not chat_id:
        return jsonify(ok=False, error="unauthorized"), 401
    hist = user_memory.get(chat_id, [])
    code = get_user_code(chat_id)
    header = (
        f"=== ИСТОРИЯ ЧАТА SYNTIX ===\nДата: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"Chat ID: {chat_id}\nКод: {code}\nСообщений: {len(hist)}\n{'=' * 40}\n\n"
    )
    text = header + _history_to_text(hist)
    return Response(text, mimetype="text/plain",
                    headers={"Content-Disposition": f"attachment; filename=syntix_{code}.txt"})

if __name__ == "__main__":
    _bot_thread = threading.Thread(target=run_bot_loop, daemon=True)
    _bot_thread.start()
    threading.Thread(target=watchdog, daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)
