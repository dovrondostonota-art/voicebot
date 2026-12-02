import os
import io
import base64
import asyncio
import uuid
import subprocess
import shutil
import tempfile
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

# Whisper modellarini D: diskda saqlaymiz (C: bo'sh joy tejaladi)
os.environ.setdefault("HF_HOME", str(Path(__file__).parent / "hf_cache"))

from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from faster_whisper import WhisperModel
import edge_tts
import urllib.request
import urllib.parse
import json as _json
import numpy as np

BASE_DIR = Path(__file__).parent
TMP_DIR = BASE_DIR / "tmp_media"
TMP_DIR.mkdir(exist_ok=True)

WHISPER_MODEL_NAME = os.getenv("WHISPER_MODEL", "turbo")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

# ffmpeg topilishi: PATH → .env FFMPEG_PATH → standart joy
FFMPEG = (
    os.getenv("FFMPEG_PATH")
    or shutil.which("ffmpeg")
    or r"D:\dev\ffmpeg-9.1-essentials_build\bin\ffmpeg.exe"
)
if not Path(FFMPEG).exists() and shutil.which(FFMPEG) is None:
    print(f"[WARN] ffmpeg topilmadi: {FFMPEG}")

# O'zbekcha = ayol ovozi, Inglizcha = ayol ovozi (o'zgartirish mumkin)
VOICE_UZ = os.getenv("VOICE_UZ", "uz-UZ-MadinaNeural")
VOICE_EN = os.getenv("VOICE_EN", "en-US-AriaNeural")

_whisper = None
_whisper_lock = asyncio.Lock()


async def get_whisper():
    global _whisper
    if _whisper is None:
        async with _whisper_lock:
            if _whisper is None:
                print(f"[init] Whisper model yuklanmoqda: {WHISPER_MODEL_NAME} (CPU, int8)...")
                _whisper = await asyncio.to_thread(
                    WhisperModel, WHISPER_MODEL_NAME, device="cpu", compute_type="int8"
                )
                print("[init] Whisper tayyor.")
    return _whisper

from contextlib import asynccontextmanager


_tg_app = None


def build_telegram_app():
    from telegram import Update
    from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await tg_start(update, context)

    async def voice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await tg_process(update, context)

    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
        print(f"[telegram] Xatolik: {context.error}")
        try:
            if update and getattr(update, "message", None):
                await update.message.reply_text(f"Xatolik: {context.error}")
        except Exception:
            pass

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, voice_handler))
    application.add_error_handler(error_handler)
    return application


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _tg_app
    if BOT_TOKEN:
        _tg_app = build_telegram_app()
        await _tg_app.initialize()
        await _tg_app.start()
        await _tg_app.updater.start_polling()
        print("[telegram] Bot ishga tushdi (polling, uvicorn loop ichida)...")
    yield
    if _tg_app is not None:
        try:
            await _tg_app.updater.stop()
            await _tg_app.stop()
            await _tg_app.shutdown()
        except Exception:
            pass


app = FastAPI(title="O'zbek-Ingliz ovozli tarjimon", lifespan=lifespan)


def to_wav_16k(input_path: str, output_path: str) -> None:
    subprocess.run(
        [FFMPEG, "-y", "-i", input_path, "-ar", "16000", "-ac", "1", "-f", "wav", output_path],
        check=True, capture_output=True,
    )


