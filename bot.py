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


def save_users() -> None:
    try:
        import json
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(users_db, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("Could not save users.json: %s", e)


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
        await status.edit_text(f"{lang_name}: {translated}\n\nOriginal: {source_text}")
        voice_file = await text_to_speech(translated, target)
        await send_voice_file(update, context, voice_file)
    except Exception as e:
        logger.exception("Translation error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"Translation error: {e}")


async def route_message(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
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
        await route_message(update, context, transcript)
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
        await status.edit_text(reply)
        voice_file = await text_to_speech(reply, reply_lang)
        await send_voice_file(update, context, voice_file)
    except Exception as e:
        logger.exception("Photo error")
        await status.edit_text(f"Error: {e}")
        await notify_admin(context, f"Photo error: {e}")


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


def start_health_server() -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    port = int(os.environ.get("PORT", "8000"))
    threading.Thread(
        target=lambda: HTTPServer(("0.0.0.0", port), Handler).serve_forever(),
        daemon=True,
    ).start()
    logger.info("Health server on port %d", port)


def main() -> None:
    load_users()
    load_history()
    start_health_server()
    app = Application.builder().token(TELEGRAM_TOKEN).build()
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
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    if app.job_queue:
        app.job_queue.run_repeating(update_bot_description, interval=3600, first=10)
    app.run_polling()


if __name__ == "__main__":
    main()
