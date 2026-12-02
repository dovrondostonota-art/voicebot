# O'zbek ↔ Ingliz ovozli tarjimon

O'zbekcha gapirsangiz — inglizcha ovozli javob; inglizcha gapirsangiz — o'zbekcha ovozli javob.

## Arxitektura

```
Ovoz (Telegram / APK / brauzer)
  → faster-whisper (lokal, "turbo" modeli, CPU)
  → Google Translate (bepul, translate.googleapis.com)
  → edge-tts (bepul: uz-UZ-MadinaNeural / en-US-AriaNeural)
  → Ovozli javob
```

## Ishga tushirish

```bash
cd D:\voicebot
python app.py
```

Server `http://0.0.0.0:8000` da ishlaydi.

## Telegram bot

1. `@BotFather` da `/newbot` orqali bot yarating va token oling.
2. `D:\voicebot\.env` faylga yozing: `TELEGRAM_BOT_TOKEN=123456:ABC...`
3. `python app.py` ni qayta ishga tushiring — bot avtomatik polling qiladi.
4. Botga ovozli xabar yuboring — tarjima qilingan ovozli javob qaytadi.

## APK

`D:\voicebot\Ovozli-Tarjimon.apk` tayyor. U `http://192.168.117.78:8000/` manziliga ulanadi.

- Telefon kompyuter bilan **bir xil Wi-Fi/hotspot** da bo'lishi kerak.
- Agar IP o'zgarsa, `android/app/src/main/java/com/voicebot/translator/MainActivity.java` dagi `SERVER_URL` ni o'zgartirib, qayta build qiling:

```bash
cd D:\voicebot\android
set JAVA_HOME=D:\voicebot\jdk-21.0.13.1+2
set ANDROID_HOME=C:\Android\Sdk
C:\Users\Администратор\.gradle\wrapper\dists\gradle-9.5.0-all\aca6g93cdtcf0oapcfka748qh\gradle-9.5.0\bin\gradle.bat assembleDebug
```

APK: `android/app/build/outputs/apk/debug/app-debug.apk`

## API (APK / integratsiya uchun)

- `POST /api/voice` — audio fayl (multipart, maydon nomi `file`) → JSON:
  `{transcript, detected_lang, translation, target_lang, audio_base64}`
- `GET /api/health` — holat
- `GET /` — mobil brauzer uchun web sahifa

## Sozlamalar (.env)

- `WHISPER_MODEL` — `turbo` (aniqroq, sekinroq) yoki `small` (tezroq, o'zbekcha yomonroq)
- `VOICE_UZ` — o'zbekcha TTS ovozi (masalan `uz-UZ-SardorNeural` erkak ovoz)
- `VOICE_EN` — inglizcha TTS ovozi

## Eslatmalar

- Whisper o'zbek tilida zaif — ba'zi so'zlar xato chiqishi mumkin. Katta model (`large-v3`, ~3GB) aniqlikni oshiradi, lekin CPU'da sekin.
- edge-tts internet talab qiladi (bepul Microsoft Edge TTS). Internet bo'lmasa TTS ishlamaydi.
- Bot ishlashi uchun kompyuter yoqilgan va server ishga tushirilgan bo'lishi kerak.
