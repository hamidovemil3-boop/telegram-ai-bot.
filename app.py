import os
import re
import io
import time
import sqlite3
import asyncio
import threading
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Flask, request
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters
)
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("emil")

TOKEN = os.environ["BOT_TOKEN"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
WEBHOOK_URL = os.environ["WEBHOOK_URL"].rstrip("/")

# Можно изменить модели в Render → Environment.
TEXT_MODEL = os.getenv("GEMINI_TEXT_MODEL", "gemini-3.8-flash")
IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "gemini-nano-banana-2.1")
# Резервная модель необязательна. Укажи её в Render только если она
# доступна именно твоему API-ключу.
FALLBACK_TEXT_MODEL = os.getenv("GEMINI_FALLBACK_TEXT_MODEL", "").strip()

TZ = ZoneInfo("Asia/Dushanbe")
DB_PATH = os.getenv("DB_PATH", "emil.sqlite3")

client = genai.Client(api_key=GEMINI_KEY)
server = Flask(__name__)
app = Application.builder().token(TOKEN).build()

loop = None
db_lock = threading.Lock()

MENU = ReplyKeyboardMarkup(
    [
        ["🧠 ИИ", "📅 Секретарь"],
        ["🎨 Создать фото", "📸 Решить по фото"],
        ["📝 Мои заметки", "⏰ Мои напоминания"],
    ],
    resize_keyboard=True,
)


def connect_db():
    return sqlite3.connect(DB_PATH, timeout=20)


def init_db():
    with db_lock, connect_db() as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS notes "
            "(id INTEGER PRIMARY KEY, chat_id INTEGER, body TEXT, created TEXT)"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS reminders "
            "(id INTEGER PRIMARY KEY, chat_id INTEGER, due REAL, "
            "body TEXT, sent INTEGER DEFAULT 0)"
        )


def save_note(chat, body):
    with db_lock, connect_db() as c:
        c.execute(
            "INSERT INTO notes(chat_id,body,created) VALUES(?,?,?)",
            (chat, body, datetime.now(TZ).isoformat()),
        )


def get_notes(chat):
    with db_lock, connect_db() as c:
        return c.execute(
            "SELECT id,body FROM notes WHERE chat_id=? ORDER BY id DESC LIMIT 20",
            (chat,),
        ).fetchall()


def get_reminders(chat):
    with db_lock, connect_db() as c:
        return c.execute(
            "SELECT id,due,body FROM reminders "
            "WHERE chat_id=? AND sent=0 ORDER BY due LIMIT 20",
            (chat,),
        ).fetchall()


async def reminder_worker():
    while True:
        with db_lock, connect_db() as c:
            rows = c.execute(
                "SELECT id,chat_id,body FROM reminders WHERE sent=0 AND due<=?",
                (time.time(),),
            ).fetchall()
            c.executemany(
                "UPDATE reminders SET sent=1 WHERE id=?",
                [(row[0],) for row in rows],
            )

        for reminder_id, chat_id, body in rows:
            try:
                await app.bot.send_message(chat_id, "⏰ Напоминание: " + body)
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
        future.result(timeout=50)
        return "OK"
    except Exception:
        log.exception("Webhook processing failed")
        return "Error", 500


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.setdefault("history", [])
    await update.message.reply_text(
        "Привет! Я Эмиль 🤖 Могу отвечать на вопросы, создавать изображения, "
        "разбирать фото с заданиями и помогать с заметками и напоминаниями.\n\n"
        "Напоминание: /remind ГГГГ-ММ-ДД ЧЧ:ММ текст\n"
        "Заметка: /note текст\n"
        "Для нового разговора без прежнего контекста напиши /reset.",
        reply_markup=MENU,
    )


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["history"] = []
    context.user_data.pop("mode", None)
    await update.message.reply_text(
        "Начали новый разговор. Чем могу помочь?", reply_markup=MENU
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/remind 2026-12-03 09:00 Позвонить другу\n"
        "/reminders — список напоминаний\n"
        "/note текст — сохранить заметку\n"
        "/notes — список заметок\n"
        "/reset — начать новый разговор\n"
        "Время — Душанбе."
    )


async def note_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    body = " ".join(context.args).strip()
    if not body:
        await update.message.reply_text("Пример: /note Купить тетрадь")
        return
    save_note(update.effective_chat.id, body)
    await update.message.reply_text("📝 Заметку сохранил!")


