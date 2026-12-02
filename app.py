import os, re, io, time, sqlite3, asyncio, threading, logging
from datetime import datetime
from zoneinfo import ZoneInfo
from flask import Flask, request
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("emil")
TOKEN = os.environ["BOT_TOKEN"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
WEBHOOK_URL = os.environ["WEBHOOK_URL"].rstrip("/")
TEXT_MODEL = os.getenv("GEMINI_TEXT_MODEL", "gemini-3.8-flash")
IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "gemini-nano-banana-2.1")
TZ = ZoneInfo("Asia/Dushanbe")
DB_PATH = os.getenv("DB_PATH", "emil.sqlite3")
client = genai.Client(api_key=GEMINI_KEY)
server = Flask(__name__)
app = Application.builder().token(TOKEN).build()
loop = None
db_lock = threading.Lock()
MENU = ReplyKeyboardMarkup(
    [["🧠 ИИ", "📅 Секретарь"], ["🎨 Создать фото", "📸 Решить по фото"],
     ["📝 Мои заметки", "⏰ Мои напоминания"]], resize_keyboard=True)

def connect_db():
    return sqlite3.connect(DB_PATH, timeout=20)

def init_db():
    with db_lock, connect_db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, chat_id INTEGER, body TEXT, created TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY, chat_id INTEGER, due REAL, body TEXT, sent INTEGER DEFAULT 0)")

def save_note(chat, body):
    with db_lock, connect_db() as c:
        c.execute("INSERT INTO notes(chat_id,body,created) VALUES(?,?,?)", (chat, body, datetime.now(TZ).isoformat()))

def get_notes(chat):
    with db_lock, connect_db() as c:
        return c.execute("SELECT id,body FROM notes WHERE chat_id=? ORDER BY id DESC LIMIT 20", (chat,)).fetchall()

def get_reminders(chat):
    with db_lock, connect_db() as c:
        return c.execute("SELECT id,due,body FROM reminders WHERE chat_id=? AND sent=0 ORDER BY due LIMIT 20", (chat,)).fetchall()

async def reminder_worker():
    while True:
        with db_lock, connect_db() as c:
            rows = c.execute("SELECT id,chat_id,body FROM reminders WHERE sent=0 AND due<=?", (time.time(),)).fetchall()
            c.executemany("UPDATE reminders SET sent=1 WHERE id=?", [(r[0],) for r in rows])
        for rid, chat, body in rows:
            try:
                await app.bot.send_message(chat, "⏰ Напоминание: " + body)
            except Exception:
                log.exception("Reminder send failed")
        await asyncio.sleep(15)

@server.get("/")
def home():
    return "Emil is alive!"

@server.post("/webhook")
def webhook():
    data = request.get_json(silent=True)
    if not data or loop is None:
        return "Bad update", 400
    update = Update.de_json(data, app.bot)
    future = asyncio.run_coroutine_threadsafe(app.process_update(update), loop)
    try:
        future.result(timeout=25)
        return "OK"
    except Exception:
        log.exception("Webhook failed")
        return "Error", 500

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Я Эмиль — ИИ и личный секретарь 🤖\n"
        "Задавай вопросы, отправляй фото задач или выбери функцию.\n\n"
        "Напоминание: /remind ГГГГ-ММ-ДД ЧЧ:ММ текст\n"
        "Например: /remind 2026-12-03 09:00 Позвонить другу\n"
        "Заметка: /note Купить тетрадь", reply_markup=MENU)

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/remind 2026-12-03 09:00 Позвонить другу\n"
        "/reminders — список напоминаний\n/note текст — сохранить заметку\n"
        "/notes — список заметок\nВремя — Душанбе.")

async def note_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    body = " ".join(context.args).strip()
    if not body:
        await update.message.reply_text("Пример: /note Купить тетрадь"); return
    save_note(update.effective_chat.id, body)
    await update.message.reply_text("📝 Заметку сохранил!")

async def notes_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = get_notes(update.effective_chat.id)
    await update.message.reply_text("\n".join(f"{i}. {b}" for i,b in rows) if rows else "Заметок пока нет.")

async def remind_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(context.args)
    m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(.+)$", raw)
    if not m:
        await update.message.reply_text("Формат: /remind 2026-12-03 09:00 Позвонить другу"); return
    try:
        dt = datetime.strptime(m.group(1)+" "+m.group(2), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        if dt <= datetime.now(TZ): raise ValueError()
    except ValueError:
        await update.message.reply_text("Укажи корректные дату и будущее время."); return
    with db_lock, connect_db() as c:
        c.execute("INSERT INTO reminders(chat_id,due,body) VALUES(?,?,?)",
                  (update.effective_chat.id, dt.timestamp(), m.group(3)))
    await update.message.reply_text(f"⏰ Напомню {dt:%d.%m.%Y в %H:%M} по времени Душанбе.")

async def reminders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = get_reminders(update.effective_chat.id)
    await update.message.reply_text("\n".join(
        f"{i}. {datetime.fromtimestamp(d,TZ):%d.%m.%Y %H:%M} — {b}" for i,d,b in rows
    ) if rows else "Активных напоминаний нет.")

async def ask_gemini(contents):
    """Call Gemini with retries and a lightweight fallback for temporary overloads."""
    fallback_model = os.getenv("GEMINI_FALLBACK_TEXT_MODEL", "gemini-3.5-flash-lite")
    models_to_try = [TEXT_MODEL]
    if fallback_model and fallback_model != TEXT_MODEL:
        models_to_try.append(fallback_model)

    last_error = None
    for model_name in models_to_try:
        for attempt in range(3):
            try:
                return await client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                )
            except Exception as exc:
                last_error = exc
                error_text = str(exc).upper()
                retryable = any(code in error_text for code in (
                    "503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED",
                    "500", "INTERNAL", "502", "504", "DEADLINE_EXCEEDED"
                ))
                if not retryable:
                    raise
                if attempt < 2:
                    delay = 2 ** attempt
                    log.warning(
                        "Gemini model %s temporarily unavailable; retry %s/2 in %s sec",
                        model_name, attempt + 1, delay
                    )
                    await asyncio.sleep(delay)
                else:
                    log.warning("Gemini model %s failed after retries; trying fallback if available", model_name)

    raise last_error

