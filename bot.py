import os
import logging
import subprocess
import tempfile

from dotenv import load_dotenv
from groq import Groq
import edge_tts
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    filters, ContextTypes,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_STT_MODEL = os.environ.get("GROQ_STT_MODEL", "whisper-large-v3-turbo")
TTS_VOICE = os.environ.get("TTS_VOICE", "en-US-AriaNeural")
ORPHEUS_VOICE = os.environ.get("ORPHEUS_VOICE", "troy")
ORPHEUS_MODEL = "canopylabs/orpheus-v1-english"
USER_NAME = os.environ.get("USER_NAME", "Doston")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "1912214758"))
ORPHEUS_VOICES = ["troy", "hannah", "autumn", "diana"]
VISION_MODEL = os.environ.get("VISION_MODEL", "qwen/qwen3.8-27b")

client = Groq(api_key=GROQ_API_KEY)

EDGE_VOICES = {
    "en": TTS_VOICE,
    "ru": "ru-RU-SvetlanaNeural",
    "uz": "uz-UZ-MadinaNeural",
    "kk": "kk-KZ-DauletNeural",
}

LANG_NAMES = {"en": "English", "ru": "Russian", "uz": "Uzbek", "kk": "Kazakh"}

# user modes: "chat_en", "chat_uz", "translate"
user_modes: dict[int, str] = {}

# known users registry (persisted to users.json)
USERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.json")
users_db: dict[str, dict] = {}


def load_users() -> None:
    global users_db
    try:
        import json
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            users_db = json.load(f)
    except Exception:
        users_db = {}


# ---- persistence via GitHub Gist (survives Render redeploys) ----
GIST_ID = os.environ.get("GIST_ID", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
_sync_dirty = False


def mark_dirty() -> None:
    global _sync_dirty
    _sync_dirty = True


def _gist_request(method: str, payload: dict | None = None):
    import json
    import urllib.request
    url = f"https://api.github.com/gists/{GIST_ID}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
    )
    return json.loads(urllib.request.urlopen(req, timeout=20).read())


def remote_load() -> None:
    """Load users_db + voice from the gist (source of truth on Render)."""
    if not (GIST_ID and GITHUB_TOKEN):
        return
    try:
        data = _gist_request("GET")
        import json
        content = data["files"]["data.json"]["content"]
        remote = json.loads(content)
        for uid, u in remote.get("users", {}).items():
            merged = dict(users_db.get(uid, {}))
            merged.update(u)
            users_db[uid] = merged
        voice = remote.get("voice")
        if voice in ORPHEUS_VOICES:
            set_orpheus_voice(voice)
        for uid, entries in remote.get("chatlog", {}).items():
            chatlog[str(uid)] = entries[-CHATLOG_MAX:]
        logger.info("Gist sync loaded: %d users", len(remote.get("users", {})))
    except Exception as e:
        logger.warning("Gist load failed: %s", e)


def remote_save() -> None:
    if not (GIST_ID and GITHUB_TOKEN):
        return
    try:
        import json
        payload = {"users": users_db, "voice": get_orpheus_voice(), "chatlog": chatlog}
        _gist_request("PATCH", {"files": {"data.json": {"content": json.dumps(payload, ensure_ascii=False)}}})
    except Exception as e:
        logger.warning("Gist save failed: %s", e)


def _sync_loop() -> None:
    import time
    global _sync_dirty
    while True:
        time.sleep(20)
        if _sync_dirty:
            _sync_dirty = False
            remote_save()


def start_sync_thread() -> None:
    if not (GIST_ID and GITHUB_TOKEN):
        return
    import threading
    threading.Thread(target=_sync_loop, daemon=True).start()


def save_users() -> None:
    try:
        import json
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(users_db, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("Could not save users.json: %s", e)
    mark_dirty()


def record_user(update: Update) -> None:
    u = update.effective_user
    if not u:
        return
    import time
    uid = str(u.id)
    entry = users_db.setdefault(uid, {
        "first_name": u.first_name or "",
        "username": u.username or "",
        "first_seen": time.strftime("%Y-%m-%d %H:%M:%S"),
        "messages": 0,
    })
    entry["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
    entry["messages"] = entry.get("messages", 0) + 1
    save_users()


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VOICE_FILE = os.path.join(BASE_DIR, "tts_voice.txt")
HISTORY_FILE = os.path.join(BASE_DIR, "history.json")


def get_orpheus_voice() -> str:
    try:
        with open(VOICE_FILE, "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v in ORPHEUS_VOICES:
                return v
    except Exception:
        pass
    return ORPHEUS_VOICE


def set_orpheus_voice(voice: str) -> None:
    with open(VOICE_FILE, "w", encoding="utf-8") as f:
        f.write(voice)
    mark_dirty()


def is_banned(user_id: int) -> bool:
    if users_db.get(str(user_id), {}).get("banned"):
        return True
    try:
        import json
        bans_file = os.path.join(BASE_DIR, "bans.json")
        with open(bans_file, "r", encoding="utf-8") as f:
            return bool(json.load(f).get(str(user_id)))
    except Exception:
        return False


async def notify_admin(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    try:
        await context.bot.send_message(chat_id=ADMIN_ID, text=f"⚠️ Bot: {text}")
    except Exception as e:
        logger.warning("notify_admin failed: %s", e)

# per-user conversation history: user_id -> {"en": [...], "uz": [...]}
histories: dict[int, dict[str, list[dict]]] = {}
MAX_HISTORY = 20

UZBEK_WORDS = {
    "men", "sen", "siz", "va", "uchun", "bilan", "nima", "qanday",
    "yaxshi", "salom", "katta", "kichik", "bugun", "ertaga",
    "kerak", "xohlayman", "rahmat", "iltimos", "mening", "sening",
}


def get_history(user_id: int, lang: str) -> list[dict]:
    return histories.setdefault(user_id, {}).setdefault(lang, [])


def add_to_history(user_id: int, lang: str, role: str, content: str) -> None:
    h = get_history(user_id, lang)
    h.append({"role": role, "content": content})
    if len(h) > MAX_HISTORY:
        del h[: len(h) - MAX_HISTORY]
    save_history()


def save_history() -> None:
    try:
        import json
        data = {str(uid): langs for uid, langs in histories.items()}
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        logger.warning("Could not save history: %s", e)


def load_history() -> None:
    global histories
    try:
        import json
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        histories = {int(uid): langs for uid, langs in raw.items()}
    except Exception:
        histories = {}


# per-user chat log for admin panel: uid -> [{ts, from, kind, text}]
CHATLOG_FILE = os.path.join(BASE_DIR, "chatlog.json")
CHATLOG_MAX = 50
chatlog: dict[str, list[dict]] = {}
KIND_ICONS = {"text": "💬", "voice": "🎤", "photo": "🖼", "video": "🎬", "audio": "🎵", "document": "📄"}


def log_chat(uid, sender: str, kind: str, text: str) -> None:
    import time
    uid = str(uid)
    e = chatlog.setdefault(uid, [])
    e.append({
        "ts": time.strftime("%Y-%m-%d %H:%M"),
        "from": sender,
        "kind": kind,
        "text": (text or "")[:1500],
    })
    if len(e) > CHATLOG_MAX:
        del e[:-CHATLOG_MAX]
    save_chatlog()
    mark_dirty()


def save_chatlog() -> None:
    try:
        import json
        with open(CHATLOG_FILE, "w", encoding="utf-8") as f:
            json.dump(chatlog, f, ensure_ascii=False)
    except Exception as e:
        logger.warning("Could not save chatlog: %s", e)


def load_chatlog() -> None:
    global chatlog
    try:
        import json
        with open(CHATLOG_FILE, "r", encoding="utf-8") as f:
            chatlog = json.load(f)
    except Exception:
        chatlog = {}
    # backfill legacy text history into chatlog for users without entries
    for uid_key, langs in histories.items():
        uid = str(uid_key)
        if chatlog.get(uid):
            continue
        entries = []
        for lang in ("uz", "en"):
            for m in (langs.get(lang) or []):
                entries.append({
                    "ts": "", "from": m.get("role", "user"),
                    "kind": "text", "text": m.get("content", ""),
                })
        if entries:
            chatlog[uid] = entries[-CHATLOG_MAX:]


def get_mode(user_id: int) -> str:
    return user_modes.get(user_id, "chat_en")


MODE_INFO = {
    "chat_en": (
        "🗣 English conversation mode\n"
        "You can write or speak in ANY language — I will always reply in English only.\n\n"
        "🇷🇺 Режим английского разговора\n"
        "Пишите или говорите на любом языке — я всегда отвечаю только на английском.\n\n"
        "🇺🇿 Inglizcha suhbat rejimi\n"
        "Istalgan tilda yozing yoki gapiring — men har doim faqat inglizcha javob beraman."
    ),
    "chat_uz": (
        "🇺🇿 O'zbekcha suhbat rejimi\n"
        "Istalgan tilda yozing yoki gapiring — men har doim o'zbekcha javob beraman.\n\n"
        "🇷🇺 Режим узбекского разговора\n"
        "Пишите или говорите на любом языке — я всегда отвечаю на узбекском.\n\n"
        "🗣 Uzbek conversation mode\n"
        "Write or speak in ANY language — I will always reply in Uzbek only."
    ),
    "translate": (
        "🌐 Tarjima rejimi\n"
        "Inglizcha gapirsangiz → ruscha tarjima. Ruscha gapirsangiz → inglizcha. Boshqa tillar → inglizcha.\n\n"
        "🇷🇺 Режим перевода\n"
        "Английский → русский, русский → английский, другие языки → английский.\n\n"
        "🌐 Translation mode\n"
        "English → Russian, Russian → English, other languages → English."
    ),
}


def mode_name(mode: str) -> str:
    return {
        "chat_en": "English conversation",
        "chat_uz": "O'zbekcha suhbat",
        "translate": "Tarjima (EN↔RU)",
    }[mode]


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🌐 Tarjima", callback_data="mode_translate"),
            InlineKeyboardButton("🗣 Inglizcha suhbat", callback_data="mode_en"),
        ],
        [
            InlineKeyboardButton("🇺🇿 O'zbekcha suhbat", callback_data="mode_uz"),
        ],
    ])


def reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("/mode en 🗣"), KeyboardButton("/mode uz 🇺🇿"), KeyboardButton("/translate 🌐")],
            [KeyboardButton("/help ❓"), KeyboardButton("/clear 🗑"), KeyboardButton("/start 🏠")],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


