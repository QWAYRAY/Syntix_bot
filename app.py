import base64
import hashlib
import io
import json
import os
import re
import threading
import time
import urllib.parse
import requests
from flask import Flask

# ========== НАСТРОЙКИ ==========
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "9263787328:AAErvw_GelM74-wldznb76XqgJcfTx-DI4A").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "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").strip()

TG_URL = "https://api.telegram.org/bot" + TG_TOKEN
TG_FILE_URL = "https://api.telegram.org/file/bot" + TG_TOKEN
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
IMG_AI_URL = "https://image.pollinations.ai/prompt/"

BASE_DIR = os.environ.get("STORAGE_DIR", "/tmp")
try:
    os.makedirs(BASE_DIR, exist_ok=True)
except Exception:
    pass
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

MAX_HISTORY = 16
MAX_DOC_CHARS = 6000
MAX_MSG_CHARS = 3500
MAX_TOTAL_CHARS = 11000
MAX_TRACKED_MSGS = 200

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

# ========== ДИНАМИЧЕСКИЙ ВЫБОР МОДЕЛЕЙ GROQ ==========
_groq_models_cache = {"ts": 0.0, "vision": [], "text": [], "all": []}

def fetch_groq_models(force=False):
    now = time.time()
    if not force and now - _groq_models_cache["ts"] < 3600 and _groq_models_cache["all"]:
        return _groq_models_cache

    headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
    try:
        r = requests.get(GROQ_MODELS_URL, headers=headers, timeout=20)
        if r.status_code == 200:
            data = r.json()
            items = data.get("data", [])
            ids = [m.get("id") for m in items if isinstance(m, dict) and m.get("id")]
            vision_kw = ("vision", "scout", "maverick", "vl", "qwen", "llava", "pixtral")
            bad_kw = ("whisper", "tts", "guard", "playai", "embed", "rerank")
            vision = [mid for mid in ids if any(k in mid.lower() for k in vision_kw) and not any(b in mid.lower() for b in bad_kw)]
            text = [mid for mid in ids if not any(k in mid.lower() for k in vision_kw) and not any(b in mid.lower() for b in bad_kw)]

            # Приоритеты
            preferred_text = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "gemma2-9b-it", "deepseek-r1-distill-llama-70b"]
            ordered_text = [m for m in preferred_text if m in text] + [m for m in text if m not in preferred_text]

            preferred_vision = [
                "meta-llama/llama-4-scout-17b-16e-instruct",
                "meta-llama/llama-4-maverick-17b-128e-instruct",
                "qwen/qwen2.5-vl-32b-instruct",
                "llama-3.2-11b-vision-preview",
                "llama-3.2-90b-vision-preview",
            ]
            ordered_vision = [m for m in preferred_vision if m in vision] + [m for m in vision if m not in preferred_vision]

            _groq_models_cache.update({
                "ts": now,
                "all": ids,
                "text": ordered_text,
                "vision": ordered_vision
            })
            print(f"[groq] models loaded: text={ordered_text[:3]}, vision={ordered_vision[:3]}")
            return _groq_models_cache
        else:
            print(f"[groq] models fetch error {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[groq] models fetch exception: {e}")

    # Фолбэк, если список получить не удалось
    _groq_models_cache.update({
        "ts": now,
        "all": [],
        "text": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "vision": [
            "meta-llama/llama-4-scout-17b-16e-instruct",
            "meta-llama/llama-4-maverick-17b-128e-instruct",
            "qwen/qwen2.5-vl-32b-instruct"
        ]
    })
    return _groq_models_cache

# ========== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ==========
def make_user_code(chat_id, username):
    seed = f"{chat_id}|{username or 'guest'}|tg-bot-secret-v1"
    h = hashlib.sha256(seed.encode("utf-8")).digest()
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
        with open(STORAGE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        meta_global = data.pop("_meta", {}) if isinstance(data, dict) else {}
        try:
            OWNER_ID = int(meta_global.get("owner_id", 0) or 0)
        except Exception:
            OWNER_ID = 0
        for cid_str, ch in data.items():
            try:
                cid = int(cid_str)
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
                "username": ch.get("username"),
                "first_name": ch.get("first_name"),
                "last_seen": ch.get("last_seen"),
                "count": ch.get("count", 0),
                "code": ch.get("code"),
            }
        print(f"[storage] loaded {len(chat_meta)} chats, owner={OWNER_ID} from {STORAGE_FILE}")
    except Exception as e:
        print(f"[storage load error] {e}")