async def transcribe(audio_path: str) -> tuple[str, str]:
    """Return (text, detected_lang)."""
    model = await get_whisper()

    def _run():
        raw = subprocess.run(
            [FFMPEG, "-v", "error", "-i", audio_path,
             "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
            capture_output=True, check=True,
        ).stdout
        audio = np.frombuffer(raw, dtype=np.float32)

        def _join(segs):
            return " ".join(seg.text.strip() for seg in segs).strip()

        segments, info = model.transcribe(audio, beam_size=5)
        text, lang, prob = _join(segments), info.language, info.language_probability

        # Whisper o'zbek tilini ko'pincha turk tillari (tr/kk/az) deb adashtiradi.
        # Inglizcha bo'lmasa va tillanish noaniq/turk bo'lsa — o'zbekcha majburlaymiz.
        TURKIC = {"uz", "tr", "az", "kk", "ky", "tt", "ba", "crh"}
        if lang != "en" and (lang in TURKIC or prob < 0.5):
            segs2, _ = model.transcribe(audio, beam_size=5, language="uz")
            text2 = _join(segs2)
            if text2:
                return text2, "uz"
        return text, lang

    return await asyncio.to_thread(_run)


def translate_text(text: str, source_lang: str, target_lang: str) -> str:
    if source_lang == target_lang:
        return text
    q = urllib.parse.quote(text)
    url = (
        "https://translate.googleapis.com/translate_a/single"
        f"?client=gtx&sl={source_lang}&tl={target_lang}&dt=t&q={q}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    data = _json.loads(urllib.request.urlopen(req, timeout=20).read())
    return "".join(part[0] for part in data[0] if part[0]).strip()


async def tts_to_mp3(text: str, voice: str, out_path: str) -> None:
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(out_path)


def mp3_to_ogg_opus(mp3_path: str, ogg_path: str) -> None:
    subprocess.run(
        [FFMPEG, "-y", "-i", mp3_path, "-c:a", "libopus", "-b:a", "32k", ogg_path],
        check=True, capture_output=True,
    )


def pick_langs(detected: str) -> tuple[str, str]:
    """Return (source_lang_for_translate, target_lang). en -> uz, everything else -> en."""
    if detected == "en":
        return "en", "uz"
    if detected == "uz":
        return "uz", "en"
    # Boshqa tillar: inglizchaga tarjima qilamiz
    return detected if detected != "en" else "en", "en"


async def process_voice(audio_bytes: bytes, src_suffix: str = ".ogg") -> dict:
    """Core pipeline: audio bytes -> transcript -> translation -> TTS mp3 (base64)."""
    uid = uuid.uuid4().hex[:12]
    work = TMP_DIR / uid
    work.mkdir()
    try:
        src = work / f"input{src_suffix or '.ogg'}"
        src.write_bytes(audio_bytes)

        wav = work / "audio.wav"
        await asyncio.to_thread(to_wav_16k, str(src), str(wav))

        text, detected = await transcribe(str(wav))
        if not text:
            raise HTTPException(status_code=422, detail="Ovoz aniqlanmadi. Yana urinib ko'ring.")

        src_lang, tgt_lang = pick_langs(detected)
        translation = await asyncio.to_thread(translate_text, text, src_lang, tgt_lang)

        voice = VOICE_UZ if tgt_lang == "uz" else VOICE_EN
        mp3 = work / "out.mp3"
        await tts_to_mp3(translation, voice, str(mp3))

        audio_b64 = base64.b64encode(mp3.read_bytes()).decode()
        return {
            "transcript": text,
            "detected_lang": detected,
            "translation": translation,
            "target_lang": tgt_lang,
            "audio_base64": audio_b64,
        }
    finally:
        # Vaqtinchalik fayllarni tozalash (xatolar bo'lsa ham)
        for f in work.glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            work.rmdir()
        except OSError:
            pass


# ---------- HTTP API (APK / mobil web uchun) ----------

@app.post("/api/voice")
async def api_voice(file: UploadFile = File(...)):
    data = await file.read()
    suffix = Path(file.filename or "voice.ogg").suffix or ".ogg"
    return await process_voice(data, suffix)


@app.get("/api/health")
async def health():
    return {"status": "ok", "whisper_model": WHISPER_MODEL_NAME}


MOBILE_HTML = """<!doctype html>
<html lang="uz">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>O'zbek-Ingliz Tarjimon</title>
<style>
  body{font-family:system-ui;max-width:480px;margin:0 auto;padding:20px;background:#0f172a;color:#e2e8f0}
  h1{font-size:1.3rem}
  #rec{width:100%;padding:18px;font-size:1.1rem;border:0;border-radius:12px;background:#6366f1;color:#fff;margin:12px 0}
  #rec.rec{background:#ef4444}
  .box{background:#1e293b;border-radius:12px;padding:14px;margin:10px 0;white-space:pre-wrap}
  .lbl{font-size:.8rem;color:#94a3b8;text-transform:uppercase}
  #status{color:#94a3b8;font-size:.9rem}
</style>
</head>
<body>
<h1>O'zbek ↔ Ingliz ovozli tarjimon</h1>
<p id="status">O'zbekcha yoki inglizcha gapiring — men tarjima qilib ovoz chiqaraman.</p>
<button id="rec">🎤 Yozib olish</button>
<div class="box"><div class="lbl">Siz gapirdingiz</div><div id="tr">—</div></div>
<div class="box"><div class="lbl">Tarjima (ovoz)</div><div id="tl">—</div></div>
<audio id="player" controls style="width:100%"></audio>
<script>
const recBtn=document.getElementById('rec'),statusEl=document.getElementById('status');
let rec=null,chunks=[],stream=null;
function b64ToBlob(b64,type){const bin=atob(b64);const a=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)a[i]=bin.charCodeAt(i);return new Blob([a],{type});}
recBtn.onclick=async()=>{
  if(rec&&rec.state==='recording'){rec.stop();return;}
  stream=await navigator.mediaDevices.getUserMedia({audio:true});
  chunks=[];rec=new MediaRecorder(stream);rec.ondataavailable=e=>chunks.push(e.data);
  rec.onstop=async()=>{
    stream.getTracks().forEach(t=>t.stop());
    recBtn.classList.remove('rec');recBtn.textContent='🎤 Yozib olish';
    statusEl.textContent='Tarjimon ishlamoqda...';
    const blob=new Blob(chunks,{type:'audio/webm'});
    const fd=new FormData();fd.append('file',blob,'voice.webm');
    try{
      const r=await fetch('/api/voice',{method:'POST',body:fd});
      const j=await r.json();
      if(!r.ok)throw new Error(j.detail||'Xatolik');
      document.getElementById('tr').textContent=j.transcript;
      document.getElementById('tl').textContent=j.translation;
      const audio=b64ToBlob(j.audio_base64,'audio/mpeg');
      document.getElementById('player').src=URL.createObjectURL(audio);
      document.getElementById('player').play();
      statusEl.textContent='Tayyor ('+j.detected_lang+' → '+j.target_lang+')';
    }catch(e){statusEl.textContent='Xatolik: '+e.message;}
  };
  rec.start();recBtn.classList.add('rec');recBtn.textContent='⏹ To\'xtatish';
  statusEl.textContent='Yozilmoqda... gapiring';
};
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return MOBILE_HTML


# ---------- Telegram bot ----------

async def tg_process(update, context):
    voice = update.message.voice or update.message.audio
    status_msg = await update.message.reply_text("Qabul qilindi, tarjimon ishlamoqda...")
    try:
        tg_file = await voice.get_file()
        suffix = ".ogg" if voice.mime_type and "ogg" in voice.mime_type else ".mp3"
        data = bytes(await tg_file.download_as_bytearray())

        await status_msg.edit_text("Ovoz aniqlanmoqda (Whisper)...")
        result = await process_voice(data, suffix)
    except HTTPException as e:
        await status_msg.edit_text(f"Xatolik: {e.detail}")
        return
    except Exception as e:
        print(f"[telegram] tg_process xatolik: {e}")
        await status_msg.edit_text(f"Xatolik: {e}")
        return

    await status_msg.edit_text("Ovozli javob tayyorlanmoqda...")

    # Telegram voice note uchun ogg/opus
    uid = uuid.uuid4().hex[:12]
    work = TMP_DIR / uid
    work.mkdir(exist_ok=True)
    try:
        mp3 = work / "out.mp3"
        mp3.write_bytes(base64.b64decode(result["audio_base64"]))
        ogg = work / "out.ogg"
        await asyncio.to_thread(mp3_to_ogg_opus, str(mp3), str(ogg))
        with open(ogg, "rb") as f:
            await update.message.reply_voice(voice=f, caption=result["translation"])
    finally:
        for f in work.glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            work.rmdir()
        except OSError:
            pass

    await status_msg.delete()


async def tg_start(update, context):
    await update.message.reply_text(
        "Salom! O'zbekcha yoki inglizcha ovozli xabar yuboring — "
        "men tarjima qilib, ovozli javob qaytaraman.\n\n"
        "• O'zbekcha → inglizcha ovoz\n• Inglizcha → o'zbekcha ovoz"
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
