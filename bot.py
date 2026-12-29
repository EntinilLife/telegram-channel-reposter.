import hashlib
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Update, WebAppInfo
from telegram.constants import ChatType
from telegram.error import TelegramError

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("channel-reposter")
# python-telegram-bot uses httpx; its request URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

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


def verify_telegram_init_data(init_data: str) -> dict:
    if not TOKEN or not init_data:
        raise HTTPException(status_code=401, detail="Откройте приложение через Telegram.")
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = pairs.pop("hash", "")
        if not received_hash:
            raise ValueError("Missing hash")
        data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            raise ValueError("Invalid signature")
        auth_date = int(pairs.get("auth_date", "0"))
        if auth_date < int(time.time()) - 86400 or auth_date > int(time.time()) + 60:
            raise ValueError("Expired init data")
        user = json.loads(pairs["user"])
        return user
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Не удалось подтвердить аккаунт Telegram.")


async def miniapp_user(request: Request) -> int:
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    try:
        return int(user["id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Не удалось определить Telegram ID.")


async def owner_config(user_id: int):
    result = await db_call("get", user_id=user_id)
    if not result.get("ok"):
        if result.get("error") == "not_owner":
            raise HTTPException(status_code=403, detail="Сначала закрепите управление командой /claim в чате с ботом.")
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось получить настройки."))
    return result


async def resolve_channel(raw: str):
    value = (raw or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="Укажите @username или числовой ID канала.")
    try:
        chat = await bot.get_chat(int(value) if value.lstrip("-").isdigit() else value)
    except (TelegramError, ValueError):
        raise HTTPException(status_code=400, detail="Канал не найден. Проверьте @username или ID и добавьте бота администратором.")
    if chat.type != "channel":
        raise HTTPException(status_code=400, detail="Это не Telegram-канал. Укажите канал, а не группу или пользователя.")
    return chat


async def ensure_channel_admin(chat_id: int, destination: bool = False):
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=bot.id)
    except TelegramError:
        raise HTTPException(status_code=400, detail="Бот не видит канал. Добавьте его администратором и повторите.")
    if member.status not in ("administrator", "creator"):
        raise HTTPException(status_code=400, detail="Сначала добавьте бота администратором этого канала.")
    if destination and member.status != "creator" and not getattr(member, "can_post_messages", False):
        raise HTTPException(status_code=400, detail="У бота нет права публиковать сообщения в этом канале.")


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
            "Управляй пересылкой через панель приложения в меню бота.\n\n"
            "Я пересылаю публикации нативной пересылкой Telegram, не копируя их.\n"
            "Для первого запуска закрепи управление командой /claim КОД.\n"
            "Бот должен быть администратором в исходных каналах и иметь право публикации в канале назначения."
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
            await message.reply_text("Управление ботом закреплено за твоим аккаунтом. Открой панель из меню бота.")
        else:
            await message.reply_text("Не удалось закрепить управление: " + str(result.get("error", "ошибка")))
        return

    if command in ("/addsource", "/removesource", "/setdestination"):
        channel_id = parse_channel_id(message, parts)
        if channel_id is None:
            await message.reply_text(
                "Перешли публикацию из канала и ответь на неё этой командой "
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
            reply = {
                "/addsource": f"Канал {channel_id} добавлен в источники.",
                "/removesource": f"Канал {channel_id} удалён из источников.",
                "/setdestination": f"Канал назначения установлен: {channel_id}.",
            }[command]
            await message.reply_text(reply)
        else:
            error = result.get("error")
            reply = "Сначала закрепи управление командой /claim КОД." if error == "not_owner" else "Не удалось изменить настройки: " + str(error)
            await message.reply_text(reply)
        return

    if command == "/settings":
        result = await db_call("get", user_id=user_id)
        if not result.get("ok"):
            await message.reply_text("Нет доступа к настройкам. Сначала выполни /claim КОД.")
            return
        destination = result.get("destination_channel_id") or "не выбран"
        sources = result.get("source_channel_ids") or []
        source_text = "\n".join(f"• {item}" for item in sources) if sources else "пока нет"
        await message.reply_text(f"Канал назначения: {destination}\n\nКаналы-источники:\n{source_text}")
        return

    await message.reply_text("Открой панель управления в меню бота или напиши /help.")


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
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Панель",
                web_app=WebAppInfo(url=f"{PUBLIC_BASE_URL}/app"),
            )
        )
        log.info("Telegram Mini App menu button configured.")
    except TelegramError:
        log.exception("Could not configure Telegram Mini App menu button.")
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