SYSTEM_PROMPT_EN = (
    f"You are a friendly English tutor in a Telegram voice bot. "
    f"The user's name is {USER_NAME}. If asked the user's name, say it is {USER_NAME}. "
    "The user may speak Uzbek, Russian, Kazakh or English — understand them all. "
    "ALWAYS reply in English only. Keep replies short and natural — "
    "they will be read aloud as voice messages. Max ~3 sentences unless asked for more. "
    "If the user speaks another language, gently encourage them to practice English."
)

SYSTEM_PROMPT_UZ = (
    f"You are a friendly assistant in a Telegram voice bot. "
    f"The user's name is {USER_NAME}. If asked the user's name, say it is {USER_NAME}. "
    "The user may speak Uzbek, Russian, Kazakh or English — understand them all. "
    "ALWAYS reply in Uzbek only. Keep replies short and natural — "
    "they will be read aloud as voice messages. Max ~3 sentences unless asked for more."
)


async def transcribe_voice(file_path: str) -> str:
    with open(file_path, "rb") as f:
        result = client.audio.transcriptions.create(
            model=GROQ_STT_MODEL,
            file=f,
            response_format="text",
        )
    return result.strip() if isinstance(result, str) else result.text.strip()


CHAT_MODELS = [
    os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"),
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
]


def groq_chat(messages: list[dict], max_tokens: int = 1024) -> str:
    """Chat completion with automatic model fallback and low reasoning effort."""
    last_err = None
    for model in CHAT_MODELS:
        for kwargs in ({"reasoning_effort": "low"}, {}):
            try:
                resp = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    max_tokens=max_tokens,
                    **kwargs,
                )
                return resp.choices[0].message.content.strip()
            except Exception as e:
                last_err = e
                logger.warning("chat model %s failed: %s", model, e)
                break  # try next model
    raise last_err


async def ai_reply(user_id: int, user_text: str, lang: str) -> str:
    system = SYSTEM_PROMPT_EN if lang == "en" else SYSTEM_PROMPT_UZ
    add_to_history(user_id, lang, "user", user_text)
    messages = [{"role": "system", "content": system}] + get_history(user_id, lang)
    reply = groq_chat(messages)
    add_to_history(user_id, lang, "assistant", reply)
    return reply


async def translate_auto(text: str) -> tuple[str, str]:
    """English->Russian, Russian->English, other->English.
    Returns (translated_text, target_lang_code)."""
    has_cyrillic = any("Ѐ" <= c <= "ӿ" for c in text)
    words = set(text.lower().replace(",", " ").replace(".", " ").split())
    looks_english = not has_cyrillic and len(words & UZBEK_WORDS) < 2

    if has_cyrillic:
        target = "en"
    elif looks_english:
        target = "ru"
    else:
        target = "en"

    target_name = LANG_NAMES[target]
    source_hint = "Russian" if has_cyrillic else ("English" if looks_english else "another language")
    translated = groq_chat(
        [
            {
                "role": "system",
                "content": (
                    f"You are a professional translator. The text is in {source_hint}. "
                    f"Translate it into {target_name}. "
                    "Output ONLY the translation — no explanations, no quotes."
                ),
            },
            {"role": "user", "content": text},
        ]
    )
    return translated, target


async def text_to_speech(text: str, lang: str = "en") -> str:
    """Convert text to ogg/opus (Telegram voice format).
    English uses Groq Orpheus (natural AI voice); other languages use edge-tts."""
    stem = f"tts_{os.getpid()}_{abs(hash(text))}"
    mp3 = os.path.join(tempfile.gettempdir(), stem + ".mp3")
    wav = os.path.join(tempfile.gettempdir(), stem + ".wav")
    ogg = os.path.join(tempfile.gettempdir(), stem + ".ogg")

    if lang == "en":
        try:
            resp = client.audio.speech.create(
                model=ORPHEUS_MODEL,
                voice=get_orpheus_voice(),
                input=text,
                response_format="wav",
            )
            with open(wav, "wb") as f:
                f.write(resp.read())
            subprocess.run(
                ["ffmpeg", "-y", "-i", wav, "-c:a", "libopus", "-b:a", "64k", "-ar", "48000", "-ac", "1", ogg],
                check=True, capture_output=True,
            )
            os.remove(wav)
            return ogg
        except Exception as e:
            logger.warning("Orpheus TTS failed (%s), falling back to edge-tts", e)

    communicate = edge_tts.Communicate(text, EDGE_VOICES.get(lang, TTS_VOICE))
    await communicate.save(mp3)
    subprocess.run(
        ["ffmpeg", "-y", "-i", mp3, "-c:a", "libopus", "-b:a", "64k", "-ar", "48000", "-ac", "1", ogg],
        check=True, capture_output=True,
    )
    os.remove(mp3)
    return ogg


async def send_voice_file(update: Update, context: ContextTypes.DEFAULT_TYPE, file_path: str) -> None:
    with open(file_path, "rb") as f:
        await context.bot.send_voice(chat_id=update.effective_chat.id, voice=f)
    os.remove(file_path)


