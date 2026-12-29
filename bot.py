import logging
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from telegram import Bot, Update
from telegram.constants import ChatType
from telegram.error import TelegramError

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("channel-reposter")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://telegram-channel-reposter.onrender.com").rstrip("/")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "")
SUPABASE_BOT_SECRET = os.getenv("SUPABASE_BOT_SECRET", "")
BOOTSTRAP_CODE = os.getenv("BOOTSTRAP_CODE", "")
configured = all((TOKEN, WEBHOOK_SECRET, PUBLIC_BASE_URL, SUPABASE_URL, SUPABASE_ANON_KEY, SUPABASE_BOT_SECRET, BOOTSTRAP_CODE))
bot = Bot(TOKEN) if TOKEN else None
http: httpx.AsyncClient | None = None


async def db_call(action: str, user_id: int | None = None, channel_id: int | None = None):
    if http is None:
        raise RuntimeError("Database client is not initialized")
    response = await http.post(
        f"{SUPABASE_URL}/rest/v1/rpc/channel_bot_api",
        headers={
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "p_secret": SUPABASE_BOT_SECRET,
            "p_action": action,
            "p_user_id": user_id,
            "p_channel_id": channel_id,
        },
        timeout=15,
    )
    response.raise_for_status()
    return response.json()


def channel_id_from_message(message):
    if message is None:
        return None
    origin = getattr(message, "forward_origin", None)
    if origin is not None and getattr(origin, "type", None) == "channel":
        chat = getattr(origin, "chat", None)
        if chat is not None:
            return int(chat.id)
    return None


def parse_channel_id(message, command_parts):
    if len(command_parts) > 1:
        raw = command_parts[1].strip()
        if raw.lstrip("-").isdigit():
            return int(raw)
    if message.reply_to_message:
        forwarded_id = channel_id_from_message(message.reply_to_message)
        if forwarded_id is not None:
            return forwarded_id
    return channel_id_from_message(message)


async def handle_private_message(message):
    if bot is None or message.chat.type != ChatType.PRIVATE:
        return
    text = (message.text or "").strip()
    if not text.startswith("/"):
        if channel_id_from_message(message) is not None:
            await message.reply_text(
                "Вижу пересланную публикацию. Чтобы добавить её канал-источник, ответь на неё командой /addsource. "
                "Чтобы выбрать канал назначения, ответь командой /setdestination."
            )
        return

    parts = text.split()
    command = parts[0].split("@")[0].lower()
    user_id = message.from_user.id if message.from_user else None
    if user_id is None:
        return

    if command in ("/start", "/help"):
        await message.reply_text(
            "Я пересылаю публикации нативной пересылкой Telegram, не копируя их.\n\n"
            "Сначала закрепи управление командой /claim КОД. Код выдан владельцу бота.\n"
            "Затем добавляй источники и выбирай назначение:\n"
            "/addsource — ответом на пересланный пост или с ID канала\n"
            "/removesource — удалить источник\n"
            "/setdestination — выбрать канал назначения\n"
            "/settings — показать настройки\n"
            "/id — показать твой Telegram ID\n"
            "/help — помощь\n\n"
            "Бот должен быть администратором в исходных каналах и иметь право публиковать в канале назначения."
        )
        return

    if command == "/id":
        await message.reply_text(f"Твой Telegram ID: {user_id}")
        return

    if command == "/claim":
        if len(parts) != 2 or parts[1] != BOOTSTRAP_CODE:
            await message.reply_text("Неверный код привязки.")
            return
        result = await db_call("claim", user_id=user_id)
        if result.get("ok"):
            await message.reply_text("Управление ботом закреплено за твоим аккаунтом. Теперь настрой каналы через /help.")
        else:
            await message.reply_text("Не удалось закрепить управление: " + str(result.get("error", "ошибка")))
        return

    if command in ("/addsource", "/removesource", "/setdestination"):
        channel_id = parse_channel_id(message, parts)
        if channel_id is None:
            await message.reply_text(
                "Не удалось определить канал. Перешли публикацию из канала и ответь на неё этой командой "
                "или укажи числовой ID: /" + command[1:] + " -1001234567890"
            )
            return
        action = {
            "/addsource": "add_source",
            "/removesource": "remove_source",
            "/setdestination": "set_destination",
        }[command]
        result = await db_call(action, user_id=user_id, channel_id=channel_id)
        if result.get("ok"):
            if command == "/addsource":
                reply = f"Канал {channel_id} добавлен в источники."
            elif command == "/removesource":
                reply = f"Канал {channel_id} удалён из источников."
            else:
                reply = f"Канал назначения установлен: {channel_id}."
            await message.reply_text(reply)
        else:
            error = result.get("error")
            if error == "not_owner":
                reply = "Сначала закрепи управление командой /claim КОД в личном чате с ботом."
            else:
                reply = "Не удалось изменить настройки: " + str(error)
            await message.reply_text(reply)
        return

    if command == "/settings":
        result = await db_call("get", user_id=user_id)
        if not result.get("ok"):
            await message.reply_text(
                "Нет доступа к настройкам. Сначала выполни /claim КОД в личном чате с ботом."
            )
            return
        destination = result.get("destination_channel_id") or "не выбран"
        sources = result.get("source_channel_ids") or []
        source_text = "\n".join(f"• {item}" for item in sources) if sources else "пока нет"
        await message.reply_text(
            f"Канал назначения: {destination}\n\nКаналы-источники:\n{source_text}"
        )
        return

    await message.reply_text("Неизвестная команда. Напиши /help.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http
    if not configured or bot is None:
        log.warning("Configuration incomplete; health endpoint is available, webhook is not registered.")
        yield
        return

    http = httpx.AsyncClient()
    await bot.initialize()
    webhook_url = f"{PUBLIC_BASE_URL}/telegram/webhook"
    await bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=["message", "channel_post"],
        drop_pending_updates=False,
    )
    log.info("Telegram webhook registered.")
    try:
        yield
    finally:
        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except TelegramError:
            log.exception("Could not remove webhook")
        await bot.shutdown()
        await http.aclose()
        http = None


app = FastAPI(title="Telegram Channel Native Reposter", lifespan=lifespan)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "configured": configured,
        "database": bool(SUPABASE_URL and SUPABASE_ANON_KEY and SUPABASE_BOT_SECRET),
        "service": "telegram-channel-reposter",
    }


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
    if update.message:
        try:
            await handle_private_message(update.message)
        except Exception:
            log.exception("Private command handler failed")
            raise HTTPException(status_code=500, detail="Command processing failed")
    elif update.channel_post:
        post = update.channel_post
        try:
            settings = await db_call("forward_config")
            if not settings.get("ok"):
                raise RuntimeError("Could not read channel settings")
            source_ids = {int(item) for item in settings.get("source_channel_ids", [])}
            destination = settings.get("destination_channel_id")
            if post.chat.id in source_ids and destination:
                await bot.forward_message(
                    chat_id=int(destination),
                    from_chat_id=post.chat.id,
                    message_id=post.message_id,
                )
                log.info("Native forward completed for source channel %s", post.chat.id)
        except Exception:
            log.exception("Channel post processing failed")
            raise HTTPException(status_code=502, detail="Forwarding failed")
    return {"ok": True}