def save_storage():
    data = {"_meta": {"owner_id": OWNER_ID}}
    all_cids = set(user_memory.keys()) | set(chat_meta.keys()) | set(user_voice.keys()) | set(user_detail_mode.keys()) | set(user_incognito.keys())
    for cid in all_cids:
        meta = chat_meta.get(cid, {})
        data[str(cid)] = {
            "history": user_memory.get(cid, []),
            "voice": user_voice.get(cid),
            "detail_mode": user_detail_mode.get(cid, False),
            "incognito": user_incognito.get(cid, False),
            "username": meta.get("username"),
            "first_name": meta.get("first_name"),
            "last_seen": meta.get("last_seen"),
            "count": meta.get("count", 0),
            "code": meta.get("code"),
        }
    try:
        with open(STORAGE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[storage save error] {e}")

def log_message(chat_id, msg, kind):
    from_user = msg.get("from", {}) or {}
    username = from_user.get("username")
    first_name = from_user.get("first_name", "?")
    label = f"@{username}" if username else str(first_name)
    if kind == "text":
        content = "[ТЕКСТ] " + (msg.get("text") or "")
    elif kind == "photo":
        content = "[ФОТО] " + (msg.get("caption") or "")
    elif kind == "document":
        doc = msg.get("document", {})
        content = f"[ФАЙЛ {doc.get('file_name', '?')}] " + (msg.get("caption") or "")
    elif kind == "voice":
        content = "[ГОЛОСОВОЕ]"
    else:
        content = f"[{kind}]"
    content = content.replace("\n", " ").replace("\r", "")[:300]
    ts = time.strftime("%H:%M:%S")
    owner_tag = " [OWNER]" if chat_id == OWNER_ID else ""
    print(f"[{ts}] CHAT {chat_id}{owner_tag} | {label} / {first_name} | {content}")

def update_chat_meta(chat_id, msg, incognito):
    if incognito:
        return
    from_user = msg.get("from", {}) or {}
    meta = chat_meta.setdefault(chat_id, {})
    meta["username"] = from_user.get("username")
    meta["first_name"] = from_user.get("first_name", "?")
    meta["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
    meta["count"] = meta.get("count", 0) + 1
    if not meta.get("code"):
        meta["code"] = make_user_code(chat_id, meta["username"])

def get_main_keyboard(chat_id):
    inc_label = "🕶 Инкогнито: ВКЛ" if user_incognito.get(chat_id, False) else "🕶 Инкогнито: ВЫКЛ"
    kb = [
        [{"text": "🧹 Очистить память"}, {"text": "🗑 Удалить всё"}],
        [{"text": inc_label}, {"text": "🎨 Нарисовать картинку"}],
        [{"text": "🔊 Озвучить текст"}, {"text": "🎙 Выбор голоса"}],
        [{"text": "📏 Режим ответа"}, {"text": "📁 Создать файл"}],
        [{"text": "🏷 Теги <>"}, {"text": "💾 Сохранить чат"}],
        [{"text": "🆔 Мой код"}, {"text": "ℹ️ Помощь и команды"}]
    ]
    if is_owner(chat_id):
        kb.insert(5, [{"text": "📋 Список чатов"}, {"text": "📤 Сохранить все чаты"}])
    return {"keyboard": kb, "resize_keyboard": True}

def track_message(chat_id, message_id):
    if not message_id:
        return
    lst = user_msg_ids.setdefault(chat_id, [])
    lst.append(message_id)
    if len(lst) > MAX_TRACKED_MSGS:
        del lst[:-MAX_TRACKED_MSGS]

def delete_all_messages(chat_id):
    ids = user_msg_ids.pop(chat_id, [])
    for mid in ids:
        try:
            requests.post(f"{TG_URL}/deleteMessage", json={"chat_id": chat_id, "message_id": mid}, timeout=10)
            time.sleep(0.05)
        except Exception:
            pass

def has_cyrillic(s):
    return bool(re.search(r"[а-яА-ЯёЁ]", s or ""))

def is_ai_error(s):
    if not s:
        return True
    head = s.strip()[:80]
    return head.startswith(("Ошибка сервера", "Ошибка сети", "⚠️", "[STT", "Ошибка Groq"))

def get_system_prompt(chat_id, mode_override=None, user_prompt=""):
    is_detailed = mode_override if mode_override is not None else user_detail_mode.get(chat_id, False)
    length_rule = (
        "Давай максимально подробные, глубокие и развёрнутые ответы с примерами и объяснениями. "
        if is_detailed else
        "Обычный текст держи кратким (1-3 предложения). "
    )
    lang_rule = (
        "КРИТИЧЕСКОЕ ПРАВИЛО ЯЗЫКА: пользователь пишет на русском. Отвечай ТОЛЬКО на русском языке. "
        "Запрещено вставлять слова на чешском, польском, немецком или смешивать языки. "
        "Английские слова допустимы только внутри кода/названий технологий. "
        if has_cyrillic(user_prompt) else
        "Отвечай строго на языке последнего сообщения пользователя, не смешивай языки. "
    )
    return (
        "Ты — Syntix, хамелеон в общении и крутой программист. " + lang_rule +
        "Копируй тон и сленг собеседника, но без смены языка. "
        + length_rule +
        "Если просят написать код, обязательно оформляй его в блок тройных кавычек ```язык ... ```."
    )

def compact_content(content, max_chars=MAX_MSG_CHARS):
    if isinstance(content, list):
        out = []
        for item in content:
            if item.get("type") == "text":
                t = item.get("text", "")
                if len(t) > max_chars:
                    t = t[:max_chars//2] + "\n...[обрезано]...\n" + t[-max_chars//2:]
                out.append({"type": "text", "text": t})
            else:
                out.append(item)
        return out
    s = str(content)
    if len(s) > max_chars:
        return s[:max_chars//2] + "\n...[обрезано]...\n" + s[-max_chars//2:]
    return s

def build_compact_history(chat_id):
    history = user_memory.get(chat_id, [])[-MAX_HISTORY:]
    compacted = []
    total = 0
    for m in reversed(history):
        c = compact_content(m["content"])
        clen = len(str(c))
        if total + clen > MAX_TOTAL_CHARS and compacted:
            break
        compacted.append({"role": m["role"], "content": c})
        total += clen
    compacted.reverse()
    return compacted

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

    sys_prompt = get_system_prompt(chat_id, mode_override, prompt)
    messages = [{"role": "system", "content": sys_prompt}] + history_msgs

    models_info = fetch_groq_models()
    if image_b64:
        models = list(models_info.get("vision") or [])
    else:
        models = list(models_info.get("text") or [])

    if not models:
        # Если список не пришёл — базовый фолбэк
        if image_b64:
            models = [
                "meta-llama/llama-4-scout-17b-16e-instruct",
                "meta-llama/llama-4-maverick-17b-128e-instruct",
                "qwen/qwen2.5-vl-32b-instruct",
                "llama-3.2-11b-vision-preview"
            ]
        else:
            models = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json"
    }

    last_err = None
    tried = []
    for model in models:
        tried.append(model)
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.7,
            "max_tokens": 4096
        }
        try:
            resp = requests.post(GROQ_URL, json=payload, headers=headers, timeout=55)
            if resp.status_code == 200:
                data = resp.json()
                answer = data["choices"][0]["message"]["content"]
                if answer and answer.strip():
                    if not incognito:
                        user_memory[chat_id].append({"role": "assistant", "content": answer})
                    return answer.strip()
            else:
                last_err = f"Ошибка Groq ({resp.status_code}): {resp.text[:200]}"
                # 404/400 — модель удалена/недоступна, пробуем следующую
                if resp.status_code in (400, 404):
                    continue
                if resp.status_code in (401, 403):
                    break
                if resp.status_code == 429:
                    break
        except Exception as e:
            last_err = f"Ошибка сети: {e}"

    if image_b64 and tried:
        avail = models_info.get("all") or []
        return (
            "⚠️ Ни одна Vision-модель Groq не сработала (возможно, доступ к ним закрыт).\n"
            f"Пробовал: {', '.join(tried[:4])}\n"
            + (f"Доступные модели: {', '.join(avail[:8])}" if avail else "")
        )

    if last_err and "429" in last_err:
        return "⚠️ Лимит Groq (429). Подожди 10–20 секунд и повтори."
    if last_err and "401" in last_err:
        return "⚠️ Неверный ключ Groq (401). Проверь GROQ_API_KEY."
    return last_err or "⚠️ Groq не ответил."

def send_msg(chat_id, text, parse_mode=None, reply_markup=None):
    if not text or not text.strip():
        return
    payload = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = requests.post(f"{TG_URL}/sendMessage", json=payload).json()
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))
    elif parse_mode:
        clean = re.sub(r"<[^>]+>", "", text)
        fb = {"chat_id": chat_id, "text": clean[:4096]}
        if reply_markup:
            fb["reply_markup"] = reply_markup
        res2 = requests.post(f"{TG_URL}/sendMessage", json=fb).json()
        if res2.get("ok"):
            track_message(chat_id, res2.get("result", {}).get("message_id"))