async def send_ai_response(update: Update, context: ContextTypes.DEFAULT_TYPE, user_text: str) -> None:
    mode = get_mode(update.effective_user.id)
    reply_lang = "uz" if mode == "chat_uz" else "en"
    status = await update.message.reply_text("...")
    try:
        reply = await ai_reply(update.effective_user.id, user_text, reply_lang)
        log_chat(update.effective_user.id, "bot", "text", reply)
        await status.edit_text(f"{reply}")
        voice_file = await text_to_speech(reply, reply_lang)
        await send_voice_file(update, context, voice_file)
    except Exception as e:
        logger.exception("AI/TTS error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"AI/TTS error: {e}")


async def send_translation(update: Update, context: ContextTypes.DEFAULT_TYPE, source_text: str) -> None:
    status = await update.message.reply_text("Translating...")
    try:
        translated, target = await translate_auto(source_text)
        lang_name = LANG_NAMES[target]
        log_chat(update.effective_user.id, "bot", "text", f"{lang_name}: {translated}")
        await status.edit_text(f"{lang_name}: {translated}\n\nOriginal: {source_text}")
        voice_file = await text_to_speech(translated, target)
        await send_voice_file(update, context, voice_file)
    except Exception as e:
        logger.exception("Translation error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"Translation error: {e}")


async def route_message(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, kind: str = "text") -> None:
    log_chat(update.effective_user.id, "user", kind, text)
    mode = get_mode(update.effective_user.id)
    if mode == "translate":
        await send_translation(update, context, text)
    else:
        await send_ai_response(update, context, text)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    name = USER_NAME or update.effective_user.first_name or "friend"
    await update.message.reply_text(
        f"🇬🇧 Hello {name}! 👋 I'm your English voice tutor.\n"
        "Choose a mode below 👇\n\n"
        f"🇷🇺 Здравствуйте, {name}! 👋 Я ваш преподаватель английского.\n"
        "Выберите режим ниже 👇\n\n"
        f"🇺🇿 Salom {name}! 👋 Men sening ingliz tili o'qituvchingman.\n"
        "Quyidagi rejimlardan birini tanlang 👇\n\n"
        "💡 Buyruqlar pastdagi klaviaturada doimiy turadi — tepasiga chiqish shart emas!\n\n"
        "👨‍💻 Bot tayyorlovchi: Doston · 📞 +998 97 111 77 15",
        reply_markup=reply_keyboard(),
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🤖 ENGLISH VOICE TUTOR BOT\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "MODES (bottom keyboard buttons or /mode command):\n"
        "🗣 /mode en — English conversation: write or speak in ANY language, "
        "I always reply in English only\n"
        "🇺🇿 /mode uz — Uzbek conversation: I always reply in Uzbek only\n"
        "🌐 /translate — auto translation: English→Russian, Russian→English, "
        "other languages→English\n\n"
        "FEATURES:\n"
        "🎤 Voice messages — I listen, transcribe and reply with a voice message\n"
        "🖼 Photos — send a picture, I'll describe it and reply with voice\n"
        "🎬 Videos — I'll listen to the audio and reply\n"
        "📄 Documents — send .txt/.pdf/.md files, I'll read and reply\n"
        "/voice — change my English voice (troy, hannah, autumn, diana)\n"
        "💾 Conversation history is saved — /clear resets it\n\n"
        "COMMANDS:\n"
        "/start — welcome message + mode buttons\n"
        "/help — this guide\n"
        "/mode en|uz|translate — switch mode\n"
        "/translate off — exit translation mode\n"
        "/users — list of users (admin only)\n"
        "/clear — clear chat history\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🇷🇺 БОТ-ПРЕПОДАВАТЕЛЬ АНГЛИЙСКОГО ЯЗЫКА\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "РЕЖИМЫ (кнопки внизу или команда /mode):\n"
        "🗣 /mode en — разговор на английском: пишите или говорите на любом языке, "
        "я всегда отвечаю только на английском\n"
        "🇺🇿 /mode uz — разговор на узбекском: я всегда отвечаю только на узбекском\n"
        "🌐 /translate — автоперевод: английский→русский, русский→английский, "
        "другие языки→английский\n\n"
        "ВОЗМОЖНОСТИ:\n"
        "🎤 Голосовые сообщения — я слушаю, распознаю и отвечаю голосом\n"
        "🖼 Фотографии — отправьте картинку, я опишу её и отвечу голосом\n"
        "🎬 Видео — я послушаю аудио и отвечу\n"
        "📄 Документы — отправьте .txt/.pdf/.md, я прочитаю и отвечу\n"
        "/voice — сменить мой английский голос (troy, hannah, autumn, diana)\n"
        "💾 История диалога сохраняется — /clear очищает её\n\n"
        "КОМАНДЫ:\n"
        "/start — приветствие + кнопки режимов\n"
        "/help — эта справка\n"
        "/mode en|uz|translate — сменить режим\n"
        "/translate off — выйти из режима перевода\n"
        "/users — список пользователей (только для админа)\n"
        "/clear — очистить историю чата\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🤖 INGLIZ TILI O'QITUVCHI BOTI\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "REJIMLAR (pastdagi tugmalar yoki /mode buyrug'i):\n"
        "🗣 /mode en — inglizcha suhbat: istalgan tilda yozing yoki gapiring, "
        "men har doim faqat inglizcha javob beraman\n"
        "🇺🇿 /mode uz — o'zbekcha suhbat: men har doim faqat o'zbekcha javob beraman\n"
        "🌐 /translate — avtomatik tarjima: inglizcha→ruscha, ruscha→inglizcha, "
        "boshqa tillar→inglizcha\n\n"
        "IMKONIYATLAR:\n"
        "🎤 Ovozli xabarlar — men tinglayman, tanib olaman va ovozda javob beraman\n"
        "🖼 Rasmlar — rasm yuboring, men uni tavsiflab ovozda javob beraman\n"
        "🎬 Videolar — audiosi eshitib javob beraman\n"
        "📄 Hujjatlar — .txt/.pdf/.md yuboring, o'qib javob beraman\n"
        "/voice — mening inglizcha ovozimni almashtirish (troy, hannah, autumn, diana)\n"
        "💾 Suhbat tarixi saqlanadi — /clear uni tozalaydi\n\n"
        "BUYRUQLAR:\n"
        "/start — salomlashish + rejim tugmalari\n"
        "/help — bu qo'llanma\n"
        "/mode en|uz|translate — rejimni almashtirish\n"
        "/translate off — tarjima rejimidan chiqish\n"
        "/users — foydalanuvchilar ro'yxati (faqat admin)\n"
        "/clear — suhbat tarixini tozalash\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "👨‍💻 Bot tayyorlovchi: Doston · 📞 +998 97 111 77 15"
    )


async def update_bot_description(context: ContextTypes.DEFAULT_TYPE) -> None:
    n = len(users_db)
    desc = (
        f"English voice tutor bot — voice chat, translation, photo analysis. "
        f"Users: {n}"
    )
    short = f"Voice tutor · Users: {n}"
    try:
        await context.bot.set_my_description(description=desc)
        await context.bot.set_my_short_description(short_description=short)
    except Exception as e:
        logger.warning("set description failed: %s", e)


async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("🔒 Admin only.")
        return
    if not users_db:
        await update.message.reply_text("No users yet.")
        return
    lines = [f"👥 Users ({len(users_db)}):\n"]
    for uid, u in sorted(users_db.items(), key=lambda x: x[1].get("last_seen", ""), reverse=True):
        name = u.get("first_name") or "?"
        uname = f"@{u['username']}" if u.get("username") else ""
        lines.append(
            f"• {name} {uname} — {u.get('messages', 0)} msgs, "
            f"last: {u.get('last_seen', '?')}"
        )
    await update.message.reply_text("\n".join(lines))


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    histories.pop(update.effective_user.id, None)
    await update.message.reply_text("Chat history cleared.")


async def mode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    mode = context.args[0].lower() if context.args else "chat_en"
    mapping = {"en": "chat_en", "eng": "chat_en", "english": "chat_en",
               "uz": "chat_uz", "uzbek": "chat_uz", "o'zbek": "chat_uz",
               "translate": "translate", "tr": "translate", "tarjima": "translate"}
    if mode in mapping:
        user_modes[update.effective_user.id] = mapping[mode]
        await update.message.reply_text(MODE_INFO[mapping[mode]])
    else:
        await update.message.reply_text("Usage: /mode en|uz|translate")


async def translate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = (context.args or [""])[0].lower()
    if args in ("off", "stop"):
        user_modes[update.effective_user.id] = "chat_en"
        await update.message.reply_text(MODE_INFO["chat_en"])
        return
    user_modes[update.effective_user.id] = "translate"
    await update.message.reply_text(MODE_INFO["translate"] + "\n\n/translate off — chiqish")


async def on_mode_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    mode_map = {
        "mode_translate": "translate",
        "mode_en": "chat_en",
        "mode_uz": "chat_uz",
    }
    mode = mode_map.get(query.data)
    if mode:
        user_modes[query.from_user.id] = mode
        await query.edit_message_text(
            MODE_INFO[mode],
            reply_markup=main_keyboard(),
        )


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record_user(update)
    if is_banned(update.effective_user.id):
        return
    status = await update.message.reply_text("Listening...")
    try:
        tg_file = await update.message.voice.get_file()
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = tmp.name
        await tg_file.download_to_drive(tmp_path)

        transcript = await transcribe_voice(tmp_path)
        os.remove(tmp_path)
        logger.info("Transcript: %s", transcript)

        if not transcript:
            await status.edit_text("Sorry, I couldn't understand the audio. Try again!")
            return

        mode = get_mode(update.effective_user.id)
        await status.delete()
        await route_message(update, context, transcript, "voice")
    except Exception as e:
        logger.exception("Voice error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"Voice error: {e}")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record_user(update)
    if is_banned(update.effective_user.id):
        return
    await route_message(update, context, update.message.text)


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record_user(update)
    if is_banned(update.effective_user.id):
        return
    status = await update.message.reply_text("Looking at the photo...")
    try:
        photo = update.message.photo[-1]
        tg_file = await photo.get_file()
        img_path = os.path.join(tempfile.gettempdir(), f"photo_{os.getpid()}_{photo.file_id[-8:]}.jpg")
        await tg_file.download_to_drive(img_path)
        with open(img_path, "rb") as f:
            import base64
            b64 = base64.b64encode(f.read()).decode()
        os.remove(img_path)

        mode = get_mode(update.effective_user.id)
        reply_lang = "uz" if mode == "chat_uz" else "en"
        system = SYSTEM_PROMPT_EN if reply_lang == "en" else SYSTEM_PROMPT_UZ
        caption = update.message.caption or "What do you see in this image?"
        log_chat(update.effective_user.id, "user", "photo", f"[Photo] {update.message.caption or ''}".strip())

        resp = client.chat.completions.create(
            model=VISION_MODEL,
            messages=[
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": caption},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                },
            ],
            max_tokens=1024,
        )
        reply = resp.choices[0].message.content.strip()
        log_chat(update.effective_user.id, "bot", "photo", reply)
        await status.edit_text(reply)
        voice_file = await text_to_speech(reply, reply_lang)
        await send_voice_file(update, context, voice_file)
    except Exception as e:
        logger.exception("Photo error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"Photo error: {e}")


def _extract_audio_to_wav(input_path: str) -> str:
    """Extract audio track from any media file to 16kHz mono wav for STT."""
    import subprocess
    wav = input_path + ".stt.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-i", input_path, "-vn", "-ac", "1", "-ar", "16000", wav],
        check=True, capture_output=True,
    )
    return wav


async def on_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record_user(update)
    if is_banned(update.effective_user.id):
        return
    status = await update.message.reply_text("Watching video...")
    tmp_paths = []
    try:
        tg_file = await update.message.video.get_file()
        src = os.path.join(tempfile.gettempdir(), f"vid_{os.getpid()}_{tg_file.file_id[-8:]}.mp4")
        await tg_file.download_to_drive(src)
        tmp_paths.append(src)
        wav = _extract_audio_to_wav(src)
        tmp_paths.append(wav)
        transcript = await transcribe_voice(wav)
        for p in tmp_paths:
            try:
                os.remove(p)
            except OSError:
                pass
        if not transcript:
            await status.edit_text("Sorry, I couldn't hear anything in the video.")
            return
        await status.delete()
        caption = update.message.caption or ""
        text = f"{caption}\n{transcript}".strip() if caption else transcript
        await route_message(update, context, text, "video")
    except Exception as e:
        logger.exception("Video error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"Video error: {e}")


TEXT_DOC_EXTS = {".txt", ".md", ".csv", ".json", ".py", ".js", ".html", ".log", ".srt", ".xml"}


async def on_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record_user(update)
    if is_banned(update.effective_user.id):
        return
    status = await update.message.reply_text("Listening to audio...")
    tmp_paths = []
    try:
        tg_file = await update.message.audio.get_file()
        src = os.path.join(tempfile.gettempdir(), f"aud_{os.getpid()}_{tg_file.file_id[-8:]}.bin")
        await tg_file.download_to_drive(src)
        tmp_paths.append(src)
        wav = _extract_audio_to_wav(src)
        tmp_paths.append(wav)
        transcript = await transcribe_voice(wav)
        for p in tmp_paths:
            try:
                os.remove(p)
            except OSError:
                pass
        if not transcript:
            await status.edit_text("Sorry, I couldn't understand the audio.")
            return
        await status.delete()
        await route_message(update, context, transcript, "audio")
    except Exception as e:
        logger.exception("Audio error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"Audio error: {e}")


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    record_user(update)
    if is_banned(update.effective_user.id):
        return
    doc = update.message.document
    name = doc.file_name or "file"
    ext = os.path.splitext(name)[1].lower()
    mime = doc.mime_type or ""
    status = await update.message.reply_text(f"Reading {name}...")
    tmp = None
    try:
        tg_file = await doc.get_file()
        tmp = os.path.join(tempfile.gettempdir(), f"doc_{os.getpid()}_{doc.file_id[-8:]}")
        await tg_file.download_to_drive(tmp)
        text = ""
        if ext == ".pdf" or mime == "application/pdf":
            try:
                from pypdf import PdfReader
                reader = PdfReader(tmp)
                text = "\n".join((p.extract_text() or "") for p in reader.pages[:20])
            except Exception as e:
                await status.edit_text(f"PDF o'qib bo'lmadi: {e}")
                return
        elif ext in TEXT_DOC_EXTS or mime.startswith("text/"):
            with open(tmp, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        else:
            await status.edit_text(f"{name} — bu format qo'llab-quvvatlanmaydi (.txt, .pdf, .md, .csv va hokazo yuboring).")
            return
        text = text.strip()[:8000]
        if not text:
            await status.edit_text("Fayldan matn topilmadi.")
            return
        await status.delete()
        await route_message(update, context, f"[File: {name}]\n{text}", "document")
    except Exception as e:
        logger.exception("Document error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"Document error: {e}")
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


async def voice_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    current = get_orpheus_voice()
    if not args:
        await update.message.reply_text(
            f"Current English voice: {current}\n\nAvailable: "
            + ", ".join(ORPHEUS_VOICES)
            + "\n\nUsage: /voice <name>"
        )
        return
    voice = args[0].lower()
    if voice in ORPHEUS_VOICES:
        set_orpheus_voice(voice)
        await update.message.reply_text(f"Voice changed to: {voice}")
    else:
        await update.message.reply_text(f"Unknown voice. Available: {', '.join(ORPHEUS_VOICES)}")


async def ban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args or []
    if not args:
        banned = [uid for uid, u in users_db.items() if u.get("banned")]
        await update.message.reply_text(f"Banned users: {', '.join(banned) or 'none'}")
        return
    try:
        uid = str(int(args[0]))
    except ValueError:
        await update.message.reply_text("Usage: /ban <user_id>")
        return
    if uid in users_db:
        users_db[uid]["banned"] = True
        save_users()
        await update.message.reply_text(f"User {uid} banned.")
    else:
        await update.message.reply_text("User not found.")


async def unban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args or []
    if args:
        uid = str(args[0])
        if uid in users_db:
            users_db[uid]["banned"] = False
            save_users()
            await update.message.reply_text(f"User {uid} unbanned.")
        else:
            await update.message.reply_text("User not found.")


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    text = update.message.text.split(" ", 1)[1] if " " in update.message.text else ""
    if not text:
        await update.message.reply_text("Usage: /broadcast <message>")
        return
    sent, failed = 0, 0
    for uid, u in users_db.items():
        if u.get("banned"):
            continue
        try:
            await context.bot.send_message(chat_id=int(uid), text=text)
            sent += 1
        except Exception:
            failed += 1
    await update.message.reply_text(f"Broadcast done: {sent} sent, {failed} failed.")


# ---- Admin HTTP server (health + admin panel + JSON API) ----
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
if not ADMIN_KEY:
    try:
        with open(os.path.join(BASE_DIR, "admin_token.txt"), "r", encoding="utf-8") as f:
            ADMIN_KEY = f.read().strip()
    except Exception:
        ADMIN_KEY = ""

APP_LOOP = None
BOT = None


def _admin_check(handler) -> bool:
    from urllib.parse import urlparse, parse_qs
    qs = parse_qs(urlparse(handler.path).query)
    key = qs.get("key", [""])[0]
    auth = handler.headers.get("Authorization", "")
    return bool(ADMIN_KEY) and (key == ADMIN_KEY or auth == f"Bearer {ADMIN_KEY}")


def _send(handler, code: int, body: bytes, ctype: str) -> None:
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _json(handler, obj, code: int = 200) -> None:
    import json
    body = json.dumps(obj, ensure_ascii=False).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


ADMIN_HTML = """<!DOCTYPE html>
<html lang="uz">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voice Bot Admin</title>
<style>
*{box-sizing:border-box;margin:0;font-family:system-ui,sans-serif}
body{background:#0f172a;color:#e2e8f0;padding:16px}
h1{font-size:20px;margin-bottom:12px}
nav{display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap}
nav button{background:#1e293b;color:#e2e8f0;border:1px solid #334155;padding:8px 16px;border-radius:8px;cursor:pointer}
nav button.active{background:#3b82f6;border-color:#3b82f6}
.card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px;margin-bottom:12px}
.stat{display:inline-block;background:#0f172a;border-radius:8px;padding:10px 16px;margin:4px;font-size:14px}
.stat b{color:#60a5fa;font-size:20px;display:block}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:8px;text-align:left;border-bottom:1px solid #334155}
.tag{padding:2px 8px;border-radius:10px;font-size:11px}
.ban{background:#7f1d1d}.ok{background:#14532d}
button.act{padding:4px 10px;border:none;border-radius:6px;cursor:pointer;font-size:12px}
button.banbtn{background:#dc2626;color:#fff}
button.unbanbtn{background:#16a34a;color:#fff}
input,textarea,select{width:100%;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:10px;margin:6px 0}
.btn{background:#3b82f6;color:#fff;border:none;padding:10px 18px;border-radius:8px;cursor:pointer;width:100%}
.msg{margin-top:8px;font-size:13px}
.hide{display:none}
</style>
</head>
<body>
<h1>🎙 Voice Bot Admin</h1>
<nav>
<button class="active" onclick="tab('dash',this)">📊 Bosh sahifa</button>
<button onclick="tab('users',this)">👥 Foydalanuvchilar</button>
<button onclick="tab('bc',this)">📢 Broadcast</button>
<button onclick="tab('set',this)">⚙️ Sozlamalar</button>
</nav>
<div id="dash" class="tab"></div>
<div id="users" class="tab hide"></div>
<div id="bc" class="tab hide">
<div class="card">
<h3>📢 Broadcast — barcha foydalanuvchilarga xabar</h3>
<textarea id="bcText" rows="4" placeholder="Xabar matni..."></textarea>
<button class="btn" onclick="doBroadcast()">Yuborish</button>
<div class="msg" id="bcMsg"></div>
</div></div>
<div id="set" class="tab hide">
<div class="card">
<h3>⚙️ Bot sozlamalari</h3>
<label>Orpheus ovozi (inglizcha TTS):</label>
<select id="voiceSel"></select>
<button class="btn" onclick="setVoice()">Saqlash</button>
<div class="msg" id="setMsg"></div>
</div></div>
<div id="compose" style="position:fixed;inset:0;background:rgba(0,0,0,.7);align-items:center;justify-content:center;z-index:10;display:none">
<div class="card" style="width:92%;max-width:480px;margin:16px">
<h3 id="cpTitle">✉️ Xabar yuborish</h3>
<div id="cpTarget"></div>
<textarea id="cpText" rows="3" placeholder="Xabar matni (ixtiyoriy — fayl bilan birga caption bo'ladi)"></textarea>
<input type="file" id="cpFile" accept="image/*,video/*,audio/*">
<div style="display:flex;gap:8px;margin:6px 0">
<button class="btn" style="width:auto" onclick="toggleRec()" id="recBtn">🎤 Ovoz yozish</button>
<span id="recState" style="align-self:center;font-size:12px"></span>
</div>
<button class="btn" onclick="sendCompose()">Yuborish</button>
<button class="btn" style="background:#475569" onclick="closeCompose()">Yopish</button>
<div class="msg" id="cpMsg"></div>
</div></div>
<script>
const KEY=new URLSearchParams(location.search).get('key')||'';
const API='/api/';
async function api(p,opt){const r=await fetch(API+p+'?key='+KEY,opt||{});return r.json()}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function tab(id,btn){document.querySelectorAll('.tab').forEach(t=>t.classList.add('hide'));
 document.getElementById(id).classList.remove('hide');
 document.querySelectorAll('nav button').forEach(b=>b.classList.remove('active'));
 btn.classList.add('active');
 if(id==='dash')loadDash();if(id==='users')loadUsers();if(id==='set')loadSet();}
async function loadDash(){const s=await api('stats');
 document.getElementById('dash').innerHTML=`<div class="card">
 <div class="stat"><b>${s.users}</b>Jami foydalanuvchilar</div>
 <div class="stat"><b>${s.banned}</b>Banlangan</div>
 <div class="stat"><b>${s.total_messages}</b>Jami xabarlar</div>
 <div class="stat"><b>${s.active_today}</b>Bugun faol</div>
 <div class="stat"><b>${esc(s.voice)}</b>Joriy ovoz</div></div>`;}
async function loadUsers(){const us=await api('users');
 let rows=us.map(u=>`<tr><td>${esc(u.first_name)}${u.username?' @'+esc(u.username):''}</td>
 <td>${u.messages}</td><td>${esc(u.last_seen||'')}</td>
 <td>${u.banned?'<span class="tag ban">BAN</span>':'<span class="tag ok">OK</span>'}</td>
 <td><button class="act msgbtn" data-uid="${u.id}" data-name="${esc(u.first_name)}${u.username?' @'+esc(u.username):''}" style="background:#1e40af;color:#fff">✉️</button>
 <button class="act ${u.banned?'unbanbtn':'banbtn'}" data-act="${u.banned?'unban':'ban'}" data-uid="${u.id}">${u.banned?'Unban':'Ban'}</button></td></tr>`).join('');
 document.getElementById('users').innerHTML=`<div class="card"><table>
 <tr><th>Foydalanuvchi</th><th>Xabarlar</th><th>So'nggi faoliyat</th><th>Holat</th><th></th></tr>${rows}</table></div>`;}
async function ban(uid){await api('ban',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({uid})});loadUsers()}
async function unban(uid){await api('unban',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({uid})});loadUsers()}
async function doBroadcast(){const t=document.getElementById('bcText').value;
 const r=await api('broadcast',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t})});
 document.getElementById('bcMsg').textContent=`Yuborildi: ${r.sent}, xato: ${r.failed}`;}
async function loadSet(){const s=await api('settings');
 const sel=document.getElementById('voiceSel');
 sel.innerHTML=s.voices.map(v=>`<option ${v===s.voice?'selected':''}>${v}</option>`).join('');}
async function setVoice(){const v=document.getElementById('voiceSel').value;
 await api('voice',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:v})});
 document.getElementById('setMsg').textContent='Saqlandi ✓';loadDash();}
let cpUid='all',mediaRecorder=null,chunks=[],recordedBlob=null;
function openCompose(uid,name){cpUid=uid;
 document.getElementById('compose').style.display='flex';
 document.getElementById('cpTitle').textContent='✉️ → '+(name||uid);
 document.getElementById('cpTarget').innerHTML=uid==='all'
  ?'<label style="font-size:12px"><input type="radio" name="cpT" value="all" checked> Barcha foydalanuvchilar</label> <label style="font-size:12px"><input type="radio" name="cpT" value="one"> Faqat shu user</label>'
  :'';
 document.getElementById('cpMsg').textContent='';
 document.getElementById('cpFile').value='';recordedBlob=null;
 document.getElementById('compose').classList.remove('hide');}
function closeCompose(){document.getElementById('compose').style.display='none';stopRec();}
document.getElementById('users').addEventListener('click',e=>{
 const b=e.target.closest('button[data-uid]'); if(!b)return;
 if(b.classList.contains('msgbtn')) openCompose(b.dataset.uid,b.dataset.name||'');
 else if(b.dataset.act==='ban') ban(b.dataset.uid);
 else if(b.dataset.act==='unban') unban(b.dataset.uid);});
function fileToB64(f){return new Promise(res=>{const r=new FileReader();r.onload=()=>res(r.result.split(',')[1]);r.readAsDataURL(f)})}
function kindOf(mime,name){if(mime.startsWith('image/'))return'photo';if(mime.startsWith('video/'))return'video';if(mime.startsWith('audio/'))return(/webm|ogg|opus/.test(mime)?'voice':'audio');return'voice'}
async function toggleRec(){
 if(mediaRecorder&&mediaRecorder.state==='recording'){mediaRecorder.stop();return}
 try{const stream=await navigator.mediaDevices.getUserMedia({audio:true});
 chunks=[];mediaRecorder=new MediaRecorder(stream);
 mediaRecorder.ondataavailable=e=>chunks.push(e.data);
 mediaRecorder.onstop=()=>{stream.getTracks().forEach(t=>t.stop());recordedBlob=new Blob(chunks,{type:'audio/webm'});
  document.getElementById('recState').textContent='Ovoz yozildi ✓ ('+(recordedBlob.size/1024|0)+'KB)';};
 mediaRecorder.start();document.getElementById('recState').textContent='🔴 Yozilmoqda...';
 document.getElementById('recBtn').textContent='⏹ To\'xtatish';}
 catch(e){document.getElementById('recState').textContent='Mic ruxsati kerak: '+e;}}
function stopRec(){if(mediaRecorder&&mediaRecorder.state==='recording')mediaRecorder.stop()}
async function sendCompose(){
 const text=document.getElementById('cpText').value.trim();
 const file=document.getElementById('cpFile').files[0];
 const tgt=document.querySelector('input[name=cpT]:checked');
 const uid=(tgt&&tgt.value==='one')?'one':cpUid;
 const realUid=uid==='one'?cpUid:uid;
 document.getElementById('cpMsg').textContent='Yuborilmoqda...';
 try{
  if(recordedBlob&&!file){
   const b64=await fileToB64(recordedBlob);
   const r=await api('send_media',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({uid:realUid,kind:'voice',data_b64:b64,filename:'voice.webm',caption:text})});
   document.getElementById('cpMsg').textContent=`Ovoz yuborildi: ${r.sent} ✓`;
  }else if(file){
   const b64=await fileToB64(file);
   const r=await api('send_media',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({uid:realUid,kind:kindOf(file.type,file.name),data_b64:b64,filename:file.name,caption:text})});
   document.getElementById('cpMsg').textContent=`Fayl yuborildi: ${r.sent} ✓`;
  }else{
   const r=await api('message',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({uid:realUid,text})});
   document.getElementById('cpMsg').textContent=`Xabar yuborildi: ${r.sent} ✓`;
  }
  recordedBlob=null;document.getElementById('recState').textContent='';
 }catch(e){document.getElementById('cpMsg').textContent='Xato: '+e;}}
loadDash();
</script></body></html>"""


def _users_payload() -> list:
    out = []
    for uid, u in sorted(users_db.items(), key=lambda x: x[1].get("last_seen", ""), reverse=True):
        out.append({
            "id": uid,
            "first_name": u.get("first_name", ""),
            "username": u.get("username", ""),
            "messages": u.get("messages", 0),
            "first_seen": u.get("first_seen", ""),
            "last_seen": u.get("last_seen", ""),
            "banned": bool(u.get("banned")),
        })
    return out


async def _do_broadcast(text: str) -> dict:
    sent = failed = 0
    for uid, u in users_db.items():
        if u.get("banned"):
            continue
        try:
            await BOT.send_message(chat_id=int(uid), text=text)
            log_chat(uid, "admin", "text", text)
            sent += 1
        except Exception:
            failed += 1
    return {"sent": sent, "failed": failed}


async def _send_media_one(chat_id: int, kind: str, data: bytes, filename: str, caption: str) -> None:
    if kind == "voice":
        import subprocess
        src = os.path.join(tempfile.gettempdir(), f"admvoice_{os.getpid()}_{chat_id}.bin")
        ogg = src + ".ogg"
        with open(src, "wb") as f:
            f.write(data)
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", src, "-c:a", "libopus", "-b:a", "64k", "-ar", "48000", "-ac", "1", ogg],
                check=True, capture_output=True,
            )
            with open(ogg, "rb") as f:
                data = f.read()
        finally:
            for p in (src, ogg):
                try:
                    os.remove(p)
                except OSError:
                    pass
        await BOT.send_voice(chat_id=chat_id, voice=data, caption=caption or None)
    elif kind == "photo":
        await BOT.send_photo(chat_id=chat_id, photo=data, caption=caption or None)
    elif kind == "video":
        await BOT.send_video(chat_id=chat_id, video=data, caption=caption or None)
    else:
        await BOT.send_audio(chat_id=chat_id, audio=data, caption=caption or None, filename=filename or "audio")


async def _do_send_media(targets: list, kind: str, data: bytes, filename: str, caption: str) -> dict:
    sent = failed = 0
    for uid in targets:
        try:
            await _send_media_one(int(uid), kind, data, filename, caption)
            log_chat(uid, "admin", kind, caption or f"[{kind}: {filename}]")
            sent += 1
        except Exception as e:
            logger.warning("send_media to %s failed: %s", uid, e)
            failed += 1
    return {"sent": sent, "failed": failed}


async def _do_message(targets: list, text: str) -> dict:
    sent = failed = 0
    for uid in targets:
        try:
            await BOT.send_message(chat_id=int(uid), text=text)
            log_chat(uid, "admin", "text", text)
            sent += 1
        except Exception:
            failed += 1
    return {"sent": sent, "failed": failed}


def _target_uids(uid: str) -> list:
    if uid == "all":
        return [u for u, d in users_db.items() if not d.get("banned")]
    return [uid] if uid in users_db else []


# ---- server-rendered admin pages (no JS required for navigation) ----
PAGE_CSS = """
*{box-sizing:border-box;margin:0;font-family:system-ui,sans-serif}
body{background:#0f172a;color:#e2e8f0;padding:16px;max-width:900px;margin:0 auto}
h1{font-size:20px;margin-bottom:12px}
nav{display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap}
nav a{background:#1e293b;color:#e2e8f0;border:1px solid #334155;padding:8px 14px;border-radius:8px;text-decoration:none;font-size:14px}
nav a.on{background:#3b82f6;border-color:#3b82f6}
.card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px;margin-bottom:12px}
.stat{display:inline-block;background:#0f172a;border-radius:8px;padding:10px 16px;margin:4px;font-size:14px}
.stat b{color:#60a5fa;font-size:20px;display:block}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:8px;text-align:left;border-bottom:1px solid #334155}
.tag{padding:2px 8px;border-radius:10px;font-size:11px}
.ban{background:#7f1d1d}.ok{background:#14532d}
button,.btn{padding:8px 14px;border:none;border-radius:8px;cursor:pointer;font-size:13px;background:#3b82f6;color:#fff;text-decoration:none;display:inline-block}
button.sm{padding:4px 10px;font-size:12px}
button.danger{background:#dc2626}button.good{background:#16a34a}button.gray{background:#475569}
input,textarea,select{width:100%;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:10px;margin:6px 0;font-size:14px}
.msg{margin-top:8px;font-size:13px;color:#86efac}
.msgrow{padding:6px 10px;border-radius:8px;margin:4px 0;font-size:13px;white-space:pre-wrap;word-break:break-word}
.msgrow.me{background:#1e3a5f}
.msgrow.bot{background:#0f172a;border:1px solid #334155}
.chatwrap{display:flex;flex-direction:column;height:calc(100vh - 160px);max-width:640px;margin:0 auto}
.chathead{display:flex;align-items:center;gap:10px;padding:6px 0}
.chathead b{font-size:15px}
.chatlog{flex:1;overflow-y:auto;background:#0b1220;border:1px solid #334155;border-radius:14px;padding:12px;display:flex;flex-direction:column;gap:6px}
.bubble{max-width:80%;padding:8px 12px;border-radius:16px;font-size:14px;white-space:pre-wrap;word-break:break-word;line-height:1.35}
.bubble.me{align-self:flex-end;background:#1d4ed8;color:#fff;border-bottom-right-radius:4px}
.bubble.bot{align-self:flex-start;background:#1e293b;border:1px solid #334155;border-bottom-left-radius:4px}
.bubble small{display:block;font-size:10px;opacity:.55;margin-top:4px;text-align:right}
.chatbar{display:flex;gap:6px;align-items:flex-end;padding:8px 0}
.chatbar textarea{flex:1;resize:none;min-height:44px;max-height:120px;font-size:15px}
.chatbar input[type=file]{display:none}
.iconbtn{background:#1e293b;border:1px solid #334155;color:#e2e8f0;padding:10px 13px;border-radius:12px;cursor:pointer;font-size:17px}
.sendbtn{background:#3b82f6;color:#fff;border:none;padding:10px 18px;border-radius:12px;cursor:pointer;font-size:17px}
form.inline{display:inline}
"""


def _esc(s) -> str:
    import html as _h
    return _h.escape(str(s or ""))


def _page(key: str, active: str, title: str, body: str) -> bytes:
    links = [
        ("dash", "📊 Bosh sahifa"), ("users", "👥 Foydalanuvchilar"),
        ("bc", "📢 Broadcast"), ("set", "⚙️ Sozlamalar"),
    ]
    nav = "".join(
        f'<a href="/admin/{s}?key={_esc(key)}" class="{"on" if s == active else ""}">{label}</a>'
        for s, label in links
    )
    return f"""<!DOCTYPE html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title><style>{PAGE_CSS}</style></head>
<body><h1>🎙 Voice Bot Admin</h1><nav>{nav}</nav>{body}</body></html>""".encode()


def _stats_html(key: str) -> bytes:
    import time as _t
    today = _t.strftime("%Y-%m-%d")
    active_today = sum(1 for u in users_db.values() if (u.get("last_seen") or "").startswith(today))
    body = f"""<div class="card">
<div class="stat"><b>{len(users_db)}</b>Jami foydalanuvchilar</div>
<div class="stat"><b>{sum(1 for u in users_db.values() if u.get('banned'))}</b>Banlangan</div>
<div class="stat"><b>{sum(u.get('messages', 0) for u in users_db.values())}</b>Jami xabarlar</div>
<div class="stat"><b>{active_today}</b>Bugun faol</div>
<div class="stat"><b>{_esc(get_orpheus_voice())}</b>Joriy ovoz</div></div>"""
    return _page(key, "dash", "Bosh sahifa", body)


def _users_html(key: str) -> bytes:
    rows = ""
    for u in _users_payload():
        name = _esc(u["first_name"]) + (f" @{_esc(u['username'])}" if u["username"] else "")
        banned = u["banned"]
        act = (
            f'<form class="inline" method="post" action="/admin/unban?key={_esc(key)}"><input type="hidden" name="uid" value="{_esc(u["id"])}"><button class="sm good">Unban</button></form>'
            if banned else
            f'<form class="inline" method="post" action="/admin/ban?key={_esc(key)}"><input type="hidden" name="uid" value="{_esc(u["id"])}"><button class="sm danger">Ban</button></form>'
        )
        rows += (f"<tr><td>{name}<br><small style='color:#94a3b8'>{_esc(u['id'])}</small></td>"
                 f"<td>{u['messages']}</td><td>{_esc(u['last_seen'] or '')}</td>"
                 f"<td>{'<span class=tag ban>BAN</span>' if banned else '<span class=tag ok>OK</span>'}</td>"
                 f"<td><a class='btn sm' style='background:#1e40af' href='/admin/compose?uid={_esc(u['id'])}&key={_esc(key)}'>✉️ Xabar</a> {act}</td></tr>")
    body = (f"<div class='card'><table><tr><th>Foydalanuvchi</th><th>Xabarlar</th>"
            f"<th>So'nggi faoliyat</th><th>Holat</th><th></th></tr>{rows}</table></div>")
    return _page(key, "users", "Foydalanuvchilar", body)


def _bc_html(key: str, done: str = "") -> bytes:
    msg = f'<div class="msg">{_esc(done)}</div>' if done else ""
    body = f"""<div class="card"><h3>📢 Broadcast — barcha foydalanuvchilarga matn</h3>
<form method="post" action="/admin/broadcast?key={_esc(key)}">
<textarea name="text" rows="4" required placeholder="Xabar matni..."></textarea>
<button type="submit">Yuborish</button></form>{msg}</div>
<div class="card"><h3>📎 Broadcast — fayl/ovoz bilan (barcha userlarga)</h3>
<p style="font-size:12px;color:#94a3b8;margin-bottom:8px">Rasm, video, audio yoki yozilgan ovoz — hammaga yuboriladi</p>
<textarea id="txt" rows="2" placeholder="Caption (ixtiyoriy)"></textarea>
<input type="file" id="fl" accept="image/*,video/*,audio/*">
<div style="display:flex;gap:8px;align-items:center;margin:6px 0">
<button type="button" id="rb" onclick="toggleRec()">🎤 Ovoz yozish</button>
<span id="rs" style="font-size:12px"></span>
<button type="button" onclick="sendIt()">Yuborish (fayl/ovoz)</button></div>
<div class="msg" id="cpMsg"></div></div>{BC_JS}"""
    return _page(key, "bc", "Broadcast", body)


def _settings_html(key: str, saved: bool = False) -> bytes:
    opts = "".join(
        f'<option value="{_esc(v)}"{" selected" if v == get_orpheus_voice() else ""}>{_esc(v)}</option>'
        for v in ORPHEUS_VOICES
    )
    msg = '<div class="msg">Saqlandi ✓</div>' if saved else ""
    body = f"""<div class="card"><h3>⚙️ Bot sozlamalari</h3>
<form method="post" action="/admin/voice?key={_esc(key)}">
<label>Orpheus ovozi (inglizcha TTS):</label>
<select name="voice">{opts}</select>
<button type="submit">Saqlash</button></form>{msg}</div>"""
    return _page(key, "set", "Sozlamalar", body)


COMPOSE_JS = """
<script>
const KEY=new URLSearchParams(location.search).get('key')||'';
const UID=new URLSearchParams(location.search).get('uid')||'';
function b64(f){return new Promise(res=>{const r=new FileReader();r.onload=()=>res(r.result.split(',')[1]);r.readAsDataURL(f)})}
function kindOf(m){if(m.startsWith('image/'))return'photo';if(m.startsWith('video/'))return'video';if(m.startsWith('audio/'))return(/webm|ogg|opus/.test(m)?'voice':'audio');return'voice'}
const MAX_MB=45;
let rec=null,chunks=[],blob=null;
const _cl=document.getElementById('chatlog');
if(_cl)_cl.scrollTop=_cl.scrollHeight;
const _fl=document.getElementById('fl');
if(_fl)_fl.addEventListener('change',()=>{const f=_fl.files[0];const rs=document.getElementById('rs');if(rs)rs.textContent=f?'📎 '+f.name+' ('+(f.size/1024|0)+'KB)':''});
const _tx=document.getElementById('txt');
if(_tx)_tx.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();sendIt()}});
async function toggleRec(){
 const rs=document.getElementById('rs'),rb=document.getElementById('rb');
 if(rec&&rec.state==='recording'){rec.stop();return}
 try{const st=await navigator.mediaDevices.getUserMedia({audio:true});
 chunks=[];rec=new MediaRecorder(st);
 rec.ondataavailable=e=>chunks.push(e.data);
 rec.onstop=()=>{st.getTracks().forEach(t=>t.stop());blob=new Blob(chunks,{type:'audio/webm'});
  rs.textContent='🎤 Ovoz tayyor — yuborish uchun ➤';rb.textContent='🎤';};
 rec.start();rs.textContent='🔴 Yozilmoqda...';rb.textContent='⏹';}
 catch(e){rs.textContent='Mic ruxsati kerak: '+e;}}
async function sendIt(){
 const m=document.getElementById('cpMsg');
 const text=document.getElementById('txt').value.trim();
 const f=document.getElementById('fl').files[0];
 if(!text&&!f&&!blob){m.textContent='Matn yozing, fayl tanlang yoki ovoz yozing';return}
 if(f&&f.size>MAX_MB*1024*1024){m.textContent='Fayl juda katta (max '+MAX_MB+'MB)';return}
 if(blob&&blob.size>MAX_MB*1024*1024){m.textContent='Ovoz juda katta (max '+MAX_MB+'MB)';return}
 m.textContent='Yuborilmoqda...';
 try{
  let j;
  if(blob&&!f){const r=await fetch('/api/send_media?key='+KEY,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({uid:UID,kind:'voice',data_b64:await b64(blob),filename:'v.webm',caption:text})});j=await r.json();}
  else if(f){const r=await fetch('/api/send_media?key='+KEY,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({uid:UID,kind:kindOf(f.type),data_b64:await b64(f),filename:f.name,caption:text})});j=await r.json();}
  else{const r=await fetch('/api/message?key='+KEY,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({uid:UID,text})});j=await r.json();}
  if(j.error||j.sent===undefined){m.textContent='Xato: '+(j.error||JSON.stringify(j));return}
  blob=null;document.getElementById('rs').textContent='';
  if(UID==='all'){m.textContent='Yuborildi: '+j.sent+', xato: '+(j.failed||0)+' ✓';document.getElementById('txt').value='';if(_fl)_fl.value='';}
  else location.reload();
 }catch(e){m.textContent='Xato: '+e;}}
</script>"""

BC_JS = COMPOSE_JS.replace(
    "const UID=new URLSearchParams(location.search).get('uid')||'';",
    "const UID='all';",
)


def _bubble(from_: str, kind: str, text: str, ts: str = "") -> str:
    me = from_ == "user"
    icon = "📤" if from_ == "admin" else KIND_ICONS.get(kind, "💬")
    return (f'<div class="bubble {"me" if me else "bot"}">{_esc(text)}'
            f'<small>{_esc(ts)} {icon}</small></div>')


def _history_block_html(uid: str) -> str:
    entries = chatlog.get(str(uid), [])[-50:]
    if entries:
        return "".join(
            _bubble(e.get("from", "bot"), e.get("kind", "text"), e.get("text", ""), e.get("ts", ""))
            for e in entries
        )
    # fallback: legacy AI-context history (text messages only, no timestamps)
    try:
        h = histories.get(int(uid), {})
    except Exception:
        h = {}
    bubbles = []
    for lang in ("uz", "en"):
        for m in (h.get(lang) or [])[-20:]:
            bubbles.append(_bubble(m.get("role", "user"), "text", m.get("content", ""), f"[{lang}]"))
    if not bubbles:
        return '<p style="font-size:12px;color:#94a3b8;padding:8px">Suhbat tarixi topilmadi</p>'
    return "".join(bubbles)


def _compose_html(key: str, uid: str, done: str = "") -> bytes:
    target = users_db.get(uid, {})
    name = _esc(target.get("first_name", "")) + (f" @{_esc(target['username'])}" if target.get("username") else "")
    hist = _history_block_html(uid)
    body = f"""<div class="chatwrap">
<div class="chathead">
<a class="btn gray" href="/admin/users?key={_esc(key)}" style="width:auto;padding:6px 14px">← Orqaga</a>
<div><b>{_esc(uid)}</b> {name}</div>
</div>
<div class="chatlog" id="chatlog">{hist}</div>
<div class="chatbar">
<label class="iconbtn" for="fl" title="Fayl yuborish">📎</label>
<input type="file" id="fl" accept="image/*,video/*,audio/*">
<button type="button" class="iconbtn" id="rb" onclick="toggleRec()" title="Ovoz yozish">🎤</button>
<textarea id="txt" rows="1" placeholder="Xabar yozing..."></textarea>
<button type="button" class="sendbtn" onclick="sendIt()" title="Yuborish">➤</button>
</div>
<div style="display:flex;gap:10px;align-items:center">
<span id="rs" style="font-size:12px;color:#94a3b8"></span>
<span class="msg" id="cpMsg" style="margin:0">{_esc(done)}</span>
</div></div>{COMPOSE_JS}"""
    # nav'da users active bo'lishi uchun maxsus page
    links = [("users", "👥 Foydalanuvchilar")]
    nav = "".join(f'<a href="/admin/{s}?key={_esc(key)}" class="on">{l}</a>' for s, l in links)
    return f"""<!DOCTYPE html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Xabar yuborish</title><style>{PAGE_CSS}</style></head>
<body><h1>🎙 Voice Bot Admin</h1><nav>{nav}</nav>{body}</body></html>""".encode()


def start_admin_server() -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/health", "/healthz"):
                return _send(self, 200, b"ok", "text/plain")
            if not _admin_check(self):
                return _send(self, 403, b"Forbidden", "text/plain")
            if path == "/admin" or path.startswith("/admin/"):
                from urllib.parse import parse_qs
                qs = parse_qs(urlparse(self.path).query)
                key = qs.get("key", [""])[0]
                sub = path[len("/admin"):].strip("/") or "dash"
                if sub == "users":
                    return _send(self, 200, _users_html(key), "text/html; charset=utf-8")
                if sub == "bc":
                    return _send(self, 200, _bc_html(key, qs.get("done", [""])[0]), "text/html; charset=utf-8")
                if sub == "set":
                    return _send(self, 200, _settings_html(key, qs.get("saved", [""])[0] == "1"), "text/html; charset=utf-8")
                if sub == "compose":
                    return _send(self, 200, _compose_html(key, qs.get("uid", [""])[0], qs.get("done", [""])[0]), "text/html; charset=utf-8")
                return _send(self, 200, _stats_html(key), "text/html; charset=utf-8")
            if path == "/api/stats":
                import time as _t
                today = _t.strftime("%Y-%m-%d")
                active_today = sum(1 for u in users_db.values() if (u.get("last_seen") or "").startswith(today))
                return _json(self, {
                    "users": len(users_db),
                    "banned": sum(1 for u in users_db.values() if u.get("banned")),
                    "total_messages": sum(u.get("messages", 0) for u in users_db.values()),
                    "active_today": active_today,
                    "voice": get_orpheus_voice(),
                })
            if path == "/api/users":
                return _json(self, _users_payload())
            if path == "/api/settings":
                return _json(self, {"voice": get_orpheus_voice(), "voices": ORPHEUS_VOICES})
            return _send(self, 404, b"Not found", "text/plain")

        def do_POST(self):
            path = urlparse(self.path).path
            if not _admin_check(self):
                return _send(self, 403, b"Forbidden", "text/plain")
            ctype = self.headers.get("Content-Type", "")
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            # HTML form posts (admin pages)
            if "application/x-www-form-urlencoded" in ctype:
                from urllib.parse import parse_qs
                form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
                key = form.get("key", "")
                def _redir(loc):
                    self.send_response(303)
                    self.send_header("Location", loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                if path == "/admin/ban" or path == "/admin/unban":
                    uid = str(form.get("uid", ""))
                    if uid in users_db:
                        users_db[uid]["banned"] = (path == "/admin/ban")
                        save_users()
                    return _redir(f"/admin/users?key={key}")
                if path == "/admin/voice":
                    v = str(form.get("voice", ""))
                    if v in ORPHEUS_VOICES:
                        set_orpheus_voice(v)
                    return _redir(f"/admin/set?key={key}&saved=1")
                if path == "/admin/broadcast":
                    text = str(form.get("text", "")).strip()
                    done = "empty"
                    if text and APP_LOOP is not None and BOT is not None:
                        import asyncio
                        try:
                            fut = asyncio.run_coroutine_threadsafe(_do_broadcast(text), APP_LOOP)
                            r = fut.result(timeout=300)
                            done = f"Yuborildi: {r['sent']}, xato: {r['failed']}"
                        except Exception as e:
                            done = f"Xato: {e}"
                    return _redir(f"/admin/bc?key={key}&done={done}")
                if path == "/admin/message":
                    uid = str(form.get("uid", ""))
                    text = str(form.get("text", "")).strip()
                    done = "empty"
                    if text and APP_LOOP is not None and BOT is not None:
                        import asyncio
                        try:
                            fut = asyncio.run_coroutine_threadsafe(_do_message(_target_uids(uid), text), APP_LOOP)
                            r = fut.result(timeout=120)
                            done = f"Yuborildi: {r['sent']}, xato: {r['failed']}"
                        except Exception as e:
                            done = f"Xato: {e}"
                    return _redir(f"/admin/compose?uid={uid}&key={key}&done={done}")
                return _send(self, 404, b"Not found", "text/plain")
            try:
                import json
                body = json.loads(raw or b"{}")
            except Exception:
                return _json(self, {"error": "bad json"}, 400)
            if path == "/api/ban":
                uid = str(body.get("uid", ""))
                if uid in users_db:
                    users_db[uid]["banned"] = True
                    save_users()
                    return _json(self, {"ok": True})
                return _json(self, {"error": "user not found"}, 404)
            if path == "/api/unban":
                uid = str(body.get("uid", ""))
                if uid in users_db:
                    users_db[uid]["banned"] = False
                    save_users()
                    return _json(self, {"ok": True})
                return _json(self, {"error": "user not found"}, 404)
            if path == "/api/voice":
                voice = str(body.get("voice", ""))
                if voice in ORPHEUS_VOICES:
                    set_orpheus_voice(voice)
                    return _json(self, {"ok": True, "voice": voice})
                return _json(self, {"error": "unknown voice"}, 400)
            if path == "/api/broadcast":
                text = str(body.get("text", "")).strip()
                if not text:
                    return _json(self, {"error": "empty text"}, 400)
                if APP_LOOP is None or BOT is None:
                    return _json(self, {"error": "bot not ready"}, 503)
                import asyncio
                try:
                    fut = asyncio.run_coroutine_threadsafe(_do_broadcast(text), APP_LOOP)
                    return _json(self, fut.result(timeout=120))
                except Exception as e:
                    return _json(self, {"error": str(e)}, 500)
            if path == "/api/message":
                text = str(body.get("text", "")).strip()
                uid = str(body.get("uid", ""))
                if not text:
                    return _json(self, {"error": "empty text"}, 400)
                targets = _target_uids(uid)
                if not targets:
                    return _json(self, {"error": "no targets"}, 404)
                if APP_LOOP is None or BOT is None:
                    return _json(self, {"error": "bot not ready"}, 503)
                import asyncio
                try:
                    fut = asyncio.run_coroutine_threadsafe(_do_message(targets, text), APP_LOOP)
                    return _json(self, fut.result(timeout=120))
                except Exception as e:
                    return _json(self, {"error": str(e)}, 500)
            if path == "/api/send_media":
                uid = str(body.get("uid", ""))
                kind = str(body.get("kind", ""))
                data_b64 = str(body.get("data_b64", ""))
                filename = str(body.get("filename", "file"))
                caption = str(body.get("caption", ""))
                if kind not in ("photo", "video", "voice", "audio") or not data_b64:
                    return _json(self, {"error": "bad request"}, 400)
                targets = _target_uids(uid)
                if not targets:
                    return _json(self, {"error": "no targets"}, 404)
                if APP_LOOP is None or BOT is None:
                    return _json(self, {"error": "bot not ready"}, 503)
                import asyncio, base64
                try:
                    data = base64.b64decode(data_b64)
                    fut = asyncio.run_coroutine_threadsafe(
                        _do_send_media(targets, kind, data, filename, caption), APP_LOOP)
                    return _json(self, fut.result(timeout=300))
                except Exception as e:
                    return _json(self, {"error": str(e)}, 500)
            return _send(self, 404, b"Not found", "text/plain")

        def log_message(self, *args):
            pass

    port = int(os.environ.get("PORT", "8000"))
    threading.Thread(
        target=lambda: ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever(),
        daemon=True,
    ).start()
    logger.info("Admin server on port %d", port)


async def _post_init(app: "Application") -> None:
    global APP_LOOP, BOT
    import asyncio
    APP_LOOP = asyncio.get_running_loop()
    BOT = app.bot


def main() -> None:
    load_users()
    load_history()
    load_chatlog()
    remote_load()
    start_sync_thread()
    start_admin_server()
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("users", users_cmd))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("clear", clear))
    app.add_handler(CommandHandler("translate", translate_cmd))
    app.add_handler(CommandHandler("mode", mode_command))
    app.add_handler(CommandHandler("voice", voice_cmd))
    app.add_handler(CommandHandler("ban", ban_cmd))
    app.add_handler(CommandHandler("unban", unban_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CallbackQueryHandler(on_mode_button, pattern="^mode_"))
    app.add_handler(MessageHandler(filters.VOICE, on_voice))
    app.add_handler(MessageHandler(filters.VIDEO, on_video))
    app.add_handler(MessageHandler(filters.AUDIO, on_audio))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    if app.job_queue:
        app.job_queue.run_repeating(update_bot_description, interval=3600, first=10)
    app.run_polling()


if __name__ == "__main__":
    main()