@app.get("/", include_in_schema=False)
async def home():
    return RedirectResponse(url="/app")


@app.get("/app", response_class=HTMLResponse)
async def mini_app():
    with open("app.html", "r", encoding="utf-8") as file:
        return HTMLResponse(file.read())


@app.get("/api/config")
async def api_config(request: Request):
    user_id = await miniapp_user(request)
    result = await owner_config(user_id)
    destination_id = result.get("destination_channel_id")
    sources = result.get("source_channel_ids") or []
    async def describe(channel_id):
        try:
            chat = await bot.get_chat(int(channel_id))
            return {"id": int(channel_id), "title": chat.title or str(channel_id), "username": chat.username}
        except TelegramError:
            return {"id": int(channel_id), "title": str(channel_id), "username": None}
    destination = await describe(destination_id) if destination_id else None
    source_items = [await describe(item) for item in sources]
    return {"ok": True, "destination": destination, "sources": source_items}


@app.post("/api/sources")
async def api_add_source(request: Request):
    user_id = await miniapp_user(request)
    await owner_config(user_id)
    body = await request.json()
    chat = await resolve_channel(str(body.get("channel", "")))
    await ensure_channel_admin(chat.id)
    result = await db_call("add_source", user_id=user_id, channel_id=chat.id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось добавить канал."))
    return {"ok": True, "channel": {"id": chat.id, "title": chat.title or str(chat.id), "username": chat.username}}


@app.delete("/api/sources/{channel_id}")
async def api_remove_source(channel_id: int, request: Request):
    user_id = await miniapp_user(request)
    await owner_config(user_id)
    result = await db_call("remove_source", user_id=user_id, channel_id=channel_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось удалить канал."))
    return {"ok": True}


@app.put("/api/destination")
async def api_set_destination(request: Request):
    user_id = await miniapp_user(request)
    await owner_config(user_id)
    body = await request.json()
    chat = await resolve_channel(str(body.get("channel", "")))
    await ensure_channel_admin(chat.id, destination=True)
    result = await db_call("set_destination", user_id=user_id, channel_id=chat.id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось выбрать канал."))
    return {"ok": True, "destination": {"id": chat.id, "title": chat.title or str(chat.id), "username": chat.username}}


@app.get("/api/check")
async def api_check(request: Request):
    user_id = await miniapp_user(request)
    result = await owner_config(user_id)
    checks = []
    destination = result.get("destination_channel_id")
    sources = result.get("source_channel_ids") or []
    for channel_id, is_destination in [(item, False) for item in sources] + ([(destination, True)] if destination else []):
        try:
            chat = await bot.get_chat(int(channel_id))
            member = await bot.get_chat_member(chat_id=int(channel_id), user_id=bot.id)
            admin = member.status in ("administrator", "creator")
            can_post = member.status == "creator" or bool(getattr(member, "can_post_messages", False))
            checks.append({
                "id": int(channel_id),
                "title": chat.title or str(channel_id),
                "ok": admin and (can_post if is_destination else True),
                "role": "назначение" if is_destination else "источник",
                "detail": "Права в порядке" if admin and (can_post if is_destination else True) else ("Нет права публикации" if is_destination and admin else "Бот должен быть администратором"),
            })
        except TelegramError:
            checks.append({"id": int(channel_id), "title": str(channel_id), "ok": False, "role": "назначение" if is_destination else "источник", "detail": "Канал недоступен для бота"})
    return {"ok": True, "checks": checks}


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
