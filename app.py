import os
import asyncio
import threading
import logging

from flask import Flask, request
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters
)
from google import genai

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ["9204990021:AAEi4Vo1K9XEKDDj-dmHOT6LLgzV4YOttpg"]
GEMINI_KEY = os.environ["AQ.Ab8RN6Jduc0FCZghDHvn9W4o1D2ImLw6w6Zw8Ss8lY7IsVaR_w"]
WEBHOOK_URL = os.environ["WEBHOOK_URL"].rstrip("/")

client = genai.Client(api_key=GEMINI_KEY)
server = Flask(__name__)

bot = Application.builder().token(TOKEN).build()
loop = None


@server.get("/")
def home():
    return "AI Bot is alive!"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Я умный ИИ-помощник! 🤖\nЗадавай любые вопросы."
    )


async def answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    question = update.message.text

    try:
        response = await asyncio.to_thread(
            client.models.generate_content,
            model="gemini-2.5-flash",
            contents=question
        )

        await update.message.reply_text(
            (response.text or "Не удалось ответить.")[:4000]
        )

    except Exception:
        logging.exception("AI error")
        await update.message.reply_text("Произошла ошибка. Попробуй позже.")


bot.add_handler(CommandHandler("start", start))
bot.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, answer))


@server.post("/webhook")
def webhook():
    logging.info("TELEGRAM UPDATE RECEIVED")

    data = request.get_json(force=True)
    update = Update.de_json(data, bot.bot)

    asyncio.run_coroutine_threadsafe(
        bot.process_update(update), loop
    )

    return "OK"



    try:
        future.result(timeout=50)
        return "OK"
    except Exception:
        logging.exception("Webhook error")
        return "Error", 500


async def main():
    global loop
    loop = asyncio.get_running_loop()

    await bot.initialize()
    await bot.start()

    await bot.bot.set_webhook(WEBHOOK_URL + "/webhook")

    threading.Thread(
        target=lambda: server.run(
            host="0.0.0.0",
            port=int(os.environ.get("PORT", 10000)),
            use_reloader=False
        ),
        daemon=True
    ).start()

    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