async def create_image(update, prompt):
    await update.message.reply_text("🎨 Создаю изображение…")
    try:
        res = await client.aio.models.generate_content(
            model=IMAGE_MODEL, contents="Create an image: "+prompt,
            config=types.GenerateContentConfig(response_modalities=["IMAGE","TEXT"]))
        for part in res.parts:
            if part.inline_data:
                await update.message.reply_photo(io.BytesIO(part.inline_data.data), caption="Готово! 🎨")
                return
        await update.message.reply_text(res.text or "Модель не вернула изображение.")
    except Exception:
        log.exception("Image generation failed")
        await update.message.reply_text("Генерация не сработала: возможно, модель недоступна для API-ключа.")

async def photo_handler(update, context):
    msg = update.message
    await msg.reply_text("📸 Изучаю фото…")
    try:
        f = await msg.photo[-1].get_file()
        raw = await f.download_as_bytearray()
        prompt = ("Прочитай изображение. Если это учебная задача, перепиши условие, "
                  "реши и объясни по шагам. Если это не задача — опиши изображение. "
                  "Если текст неразборчив, сообщи об этом. Ответь по-русски.")
        if msg.caption: prompt += "\nКомментарий: " + msg.caption
        res = await ask_gemini([prompt, types.Part.from_bytes(data=bytes(raw), mime_type="image/jpeg")])
        await msg.reply_text((res.text or "Не удалось разобрать фото.")[:4000])
    except Exception:
        log.exception("Photo analysis failed")
        await msg.reply_text("Не удалось обработать фото. Попробуй отправить его ещё раз.")

async def text_handler(update, context):
    msg = update.message
    text = (msg.text or "").strip()
    if text == "🧠 ИИ":
        await msg.reply_text("Напиши любой вопрос — отвечу.")
    elif text == "📅 Секретарь":
        await msg.reply_text("Сохраняй заметки командой /note текст и ставь напоминания через /remind. Подробности: /help")
    elif text == "🎨 Создать фото":
        context.user_data["mode"] = "image"
        await msg.reply_text("Опиши изображение, которое нужно создать.")
    elif text == "📸 Решить по фото":
        await msg.reply_text("Отправь фото задания — я прочитаю и объясню решение.")
    elif text == "📝 Мои заметки":
        await notes_cmd(update, context)
    elif text == "⏰ Мои напоминания":
        await reminders_cmd(update, context)
    elif text.lower().startswith("запомни:"):
        save_note(update.effective_chat.id, text.split(":",1)[1].strip())
        await msg.reply_text("📝 Сохранил.")
    elif context.user_data.pop("mode", None) == "image":
        await create_image(update, text)
    else:
        await msg.chat.send_action("typing")
        try:
            res = await ask_gemini("Ты Эмиль, дружелюбный ИИ-помощник. Отвечай ясно и по-русски.\n\n"+text)
            await msg.reply_text((res.text or "Не удалось ответить.")[:4000])
        except Exception:
            log.exception("Gemini text error")
            await msg.reply_text("Сейчас ИИ временно перегружен. Я попробовал повторить запрос и запасную модель. Попробуй ещё раз через минуту.")

async def main():
    global loop
    init_db()
    loop = asyncio.get_running_loop()
    await app.initialize()
    await app.start()
    await app.bot.set_webhook(WEBHOOK_URL + "/webhook")
    asyncio.create_task(reminder_worker())
    threading.Thread(target=lambda: server.run(
        host="0.0.0.0", port=int(os.environ.get("PORT",10000)), use_reloader=False
    ), daemon=True).start()
    log.info("Emil started")
    await asyncio.Event().wait()

app.add_handler(CommandHandler("start", start))
app.add_handler(CommandHandler("help", help_cmd))
app.add_handler(CommandHandler("note", note_cmd))
app.add_handler(CommandHandler("notes", notes_cmd))
app.add_handler(CommandHandler("remind", remind_cmd))
app.add_handler(CommandHandler("reminders", reminders_cmd))
app.add_handler(MessageHandler(filters.PHOTO, photo_handler))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

if __name__ == "__main__":
    asyncio.run(main())