def send_as_file(chat_id, content, ext):
    if is_ai_error(content):
        send_msg(chat_id, content, reply_markup=get_main_keyboard(chat_id))
        return
    requests.post(f"{TG_URL}/sendChatAction", json={"chat_id": chat_id, "action": "upload_document"})
    ext = ext.lower().lstrip(".")
    if ext not in {"txt", "md", "log", "csv"}:
        blocks = re.findall(r"```(?:[a-zA-Z0-9_+-]*)\n([\s\S]*?)```", content)
        if blocks:
            content = "\n\n".join(blocks)
    file_obj = io.BytesIO(content.encode("utf-8"))
    file_obj.name = f"result_{int(time.time())}.{ext}"
    res = requests.post(
        f"{TG_URL}/sendDocument",
        data={"chat_id": chat_id, "caption": f"📎 Готово! Файл .{ext}"},
        files={"document": (file_obj.name, file_obj)}
    ).json()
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
        lines.append(f"--- [{i}] {role} ---")
        lines.append(str(content))
        lines.append("")
    return "\n".join(lines)

def export_history(chat_id):
    history = user_memory.get(chat_id, [])
    if not history:
        send_msg(chat_id, "📜 История пуста.", reply_markup=get_main_keyboard(chat_id))
        return
    code = get_user_code(chat_id)
    meta = chat_meta.get(chat_id, {})
    header = [
        "=== ИСТОРИЯ ЧАТА SYNTIX ===",
        f"Дата: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Chat ID: {chat_id}",
        f"Код: {code}",
        f"Юзер: @{meta.get('username') or '-'} / {meta.get('first_name') or '-'}",
        f"Сообщений: {len(history)}",
        "=" * 40,
        ""
    ]
    text = "\n".join(header) + _history_to_text(history)
    file_obj = io.BytesIO(text.encode("utf-8"))
    file_obj.name = f"chat_{code}_{int(time.time())}.txt"
    requests.post(f"{TG_URL}/sendChatAction", json={"chat_id": chat_id, "action": "upload_document"})
    note = " (инкогнито ВКЛ)" if user_incognito.get(chat_id, False) else ""
    res = requests.post(
        f"{TG_URL}/sendDocument",
        data={"chat_id": chat_id, "caption": f"📜 Чат {code} ({len(history)} сообщений){note}\n💾 Тапни файл → «Сохранить в Файлы» — файл останется на твоём устройстве."},
        files={"document": (file_obj.name, file_obj)}
    ).json()
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))