async def notes_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = get_notes(update.effective_chat.id)
    result = "\n".join(f"{i}. {body}" for i, body in rows)
    await update.message.reply_text(result if rows else "Заметок пока нет.")


async def remind_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(context.args)
    match = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(.+)$", raw)
    if not match:
        await update.message.reply_text(
            "Формат: /remind 2026-12-03 09:00 Позвонить другу"
        )
        return

    try:
        dt = datetime.strptime(
            match.group(1) + " " + match.group(2), "%Y-%m-%d %H:%M"
        ).replace(tzinfo=TZ)
        if dt <= datetime.now(TZ):
            raise ValueError
    except ValueError:
        await update.message.reply_text("Укажи корректные дату и будущее время.")
        return

    with db_lock, connect_db() as c:
        c.execute(
            "INSERT INTO reminders(chat_id,due,body) VALUES(?,?,?)",
            (update.effective_chat.id, dt.timestamp(), match.group(3)),
        )

    await update.message.reply_text(
        f"⏰ Напомню {dt:%d.%m.%Y в %H:%M} по времени Душанбе."
    )


async def reminders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = get_reminders(update.effective_chat.id)
    result = "\n".join(
        f"{i}. {datetime.fromtimestamp(d, TZ):%d.%m.%Y %H:%M} — {body}"
        for i, d, body in rows
    )
    await update.message.reply_text(
        result if rows else "Активных напоминаний нет."
    )


async def ask_gemini(contents):
    """Один короткий повтор при временной ошибке; затем опциональная запасная модель."""
    models = [TEXT_MODEL]
    if FALLBACK_TEXT_MODEL and FALLBACK_TEXT_MODEL != TEXT_MODEL:
        models.append(FALLBACK_TEXT_MODEL)

    last_error = None
    for model_name in models:
        for attempt in range(2):
            try:
                return await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=model_name,
                        contents=contents,
                    ),
                    timeout=35,
                )
            except Exception as exc:
                last_error = exc
                message = str(exc).upper()
                temporary = any(
                    code in message
                    for code in (
                        "503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED",
                        "500", "INTERNAL", "502", "504", "DEADLINE_EXCEEDED",
                        "TIMEOUT",
                    )
                )
                if not temporary:
                    raise
                if attempt == 0:
                    log.warning(
                        "Temporary Gemini error on %s; one retry: %s",
                        model_name, exc
                    )
                    await asyncio.sleep(1.5)

        log.warning("Model %s did not respond; trying next model if configured", model_name)

    raise last_error


async def create_image(update: Update, prompt: str):
    await update.message.reply_text("🎨 Создаю изображение. Это может занять немного времени…")
    try:
        response = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=IMAGE_MODEL,
                contents="Создай изображение по описанию. " + prompt,
                config=types.GenerateContentConfig(
                    response_modalities=["TEXT", "IMAGE"]
                ),
            ),
            timeout=90,
        )

        for part in (response.parts or []):
            if part.inline_data is not None:
                await update.message.reply_photo(
                    photo=io.BytesIO(part.inline_data.data),
                    caption="Готово! 🎨",
                )
                return

        await update.message.reply_text(
            "Модель не вернула картинку. Попробуй другое описание."
        )
    except Exception as exc:
        log.exception("Image generation failed: %s", exc)
        await update.message.reply_text(
            "Не получилось создать изображение. Возможно, модель генерации "
            "недоступна для этого API-ключа или временно перегружена."
        )


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    await msg.reply_text("📸 Изучаю фото…")
    try:
        photo_file = await msg.photo[-1].get_file()
        raw = await photo_file.download_as_bytearray()

        prompt = (
            "Прочитай изображение. Если это учебная задача, перепиши условие, "
            "реши и объясни по шагам. Если это не задача — опиши изображение. "
            "Если текст неразборчив, сообщи об этом. Ответь по-русски."
        )
        if msg.caption:
            prompt += "\nКомментарий пользователя: " + msg.caption

        response = await ask_gemini(
            [
                prompt,
                types.Part.from_bytes(
                    data=bytes(raw), mime_type="image/jpeg"
                ),
            ]
        )
        await msg.reply_text((response.text or "Не удалось разобрать фото.")[:4000])
    except Exception as exc:
        log.exception("Photo analysis failed: %s", exc)
        await msg.reply_text(
            "Не удалось обработать фото. Попробуй отправить его ещё раз."
        )


