import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from telegram import Bot, Update
from telegram.error import TelegramError

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("channel-reposter")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
SOURCE_CHANNELS = {
    item.strip() for item in os.getenv("SOURCE_CHANNEL_IDS", "").split(",") if item.strip()
}
DESTINATION_CHANNEL_ID = os.getenv("DESTINATION_CHANNEL_ID", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://telegram-channel-reposter.onrender.com").rstrip("/")

configured = all((TOKEN, WEBHOOK_SECRET, SOURCE_CHANNELS, DESTINATION_CHANNEL_ID, PUBLIC_BASE_URL))
bot = Bot(TOKEN) if TOKEN else None


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not configured or bot is None:
        log.warning("Telegram settings are incomplete; health endpoint is available, webhook is not registered.")
        yield
        return

    await bot.initialize()
    webhook_url = f"{PUBLIC_BASE_URL}/telegram/webhook"
    await bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=["channel_post"],
        drop_pending_updates=False,
    )
    log.info("Webhook registered: %s", webhook_url)
    try:
        yield
    finally:
        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except TelegramError:
            log.exception("Could not remove webhook")
        await bot.shutdown()


app = FastAPI(title="Telegram Channel Native Reposter", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True, "configured": configured, "service": "telegram-channel-reposter"}


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if not configured or bot is None:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured")
    if x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    update = Update.de_json(await request.json(), bot)
    if update.channel_post:
        post = update.channel_post
        source_id = str(post.chat.id)
        if source_id in SOURCE_CHANNELS:
            try:
                # Native Telegram forward preserves the original post attribution.
                await bot.forward_message(
                    chat_id=DESTINATION_CHANNEL_ID,
                    from_chat_id=post.chat.id,
                    message_id=post.message_id,
                )
                log.info("Forwarded %s/%s", source_id, post.message_id)
            except TelegramError:
                log.exception("Forward failed for %s/%s", source_id, post.message_id)
                raise HTTPException(status_code=502, detail="Telegram forward failed")
    return {"ok": True}