def list_chats(chat_id):
    if not chat_meta:
        send_msg(chat_id, "📋 Чатов пока нет.", reply_markup=get_main_keyboard(chat_id))
        return
    lines = ["📋 Все чаты, которые знает Syntix:\n"]
    items = sorted(chat_meta.items(), key=lambda x: x[1].get("last_seen") or "", reverse=True)
    for cid, meta in items:
        code = meta.get("code") or get_user_code(cid)
        uname = f"@{meta['username']}" if meta.get("username") else (meta.get("first_name") or "?")
        cnt = meta.get("count", 0)
        last = meta.get("last_seen") or "?"
        hist_len = len(user_memory.get(cid, []))
        owner_mark = " 👑" if cid == OWNER_ID else ""
        lines.append(f"• {code} — {uname}{owner_mark} — id {cid} — сообщений: {cnt} (в памяти: {hist_len}) — {last}")
    lines.append(f"\nВсего чатов: {len(chat_meta)}")
    send_msg(chat_id, "\n".join(lines), reply_markup=get_main_keyboard(chat_id))

def export_all_chats(chat_id):
    if not chat_meta:
        send_msg(chat_id, "📤 Нечего сохранять — чатов пока нет.", reply_markup=get_main_keyboard(chat_id))
        return
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "=== ЭКСПОРТ ВСЕХ ЧАТОВ SYNTIX ===",
        f"Дата: {ts}",
        f"Всего чатов: {len(chat_meta)}",
        f"Владелец: {OWNER_ID}",
        "=" * 50,
        ""
    ]
    for cid in sorted(chat_meta.keys(), key=lambda c: chat_meta[c].get("last_seen") or "", reverse=True):
        meta = chat_meta[cid]
        code = meta.get("code") or get_user_code(cid)
        uname = f"@{meta['username']}" if meta.get("username") else (meta.get("first_name") or "?")
        lines.append(f"### ЧАТ {code} | id {cid} | {uname} | сообщений: {meta.get('count', 0)} | последнее: {meta.get('last_seen', '?')}")
        history = user_memory.get(cid, [])
        if not history:
            lines.append("  (история пуста или инкогнито)")
        else:
            for i, m in enumerate(history, 1):
                role = "👤" if m["role"] == "user" else "🤖"
                content = m["content"]
                if isinstance(content, list):
                    parts = []
                    for item in content:
                        if item.get("type") == "text":
                            parts.append(item.get("text", ""))
                        elif item.get("type") == "image_url":
                            parts.append("[ИЗОБРАЖЕНИЕ]")
                    content = " ".join(parts)
                lines.append(f"[{i}] {role} {str(content)[:2000]}")
        lines.append("")
        lines.append("-" * 40)
        lines.append("")
    txt = "\n".join(lines)
    requests.post(f"{TG_URL}/sendChatAction", json={"chat_id": chat_id, "action": "upload_document"})
    file_obj = io.BytesIO(txt.encode("utf-8"))
    file_obj.name = f"all_chats_{int(time.time())}.txt"
    res = requests.post(
        f"{TG_URL}/sendDocument",
        data={"chat_id": chat_id, "caption": f"📤 Все чаты ({len(chat_meta)}) — читаемый TXT"},
        files={"document": (file_obj.name, file_obj)}
    ).json()
    if res.get("ok"):
        track_message(chat_id, res.get("result", {}).get("message_id"))

    backup = {}
    for cid, meta in chat_meta.items():
        backup[str(cid)] = {
            "meta": meta,
            "history": user_memory.get(cid, []),
            "voice": user_voice.get(cid),
            "detail_mode": user_detail_mode.get(cid, False),
            "incognito": user_incognito.get(cid, False),
        }
    json_bytes = json.dumps(backup, ensure_ascii=False, indent=2).encode("utf-8")
    file_obj2 = io.BytesIO(json_bytes)
    file_obj2.name = f"chats_backup_{int(time.time())}.json"
    res2 = requests.post(
        f"{TG_URL}/sendDocument",
        data={"chat_id": chat_id, "caption": "💾 JSON-бэкап (для восстановления)"},
        files={"document": (file_obj2.name, file_obj2)}
    ).json()
    if res2.get("ok"):
        track_message(chat_id, res2.get("result", {}).get("message_id"))