def looks_like_image_request(text: str) -> bool:
    words = (
        "нарисуй", "создай картинку", "создай фото", "сгенерируй картинку",
        "сгенерируй фото", "сделай картинку", "сделай фото",
        "хочу картинку", "любую картинку", "картинку любую",
    )
    lowered = text.lower()
    return any(word in lowered for word in words)


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user_text = (msg.text or "").strip()

    if user_text == "🧠 ИИ":
        await msg.reply_text("Напиши любой вопрос — продолжу разговор с учётом контекста.")
        return
    if user_text == "📅 Секретарь":
        await msg.reply_text(
            "Сохраняй заметки командой /note текст и ставь напоминания "
            "через /remind. Подробности: /help"
        )
        return
    if user_text == "🎨 Создать фото":
        context.user_data["mode"] = "image"
        await msg.reply_text("Опиши изображение, которое нужно создать.")
        return
    if user_text == "📸 Решить по фото":
        await msg.reply_text("Отправь фото задания — я прочитаю и объясню решение.")
        return
    if user_text == "📝 Мои заметки":
        await notes_cmd(update, context)
        return
    if user_text == "⏰ Мои напоминания":
        await reminders_cmd(update, context)
        return

    if user_text.lower().startswith("запомни:"):
        save_note(update.effective_chat.id, user_text.split(":", 1)[1].strip())
        await msg.reply_text("📝 Сохранил.")
        return

    image_mode = context.user_data.pop("mode", None) == "image"
    if image_mode or looks_like_image_request(user_text):
        await create_image(update, user_text)
        return

    history = context.user_data.setdefault("history", [])
    system_prompt = (
        "Ты Эмиль — дружелюбный русскоязычный ИИ-помощник. "
        "Отвечай естественно, по существу и без лишних вступлений. "
        "Не представляйся заново в каждом сообщении. "
        "Учитывай предыдущие сообщения из переданной истории. "
        "Если пользователь просит создать картинку, не утверждай, что ты "
        "не умеешь: создание изображения выполняется отдельной функцией бота. "
        "Если не знаешь ответ, честно скажи об этом."
    )

    history.append({"role": "user", "parts": [{"text": user_text}]})
    history = history[-12:]
    contents = [system_prompt]
    for item in history:
        contents.append(
            types.Content(
                role=item["role"],
                parts=[types.Part.from_text(text=item["parts"][0]["text"])],
            )
        )

    await msg.chat.send_action("typing")
    try:
        response = await ask_gemini(contents)
        answer = (response.text or "Не удалось получить текстовый ответ.")[:4000]
        history.append({"role": "model", "parts": [{"text": answer}]})
        context.user_data["history"] = history[-12:]
        await msg.reply_text(answer)
    except Exception as exc:
        # Не сохраняем неудачную реплику в историю, чтобы не портить контекст.
        if history and history[-1]["role"] == "user":
            history.pop()
        context.user_data["history"] = history
        log.exception("Gemini text error: %s", exc)
        await msg.reply_text(
            "Сейчас ИИ не смог ответить: сервис модели временно недоступен. "
            "Попробуй ещё раз чуть позже."
        )


async def main():
    global loop
    init_db()
    loop = asyncio.get_running_loop()

    await app.initialize()
    await app.start()
    await app.bot.set_webhook(WEBHOOK_URL + "/webhook")

    asyncio.create_task(reminder_worker())

    threading.Thread(
        target=lambda: server.run(
            host="0.0.0.0",
            port=int(os.environ.get("PORT", 10000)),
            use_reloader=False,
        ),
        daemon=True,
    ).start()

    log.info("Emil started")
    await asyncio.Event().wait()


app.add_handler(CommandHandler("start", start))
app.add_handler(CommandHandler("reset", reset_cmd))
app.add_handler(CommandHandler("help", help_cmd))
app.add_handler(CommandHandler("note", note_cmd))
app.add_handler(CommandHandler("notes", notes_cmd))
app.add_handler(CommandHandler("remind", remind_cmd))
app.add_handler(CommandHandler("reminders", reminders_cmd))
app.add_handler(MessageHandler(filters.PHOTO, photo_handler))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

if __name__ == "__main__":
    asyncio.run(main())