def send_voice(chat_id, text_to_speak):
    if is_ai_error(text_to_speak):
        return
    requests.post(f"{TG_URL}/sendChatAction", json={"chat_id": chat_id, "action": "record_voice"})
    try:
        clean = re.sub(r"```[\s\S]*?```", " код в сообщении ", text_to_speak)
        clean = re.sub(r"[*`#_]", "", clean).strip() or "Готово!"
        profile = VOICE_PROFILES.get(user_voice.get(chat_id, "ru"), VOICE_PROFILES["ru"])
        tl = profile["tl"]
        if user_voice.get(chat_id, "ru") == "ru" and not has_cyrillic(clean):
            tl = "en"
        tts_host = "https://translate.google.com/translate_tts"
        headers = {"User-Agent": "Mozilla/5.0"}
        audio = bytearray()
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
        for ch in chunks:
            params = {"ie": "UTF-8", "q": ch, "tl": tl, "client": "tw-ob",
                      "ttsspeed": "0.24" if profile["slow"] else "1"}
            r = requests.get(tts_host, params=params, headers=headers, timeout=15)
            if r.status_code == 200:
                audio.extend(r.content)
        if audio:
            res = requests.post(f"{TG_URL}/sendVoice", data={"chat_id": chat_id},
                                files={"voice": ("voice.mp3", bytes(audio))}).json()
            if res.get("ok"):
                track_message(chat_id, res.get("result", {}).get("message_id"))
        else:
            send_msg(chat_id, "Не удалось озвучить.", reply_markup=get_main_keyboard(chat_id))
    except Exception as e:
        send_msg(chat_id, f"Ошибка озвучки: {e}", reply_markup=get_main_keyboard(chat_id))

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
    link_tokens = []
    def _save_link(m):
        idx = len(link_tokens)
        link_tokens.append((m.group(1), m.group(2)))
        return f"\x00LINK{idx}\x00"
    text = re.sub(r"\[([^\]]+)\]\((https?://[^\)]+)\)", _save_link, text)
    text = re.sub(r"(?m)^\s*([-*_]\s*){3,}$", "─────────", text)
    def _heading(m):
        level = len(m.group(1))
        title = m.group(2).strip()
        emoji = {1: "🔷 ", 2: "🔹 ", 3: "▪️ ", 4: "▫️ "}.get(level, "")
        return f"{emoji}<b>{title}</b>"
    text = re.sub(r"(?m)^(#{1,6})\s+(.+)$", _heading, text)
    def _quote(m):
        lines = m.group(0).rstrip("\n").split("\n")
        cleaned = [re.sub(r"^\s*>\s?", "", l) for l in lines]
        return "<blockquote>" + "\n".join(cleaned) + "</blockquote>\n"
    text = re.sub(r"(?m)(?:^>.*(?:\n|$))+", _quote, text)
    text = re.sub(r"(?m)^(\s*)[-*+]\s+", r"\1• ", text)
    lines = text.split("\n")
    out_lines, table_buf = [], []
    def _flush_table():
        if table_buf:
            out_lines.append("<pre>" + "\n".join(table_buf) + "</pre>")
            table_buf.clear()
    for line in lines:
        stripped = line.strip()
        is_sep = bool(re.match(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?$", stripped))
        is_row = stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 3
        if is_sep:
            if table_buf:
                table_buf.append("─" * 40)
            continue
        if is_row:
            table_buf.append(line)
        else:
            _flush_table()
            out_lines.append(line)
    _flush_table()
    text = "\n".join(out_lines)
    inline_codes = []
    def _save_code(m):
        idx = len(inline_codes)
        inline_codes.append(m.group(1))
        return f"\x00CODE{idx}\x00"
    text = re.sub(r"`([^`\n]+)`", _save_code, text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<u>\1</u>", text, flags=re.DOTALL)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text, flags=re.DOTALL)
    text = re.sub(r"\|\|(.+?)\|\|", r"<tg-spoiler>\1</tg-spoiler>", text, flags=re.DOTALL)
    text = re.sub(r"(?<![\*\w])\*(?![\*\s])([^\*\n]+?)(?<![\*\s])\*(?![\*])", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(?![\s_])([^_\n]+?)(?<![\s_])_(?!\w)", r"<i>\1</i>", text)
    def _restore_code(m):
        idx = int(m.group(1))
        return f"<code>{inline_codes[idx]}</code>"
    text = re.sub(r"\x00CODE(\d+)\x00", _restore_code, text)
    def _restore_link(m):
        idx = int(m.group(1))
        label, url = link_tokens[idx]
        return f'<a href="{url}">{label}</a>'
    text = re.sub(r"\x00LINK(\d+)\x00", _restore_link, text)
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
                time.sleep(0.3)
        else:
            for chunk in split_text(part, limit=3000):
                html = md_to_html(chunk)
                send_msg(chat_id, html, parse_mode="HTML")
                time.sleep(0.3)

def send_image(chat_id, prompt, style_suffix=""):
    requests.post(f"{TG_URL}/sendChatAction", json={"chat_id": chat_id, "action": "upload_photo"})
    encoded = urllib.parse.quote(prompt + style_suffix)
    url = f"{IMG_AI_URL}{encoded}?width=1024&height=1024&seed={int(time.time())}&model=flux&nologo=true"
    try:
        r = requests.get(url, timeout=45)
        ct = (r.headers.get("Content-Type") or "").lower()
        if r.status_code == 200 and "image" in ct:
            res = requests.post(
                f"{TG_URL}/sendPhoto",
                data={
                    "chat_id": chat_id,
                    "caption": f"🎨 {prompt}",
                    "reply_markup": json.dumps(get_main_keyboard(chat_id), ensure_ascii=False)
                },
                files={"photo": ("image.jpg", r.content)}
            ).json()
            if res.get("ok"):
                track_message(chat_id, res.get("result", {}).get("message_id"))
        else:
            send_msg(chat_id, f"Ошибка генерации ({r.status_code})", reply_markup=get_main_keyboard(chat_id))
    except Exception as e:
        send_msg(chat_id, f"Ошибка фото: {e}", reply_markup=get_main_keyboard(chat_id))

def download_tg_file(file_id):
    info = requests.get(f"{TG_URL}/getFile", params={"file_id": file_id}, timeout=15).json()
    return requests.get(f"{TG_FILE_URL}/{info['result']['file_path']}", timeout=30).content

# ========== ТЕКСТЫ ==========
TAGS_TEXT = (
    "🏷 **Все теги-модификаторы Syntix:**\n\n"
    "`<voice>` — озвучить ответ ИИ\n"
    "`<k>` — кратко (1–3 предложения)\n"
    "`<n>` — подробно (неограниченно)\n"
    "`<file form=py>` — создать файл (`py`, `js`, `html`, `txt`, `md`, `json`, `css`, `cpp`, `java`, ...)\n\n"
    "**Примеры:**\n"
    "• `Расскажи про Python <voice>`\n"
    "• `Напиши сортировку <file form=py> <k>`\n"
    "• `Объясни квантовую физику <n> <voice>`\n\n"
    "Можно комбинировать любые теги."
)

HELP_TEXT = (
    "🚀 **Syntix — возможности:**\n\n"
    "1. **Чтение файлов:** кинь `.py`, `.js`, `.txt` и т.д.\n"
    "2. **Фото (Vision):** отправь фото с вопросом.\n"
    "3. **Создание файлов:** `<file form=js>` (`py`, `html`, `java`, `txt`...).\n"
    "4. **Озвучка ответа:** `<voice>`.\n"
    "5. **Кратко/подробно:** `<k>` / `<n>` или кнопка 📏.\n"
    "6. **Голос диктора:** кнопка 🎙 или `/setvoice`.\n"
    "7. **Картинки со стилями:** кнопка 🎨.\n"
    "8. **Теги <>:** кнопка 🏷 или `/tags`.\n"
    "9. **💾 Сохранить чат:** кнопка 💾 или `/savechat` — файл **сразу** приходит в твой чат.\n"
    "10. **🆔 Мой код:** персональный код чата (шифр из юзера).\n"
    "11. **Инкогнито:** кнопка 🕶 или `/incognito`.\n"
    "12. **Удалить всё:** кнопка 🗑 или `/deleteall`.\n\n"
    "👑 **Владелец** (первый `/start`) дополнительно видит «📋 Список чатов» и «📤 Сохранить все чаты».\n\n"
    "🤖 **ИИ:** Groq (текст + Vision), динамический выбор доступных моделей.\n\n"
    "💡 Все файлы приходят как вложение. Чтобы сохранить на устройство — тапни файл → **«Сохранить в Файлы»** (iOS) / **«Сохранить как»** (ПК).\n\n"
    f"💾 Локальная база: `{STORAGE_FILE}`"
)

# ========== ОСНОВНОЙ ЦИКЛ БОТА ==========
def run_bot():
    global OWNER_ID
    load_storage()
    fetch_groq_models(force=True)
    print(f"✅ Syntix (Groq) запущен! Владелец: {OWNER_ID or 'не задан'}")
    offset = 0
    while True:
        try:
            resp = requests.get(f"{TG_URL}/getUpdates", params={"offset": offset, "timeout": 20}, timeout=25).json()
            if not resp.get("ok"):
                err = resp.get("error_code")
                if err == 401:
                    print("❌ 401 Unauthorized — токен неверный.")
                    time.sleep(10)
                elif err == 409:
                    print("⚠️ 409 Conflict — токен используется где-то ещё.")
                    time.sleep(5)
                else:
                    print(f"⚠️ Telegram error {err}: {resp.get('description')}")
                    time.sleep(3)
                continue

            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                cq = update.get("callback_query")
                if cq:
                    requests.post(f"{TG_URL}/answerCallbackQuery", json={"callback_query_id": cq.get("id")}, timeout=10)
                    continue

                msg = update.get("message")
                if not msg:
                    continue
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
                        requests.post(f"{TG_URL}/sendChatAction", json={"chat_id": chat_id, "action": "typing"})
                        try:
                            img_b64 = base64.b64encode(download_tg_file(msg["photo"][-1]["file_id"])).decode()
                            caption = msg.get("caption", "Опиши, что на фото.")
                            send_smart_reply(chat_id, ask_ai(chat_id, caption, image_b64=img_b64))
                        except Exception as e:
                            send_msg(chat_id, f"Фото не обработано: {e}", reply_markup=get_main_keyboard(chat_id))
                        continue

                    if "document" in msg:
                        requests.post(f"{TG_URL}/sendChatAction", json={"chat_id": chat_id, "action": "typing"})
                        try:
                            doc = msg["document"]
                            fname = doc.get("file_name", "file.txt")
                            raw = download_tg_file(doc["file_id"]).decode("utf-8", errors="replace")
                            content = raw[:MAX_DOC_CHARS]
                            if len(raw) > MAX_DOC_CHARS:
                                content += "\n...[файл обрезан для лимита ИИ]..."
                            caption = msg.get("caption", "Проанализируй файл.")
                            prompt = f"Файл `{fname}`.\nЗадача: {caption}\n\n```\n{content}\n```"
                            send_smart_reply(chat_id, ask_ai(chat_id, prompt))
                        except Exception as e:
                            send_msg(chat_id, f"Файл не прочитан: {e}", reply_markup=get_main_keyboard(chat_id))
                        continue

                    if "voice" in msg or "audio" in msg:
                        send_msg(chat_id, "❌ Голосовые отключены (нужен STT-сервис).", reply_markup=get_main_keyboard(chat_id))
                        continue

                    if "text" not in msg:
                        continue

                    text = msg["text"]

                    if text == "/start":
                        user_state.pop(chat_id, None)
                        became_owner = False
                        if OWNER_ID == 0:
                            OWNER_ID = chat_id
                            became_owner = True
                        code = get_user_code(chat_id)
                        extra = ""
                        if became_owner:
                            extra = f"\n\n👑 Ты — владелец Syntix (id {chat_id}). Тебе доступны /chats и /saveall."
                        send_msg(chat_id,
                                 f"Йоу! Я Syntix. Твой персональный код: `{code}`{extra}\n\n"
                                 "У тебя своя история и свой файл — 💾 «Сохранить чат» пришлёт .txt сразу, без подтверждений.\n"
                                 "Теги: `<voice>` `<k>` `<n>` `<file form=py>`.\n"
                                 "🤖 ИИ: Groq (модели подбираются автоматически), бесплатно.\n"
                                 "Кнопки ниже 👇",
                                 parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
                    elif text in ("/help", "ℹ️ Помощь и команды"):
                        user_state.pop(chat_id, None)
                        send_msg(chat_id, HELP_TEXT, parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
                    elif text in ("/tags", "🏷 Теги <>"):
                        user_state.pop(chat_id, None)
                        send_msg(chat_id, TAGS_TEXT, parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
                    elif text in ("/mycode", "🆔 Мой код"):
                        user_state.pop(chat_id, None)
                        code = get_user_code(chat_id)
                        send_msg(chat_id, f"🆔 Твой персональный код чата: `{code}`",
                                 parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
                    elif text in ("/savechat", "💾 Сохранить чат"):
                        user_state.pop(chat_id, None)
                        export_history(chat_id)
                    elif text in ("/chats", "📋 Список чатов"):
                        user_state.pop(chat_id, None)
                        if is_owner(chat_id):
                            list_chats(chat_id)
                        else:
                            send_msg(chat_id, "⛔ Только для владельца.", reply_markup=get_main_keyboard(chat_id))
                    elif text in ("/saveall", "📤 Сохранить все чаты"):
                        user_state.pop(chat_id, None)
                        if is_owner(chat_id):
                            export_all_chats(chat_id)
                        else:
                            send_msg(chat_id, "⛔ Только для владельца.", reply_markup=get_main_keyboard(chat_id))
                    elif text.startswith("🕶 Инкогнито") or text == "/incognito":
                        user_state.pop(chat_id, None)
                        user_incognito[chat_id] = not user_incognito.get(chat_id, False)
                        if user_incognito[chat_id]:
                            send_msg(chat_id,
                                     "🕶 Режим инкогнито ВКЛЮЧЁН.\nНовые сообщения не сохраняются ни в памяти, ни на диске.",
                                     reply_markup=get_main_keyboard(chat_id))
                        else:
                            send_msg(chat_id,
                                     "👁 Режим инкогнито ВЫКЛЮЧЕН.\nИстория снова сохраняется.",
                                     reply_markup=get_main_keyboard(chat_id))
                    elif text in ("/deleteall", "/delete_all", "🗑 Удалить всё"):
                        user_state[chat_id] = "wait_delete_confirm"
                        confirm_kb = {
                            "keyboard": [
                                [{"text": "✅ Да, удалить всё"}, {"text": "❌ Отмена"}]
                            ],
                            "resize_keyboard": True,
                            "one_time_keyboard": True
                        }
                        send_msg(chat_id,
                                 "⚠️ Удалить ВСЮ историю ЭТОГО чата, настройки и попытаться стереть сообщения?\n"
                                 "Другие чаты в хранилище останутся.",
                                 reply_markup=confirm_kb)
                    elif text in ("/clear", "🧹 Очистить память"):
                        user_memory[chat_id] = []
                        user_state.pop(chat_id, None)
                        send_msg(chat_id, "Память очищена (история этого чата).", reply_markup=get_main_keyboard(chat_id))
                    elif text in ("/mode", "📏 Режим ответа"):
                        user_detail_mode[chat_id] = not user_detail_mode.get(chat_id, False)
                        name = "📖 Подробный" if user_detail_mode[chat_id] else "⚡ Краткий"
                        send_msg(chat_id, f"Режим: **{name}**", parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
                    elif text in ("/setvoice", "🎙 Выбор голоса"):
                        user_state[chat_id] = "wait_voice_choice"
                        voice_kb = {"keyboard": [
                            [{"text": "🇷🇺 Русский диктор"}, {"text": "🐢 Медленный (RU)"}],
                            [{"text": "🇺🇸 Английский (US)"}, {"text": "🇬🇧 Британский (UK)"}],
                            [{"text": "🇯🇵 Японский акцент"}, {"text": "🔙 Назад в меню"}]
                        ], "resize_keyboard": True}
                        send_msg(chat_id, "Выбери голос:", reply_markup=voice_kb)
                    elif text in ("/img", "🎨 Нарисовать картинку"):
                        user_state[chat_id] = "wait_image_prompt"
                        send_msg(chat_id, "🎨 Напиши промпт:", reply_markup=get_main_keyboard(chat_id))
                    elif text == "🔊 Озвучить текст":
                        user_state[chat_id] = "wait_voice_text"
                        send_msg(chat_id, "🔊 Пришли текст:", reply_markup=get_main_keyboard(chat_id))
                    elif text == "📁 Создать файл":
                        user_state[chat_id] = "wait_file_format"
                        file_kb = {"keyboard": [
                            [{"text": "py"}, {"text": "js"}],
                            [{"text": "html"}, {"text": "css"}],
                            [{"text": "txt"}, {"text": "md"}],
                            [{"text": "json"}, {"text": "cpp"}],
                            [{"text": "🔙 Назад в меню"}]
                        ], "resize_keyboard": True}
                        send_msg(chat_id, "📁 Формат файла:", reply_markup=file_kb)
                    elif text.startswith("/img "):
                        user_state.pop(chat_id, None)
                        send_image(chat_id, text[5:].strip())
                    elif text.startswith("/voice "):
                        user_state.pop(chat_id, None)
                        send_voice(chat_id, text[7:].strip())
                    elif user_state.get(chat_id) == "wait_delete_confirm":
                        if text == "✅ Да, удалить всё":
                            delete_all_messages(chat_id)
                            user_memory.pop(chat_id, None)
                            user_voice.pop(chat_id, None)
                            user_detail_mode.pop(chat_id, None)
                            user_incognito.pop(chat_id, None)
                            chat_meta.pop(chat_id, None)
                            user_state.pop(chat_id, None)
                            user_state.pop(f"{chat_id}_prompt", None)
                            user_state.pop(f"{chat_id}_ext", None)
                            send_msg(chat_id,
                                     "🗑 Всё удалено для этого чата: история, настройки, метаданные и последние сообщения.",
                                     reply_markup=get_main_keyboard(chat_id))
                        elif text == "❌ Отмена":
                            user_state.pop(chat_id, None)
                            send_msg(chat_id, "Отмена. Данные сохранены.", reply_markup=get_main_keyboard(chat_id))
                        else:
                            send_msg(chat_id, "Нажми «✅ Да, удалить всё» или «❌ Отмена».")
                    elif user_state.get(chat_id) == "wait_voice_choice":
                        user_state.pop(chat_id, None)
                        if text == "🔙 Назад в меню":
                            send_msg(chat_id, "Ок.", reply_markup=get_main_keyboard(chat_id))
                        else:
                            key = next((k for k, v in VOICE_PROFILES.items() if v["label"] == text), None)
                            if key:
                                user_voice[chat_id] = key
                                send_msg(chat_id, f"Голос: **{text}**", parse_mode="Markdown", reply_markup=get_main_keyboard(chat_id))
                            else:
                                send_msg(chat_id, "Неизвестный голос.", reply_markup=get_main_keyboard(chat_id))
                    elif user_state.get(chat_id) == "wait_image_prompt":
                        user_state[chat_id] = "wait_image_style"
                        user_state[f"{chat_id}_prompt"] = text
                        style_kb = {"keyboard": [[{"text": s}] for s in IMAGE_STYLES] + [[{"text": "🔙 Назад в меню"}]],
                                    "resize_keyboard": True}
                        send_msg(chat_id, "Выбери стиль:", reply_markup=style_kb)
                    elif user_state.get(chat_id) == "wait_image_style":
                        prompt = user_state.pop(f"{chat_id}_prompt", "")
                        user_state.pop(chat_id, None)
                        if text == "🔙 Назад в меню":
                            send_msg(chat_id, "Отмена.", reply_markup=get_main_keyboard(chat_id))
                        elif text in IMAGE_STYLES:
                            send_image(chat_id, prompt, IMAGE_STYLES[text])
                        else:
                            send_msg(chat_id, "Неизвестный стиль.", reply_markup=get_main_keyboard(chat_id))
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
                        requests.post(f"{TG_URL}/sendChatAction", json={"chat_id": chat_id, "action": "typing"})
                        want_voice = "<voice>" in text
                        clean = text.replace("<voice>", "")
                        mode_override = None
                        if "<k>" in clean:
                            mode_override = False
                            clean = clean.replace("<k>", "")
                        elif "<n>" in clean:
                            mode_override = True
                            clean = clean.replace("<n>", "")
                        want_file = None
                        m = re.search(r"<file\s+form=([a-zA-Z0-9]+)>", clean)
                        if m:
                            want_file = m.group(1).lower()
                            clean = re.sub(r"<file\s+form=[a-zA-Z0-9]+>", "", clean)
                        clean = clean.strip()
                        if not clean:
                            if want_voice:
                                clean = "Расскажи что-нибудь интересное."
                            elif want_file:
                                clean = "Напиши что-нибудь полезное."
                            else:
                                send_msg(chat_id, "Пустой запрос.", reply_markup=get_main_keyboard(chat_id))
                                continue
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
                finally:
                    save_storage()
        except Exception as e:
            print(f"[LOOP ERROR] {e}")
            time.sleep(3)

# ========== FLASK ДЛЯ RENDER ==========
app = Flask(__name__)

@app.route("/")
def index():
    return "Syntix bot is running (Groq dynamic models)"

@app.route("/health")
def health():
    return "OK", 200

if __name__ == "__main__":
    bot_thread = threading.Thread(target=run_bot, daemon=True)
    bot_thread.start()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
