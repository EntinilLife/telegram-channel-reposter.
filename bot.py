import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

import httpx
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, MenuButtonWebApp, Update, WebAppInfo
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
ADMIN_IDS = {int(value.strip()) for value in os.getenv("ADMIN_IDS", "").split(",") if value.strip().isdigit()}
CONFIG_OWNER_ID = int(os.getenv("CONFIG_OWNER_ID", "709336244") or "709336244")
OWNER_IDS = {709336244, CONFIG_OWNER_ID}
SUBSCRIPTION_STARS = int(os.getenv("SUBSCRIPTION_STARS", "360") or "360")
SUBSCRIPTION_DAILY_LIMIT = 50
SUBSCRIPTION_PERIOD = 2592000
configured = all((TOKEN, WEBHOOK_SECRET, PUBLIC_BASE_URL, SUPABASE_URL, SUPABASE_ANON_KEY, SUPABASE_BOT_SECRET, BOOTSTRAP_CODE))
bot = Bot(TOKEN) if TOKEN else None
http: httpx.AsyncClient | None = None

# One active broadcast per service process; progress is exposed only to the owner.
broadcast_state: dict = {"job_id": None, "status": "idle", "total": 0, "sent": 0, "failed": 0, "current": 0, "started_at": None, "finished_at": None, "last_error": None}
broadcast_lock = asyncio.Lock()


async def db_call(
    action: str,
    user_id: int | None = None,
    channel_id: int | None = None,
    route_id: str | None = None,
    route_name: str | None = None,
):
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
            "p_route_id": route_id,
            "p_route_name": route_name,
        },
        timeout=15,
    )
    response.raise_for_status()
    return response.json()

async def subscription_call(
    action: str,
    user_id: int | None = None,
    charge_id: str | None = None,
    expires_at: datetime | None = None,
    stars: int | None = None,
    invoice_payload: str | None = None,
    timeout: float = 15,
):
    if http is None:
        raise RuntimeError("Database client is not initialized")
    response = await http.post(
        f"{SUPABASE_URL}/rest/v1/rpc/channel_bot_subscription_api",
        headers={
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "p_secret": SUPABASE_BOT_SECRET,
            "p_action": action,
            "p_user_id": user_id,
            "p_charge_id": charge_id,
            "p_expires_at": expires_at.isoformat() if expires_at else None,
            "p_stars": stars,
            "p_invoice_payload": invoice_payload,
        },
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()


async def terms_call(action: str, user_id: int, timeout: float = 10):
    if http is None:
        raise RuntimeError("Database client is not initialized")
    response = await http.post(
        f"{SUPABASE_URL}/rest/v1/rpc/channel_bot_terms_api",
        headers={"apikey": SUPABASE_ANON_KEY, "Authorization": f"Bearer {SUPABASE_ANON_KEY}", "Content-Type": "application/json"},
        json={"p_secret": SUPABASE_BOT_SECRET, "p_action": action, "p_user_id": user_id},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()


def subscription_terms_text() -> str:
    return (
        "Условия подписки на пересылку\n\n"
        f"• Стоимость: {SUBSCRIPTION_STARS} ⭐ за 30 дней.\n"
        "• Подписка автоматически продлевается каждые 30 дней с оплатой в Telegram Stars.\n"
        f"• Лимит: до {SUBSCRIPTION_DAILY_LIMIT} пересланных сообщений в сутки.\n"
        "• Автопродление можно отключить в Панели; оплаченный период сохранится до даты окончания.\n"
        "• Работа зависит от доступности Telegram, прав бота и ограничений исходных каналов; защищённые публикации могут не пересылаться.\n"
        "• По вопросам оплаты и возврата напишите /paysupport. Запросы рассматривает владелец сервиса."
    )


def make_subscription_payload(user_id: int) -> str:
    issued = str(int(time.time()))
    base = f"sub1:{user_id}:{issued}"
    signature = hmac.new(SUPABASE_BOT_SECRET.encode(), base.encode(), hashlib.sha256).hexdigest()[:24]
    return f"{base}:{signature}"


def parse_subscription_payload(payload: str):
    try:
        version, raw_user_id, issued, signature = payload.split(":")
        if version != "sub1":
            return None
        base = f"{version}:{raw_user_id}:{issued}"
        expected = hmac.new(SUPABASE_BOT_SECRET.encode(), base.encode(), hashlib.sha256).hexdigest()[:24]
        if not hmac.compare_digest(expected, signature):
            return None
        return int(raw_user_id)
    except (ValueError, TypeError):
        return None


async def create_subscription_invoice(user_id: int) -> str:
    payload = make_subscription_payload(user_id)
    return await bot.create_invoice_link(
        title="Подписка на пересылку",
        description=f"До {SUBSCRIPTION_DAILY_LIMIT} пересылок в день, автопродление каждые 30 дней.",
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice("30 дней доступа", SUBSCRIPTION_STARS)],
        subscription_period=SUBSCRIPTION_PERIOD,
    )


async def cancel_star_subscription(user_id: int, charge_id: str, is_canceled: bool = True):
    if http is None:
        raise RuntimeError("Telegram API client is not initialized")
    response = await http.post(
        f"https://api.telegram.org/bot{TOKEN}/editUserStarSubscription",
        json={"user_id": user_id, "telegram_payment_charge_id": charge_id, "is_canceled": is_canceled},
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "Telegram не смог отменить автопродление"))
    return True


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


def require_owner(user_id: int) -> None:
    if user_id not in OWNER_IDS:
        raise HTTPException(status_code=403, detail="Управлять пользователями может только владелец бота.")


async def user_config(user_id: int):
    access = await subscription_call("access", user_id=user_id)
    if not access.get("ok"):
        raise HTTPException(status_code=403, detail="Доступ заблокирован. Обратитесь к владельцу бота.")
    if not access.get("can_forward"):
        raise HTTPException(status_code=402, detail="Для работы нужна активная подписка Telegram Stars.")
    result = await db_call("get", user_id=user_id)
    if not result.get("ok"):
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
    if message.successful_payment:
        payment = message.successful_payment
        payload_user_id = parse_subscription_payload(payment.invoice_payload)
        if payload_user_id != (message.from_user.id if message.from_user else None) or payment.currency != "XTR" or payment.total_amount != SUBSCRIPTION_STARS:
            log.error("Rejected unexpected Stars payment payload/user/amount")
            await message.reply_text("Платёж получен, но его данные не прошли проверку. Напишите владельцу бота.")
            return
        expires = payment.subscription_expiration_date
        if expires is None:
            expires = datetime.now(timezone.utc) + timedelta(seconds=SUBSCRIPTION_PERIOD)
        elif not isinstance(expires, datetime):
            expires = datetime.fromtimestamp(int(expires), timezone.utc)
        elif expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        result = await subscription_call(
            "activate_payment",
            user_id=payload_user_id,
            charge_id=payment.telegram_payment_charge_id,
            expires_at=expires,
            stars=payment.total_amount,
            invoice_payload=payment.invoice_payload,
        )
        if result.get("ok"):
            await message.reply_text(
                "Подписка активирована!\n"
                f"Доступ до: {expires.astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M UTC')}\n"
                f"Лимит: {SUBSCRIPTION_DAILY_LIMIT} пересылок в сутки. Автопродление включено."
            )
        else:
            log.error("Could not activate paid subscription for user %s: %s", payload_user_id, result)
            await message.reply_text("Платёж прошёл, но активация не удалась. Напишите владельцу бота.")
        return
    text = (message.text or "").strip()
    if not text.startswith("/"):
        source_id = channel_id_from_message(message)
        if source_id is not None:
            origin = getattr(message, "forward_origin", None)
            source_chat = getattr(origin, "chat", None) if origin is not None else None
            source_title = getattr(source_chat, "title", None) or "Закрытый канал"
            await message.reply_text(
                f"Канал: {source_title}\nID: `{source_id}`\n\n"
                "Скопируй ID и вставь его в поле источника в Панели."
            , parse_mode="Markdown")
        return

    parts = text.split()
    command = parts[0].split("@")[0].lower()
    user_id = message.from_user.id if message.from_user else None
    if user_id is None:
        return
    if command == "/id":
        await message.reply_text(f"Твой Telegram ID: {user_id}")
        return

    if command == "/terms":
        await message.reply_text(subscription_terms_text())
        return

    if command == "/paysupport":
        if CONFIG_OWNER_ID > 0:
            sender = message.from_user
            who = f"@{sender.username}" if sender and sender.username else str(user_id)
            await bot.send_message(
                chat_id=CONFIG_OWNER_ID,
                text=f"Запрос по оплате Telegram Stars\nПользователь: {who}\nTelegram ID: {user_id}\nОтветьте пользователю в Telegram."
            )
        await message.reply_text("Запрос по оплате передан владельцу сервиса. Приложите ID платежа, если он есть.")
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

    access = await subscription_call("access", user_id=user_id)
    if not access.get("ok"):
        await message.reply_text("Доступ заблокирован. Обратитесь к владельцу бота.")
        return

    if command == "/agree":
        if access.get("owner_granted"):
            await message.reply_text("Для вашего аккаунта подписка не требуется.")
            return
        accepted = await terms_call("accept", user_id)
        if not accepted.get("ok"):
            await message.reply_text("Не удалось сохранить согласие с условиями. Попробуйте ещё раз.")
            return
        if access.get("can_forward"):
            if access.get("subscription_cancelled") and access.get("last_payment_charge_id"):
                await cancel_star_subscription(user_id, access["last_payment_charge_id"], is_canceled=False)
                await subscription_call("mark_cancelled", user_id=user_id, invoice_payload="false")
                await message.reply_text("Условия приняты. Автопродление снова включено.")
            else:
                await message.reply_text("Условия приняты. Ваша подписка уже активна.")
            return
        invoice_url = await create_subscription_invoice(user_id)
        await message.reply_text(
            f"Условия приняты. Подписка: {SUBSCRIPTION_STARS} ⭐ за 30 дней, до {SUBSCRIPTION_DAILY_LIMIT} пересылок в сутки.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Оплатить ⭐", url=invoice_url)]])
        )
        return

    if command == "/subscribe":
        if access.get("owner_granted"):
            await message.reply_text("Для вашего аккаунта подписка не требуется — доступ выдан владельцем.")
            return
        terms = await terms_call("get", user_id)
        if not terms.get("accepted"):
            await message.reply_text("Перед оплатой ознакомьтесь с условиями: /terms. Затем отправьте /agree.")
            return
        if access.get("can_forward"):
            if access.get("subscription_cancelled") and access.get("last_payment_charge_id"):
                await cancel_star_subscription(user_id, access["last_payment_charge_id"], is_canceled=False)
                await subscription_call("mark_cancelled", user_id=user_id, invoice_payload="false")
                await message.reply_text("Автопродление снова включено. Подписка уже активна.")
            else:
                await message.reply_text("Подписка уже активна. Новое списание не требуется.")
            return
        invoice_url = await create_subscription_invoice(user_id)
        await message.reply_text(
            f"Подписка на 30 дней — {SUBSCRIPTION_STARS} ⭐\n"
            f"До {SUBSCRIPTION_DAILY_LIMIT} пересылок в сутки. Автопродление включено.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Оплатить ⭐", url=invoice_url)]])
        )
        return

    if command == "/start":
        if access.get("can_forward"):
            await message.reply_text("Нажимай «Панель» и подключай свои каналы.")
        elif access.get("owner_granted"):
            await message.reply_text("Открой «Панель» в меню бота.")
        else:
            terms = await terms_call("get", user_id)
            if not terms.get("accepted"):
                await message.reply_text("Для запуска пересылки нужна подписка. Сначала ознакомьтесь с условиями командой /terms, затем отправьте /agree.")
            else:
                invoice_url = await create_subscription_invoice(user_id)
                await message.reply_text(
                    f"Для запуска пересылки нужна подписка.\n\n"
                    f"{SUBSCRIPTION_STARS} ⭐ за 30 дней · до {SUBSCRIPTION_DAILY_LIMIT} пересылок в сутки.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Оформить подписку ⭐", url=invoice_url)]])
                )
        return

    if not access.get("can_forward") and command not in ("/help", "/id", "/addsource"):
        await message.reply_text(
            f"Подписка не активна. Оформи её командой /subscribe — {SUBSCRIPTION_STARS} ⭐ за 30 дней."
        )
        return

    if command == "/help":
        await message.reply_text(
            "Управляй пересылкой через панель приложения в меню бота.\n\n"
            "Я пересылаю публикации нативной пересылкой Telegram, не копируя их.\n"
            "Бот должен быть администратором в исходных каналах и иметь право публикации в канале назначения.\n"
            "Условия оплаты: /terms · Поддержка платежей: /paysupport."
        )
        return

    if command == "/addsource":
        source_id = parse_channel_id(message, parts)
        if source_id is not None:
            await message.reply_text(
                f"ID закрытого канала: {source_id}\n\n"
                "Добавьте бота администратором этого канала, затем откройте Панель, "
                "выберите нужную связку и вставьте этот ID в поле источника."
            )
        else:
            await message.reply_text(
                "Чтобы узнать ID закрытого канала:\n"
                "1. Перешлите любую публикацию из него мне в личные сообщения.\n"
                "2. Ответьте на пересланное сообщение командой /addsource.\n"
                "3. Вставьте полученный ID в поле источника в Панели.\n\n"
                "Бот должен быть добавлен администратором в закрытый канал."
            )
        return

    if command in ("/removesource", "/setdestination"):
        await message.reply_text(
            "Настройка отдельных связок находится в Панели. Открой меню бота → «Панель»."
        )
        return

    if command == "/settings":
        result = await db_call("get", user_id=user_id)
        if not result.get("ok"):
            await message.reply_text("Нет доступа к настройкам. Сначала выполни /claim КОД.")
            return
        routes = result.get("routes") or []
        if not routes:
            await message.reply_text("Связок пока нет. Создай их в панели приложения.")
            return
        lines = []
        for route in routes:
            destination = route.get("destination_channel_id") or "не выбран"
            sources = route.get("source_channel_ids") or []
            lines.append(
                f"{route.get('name')}:\nНазначение: {destination}\nИсточники: "
                + (", ".join(str(item) for item in sources) if sources else "не добавлены")
            )
        await message.reply_text("\n\n".join(lines))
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
        allowed_updates=["message", "channel_post", "pre_checkout_query", "subscription"],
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
        # Keep the webhook registered across Render restarts/rolling deploys.
        # An old instance deleting it during shutdown can disable the new instance.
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
        html = file.read()
    # Prevent Telegram WebView and browsers from keeping an outdated Mini App shell.
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/api/config")
async def api_config(request: Request):
    user_id = await miniapp_user(request)
    access = await subscription_call("access", user_id=user_id)
    if not access.get("ok"):
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")
    subscription = {
        "owner_granted": bool(access.get("owner_granted")),
        "can_forward": bool(access.get("can_forward")),
        "subscription_until": access.get("subscription_until"),
        "subscription_cancelled": bool(access.get("subscription_cancelled")),
        "daily_limit": access.get("daily_limit"),
        "daily_used": access.get("daily_used", 0),
        "stars_price": SUBSCRIPTION_STARS,
        "terms_accepted": bool((await terms_call("get", user_id)).get("accepted")),
    }
    if not access.get("can_forward"):
        return {"ok": True, "user_id": user_id, "routes": [], "subscription": subscription}
    result = await db_call("get", user_id=user_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось получить настройки."))

    async def describe(channel_id):
        if not channel_id:
            return None
        try:
            chat = await bot.get_chat(int(channel_id))
            return {"id": int(channel_id), "title": chat.title or str(channel_id), "username": chat.username}
        except TelegramError:
            return {"id": int(channel_id), "title": str(channel_id), "username": None}

    routes = []
    for route in result.get("routes") or []:
        destination = await describe(route.get("destination_channel_id"))
        sources = []
        for channel_id in route.get("source_channel_ids") or []:
            item = await describe(channel_id)
            if item:
                sources.append(item)
        routes.append({
            "id": route["id"],
            "name": route.get("name") or "Связка",
            "destination": destination,
            "sources": sources,
        })
    return {"ok": True, "user_id": user_id, "routes": routes, "subscription": subscription}


@app.post("/api/subscription/accept-terms")
async def api_subscription_accept_terms(request: Request):
    user_id = await miniapp_user(request)
    access = await subscription_call("access", user_id=user_id)
    if not access.get("ok"):
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")
    if access.get("owner_granted"):
        return {"ok": True, "accepted": True}
    result = await terms_call("accept", user_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail="Не удалось сохранить согласие с условиями.")
    return {"ok": True, "accepted": True}


@app.post("/api/subscription/invoice")
async def api_subscription_invoice(request: Request):
    user_id = await miniapp_user(request)
    access = await subscription_call("access", user_id=user_id)
    if not access.get("ok"):
        raise HTTPException(status_code=403, detail="Доступ заблокирован.")
    if access.get("owner_granted"):
        raise HTTPException(status_code=400, detail="Подписка для вашего аккаунта не требуется.")
    terms = await terms_call("get", user_id)
    if not terms.get("accepted"):
        raise HTTPException(status_code=400, detail="Сначала прочитайте и примите условия подписки.")
    if access.get("can_forward"):
        raise HTTPException(status_code=409, detail="Подписка уже активна. Используйте возобновление автопродления, если оно было отключено.")
    invoice_url = await create_subscription_invoice(user_id)
    return {"ok": True, "invoice_url": invoice_url, "stars": SUBSCRIPTION_STARS}


@app.post("/api/subscription/cancel")
async def api_subscription_cancel(request: Request):
    user_id = await miniapp_user(request)
    access = await subscription_call("access", user_id=user_id)
    if not access.get("ok") or access.get("owner_granted"):
        raise HTTPException(status_code=403, detail="Нет активной платной подписки.")
    charge_id = access.get("last_payment_charge_id")
    if not charge_id or not access.get("can_forward"):
        raise HTTPException(status_code=400, detail="Активное автопродление не найдено.")
    await cancel_star_subscription(user_id, charge_id)
    await subscription_call("mark_cancelled", user_id=user_id)
    return {"ok": True}


@app.post("/api/subscription/resume")
async def api_subscription_resume(request: Request):
    user_id = await miniapp_user(request)
    access = await subscription_call("access", user_id=user_id)
    if not access.get("ok") or access.get("owner_granted") or not access.get("can_forward"):
        raise HTTPException(status_code=403, detail="Нет активной платной подписки.")
    if not access.get("subscription_cancelled"):
        raise HTTPException(status_code=400, detail="Автопродление уже включено.")
    charge_id = access.get("last_payment_charge_id")
    if not charge_id:
        raise HTTPException(status_code=400, detail="Не найдена подписка для возобновления.")
    await cancel_star_subscription(user_id, charge_id, is_canceled=False)
    await subscription_call("mark_cancelled", user_id=user_id, invoice_payload="false")
    return {"ok": True}


@app.post("/api/routes")
async def api_create_route(request: Request):
    user_id = await miniapp_user(request)
    await user_config(user_id)
    body = await request.json()
    result = await db_call("create_route", user_id=user_id, route_name=str(body.get("name", "")))
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось создать связку."))
    return {"ok": True, "route": result.get("route")}


@app.delete("/api/routes/{route_id}")
async def api_delete_route(route_id: str, request: Request):
    user_id = await miniapp_user(request)
    await user_config(user_id)
    result = await db_call("delete_route", user_id=user_id, route_id=route_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось удалить связку."))
    return {"ok": True}


@app.put("/api/routes/{route_id}/destination")
async def api_set_route_destination(route_id: str, request: Request):
    user_id = await miniapp_user(request)
    await user_config(user_id)
    body = await request.json()
    chat = await resolve_channel(str(body.get("channel", "")))
    await ensure_channel_admin(chat.id, destination=True)
    result = await db_call("set_route_destination", user_id=user_id, channel_id=chat.id, route_id=route_id)
    if not result.get("ok"):
        errors = {
            "destination_is_source": "Канал назначения не может одновременно быть источником этой связки.",
            "route_not_found": "Связка не найдена.",
        }
        raise HTTPException(status_code=400, detail=errors.get(result.get("error"), result.get("error", "Не удалось сохранить канал.")))
    return {"ok": True, "destination": {"id": chat.id, "title": chat.title or str(chat.id), "username": chat.username}}


@app.post("/api/routes/{route_id}/sources")
async def api_add_route_source(route_id: str, request: Request):
    user_id = await miniapp_user(request)
    await user_config(user_id)
    body = await request.json()
    chat = await resolve_channel(str(body.get("channel", "")))
    await ensure_channel_admin(chat.id)
    result = await db_call("add_route_source", user_id=user_id, channel_id=chat.id, route_id=route_id)
    if not result.get("ok"):
        errors = {
            "source_already_assigned": "Этот источник уже включён в другую связку. Один источник может вести только в один канал назначения.",
            "destination_is_source": "Канал назначения нельзя добавить как источник.",
            "route_not_found": "Связка не найдена.",
        }
        raise HTTPException(status_code=400, detail=errors.get(result.get("error"), result.get("error", "Не удалось добавить источник.")))
    return {"ok": True, "channel": {"id": chat.id, "title": chat.title or str(chat.id), "username": chat.username}}


@app.delete("/api/routes/{route_id}/sources/{channel_id}")
async def api_remove_route_source(route_id: str, channel_id: int, request: Request):
    user_id = await miniapp_user(request)
    await user_config(user_id)
    result = await db_call("remove_route_source", user_id=user_id, channel_id=channel_id, route_id=route_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось удалить источник."))
    return {"ok": True}


@app.get("/api/check")
async def api_check(request: Request):
    user_id = await miniapp_user(request)
    result = await user_config(user_id)
    checks = []
    for route in result.get("routes") or []:
        route_name = route.get("name") or "Связка"
        destination = route.get("destination_channel_id")
        sources = route.get("source_channel_ids") or []
        items = [(item, False) for item in sources]
        if destination:
            items.append((destination, True))
        for channel_id, is_destination in items:
            try:
                chat = await bot.get_chat(int(channel_id))
                member = await bot.get_chat_member(chat_id=int(channel_id), user_id=bot.id)
                admin = member.status in ("administrator", "creator")
                can_post = member.status == "creator" or bool(getattr(member, "can_post_messages", False))
                ok = admin and (can_post if is_destination else True)
                checks.append({
                    "id": int(channel_id),
                    "title": chat.title or str(channel_id),
                    "route": route_name,
                    "ok": ok,
                    "role": "назначение" if is_destination else "источник",
                    "detail": "Права в порядке" if ok else ("Нет права публикации" if is_destination and admin else "Бот должен быть администратором"),
                })
            except TelegramError:
                checks.append({
                    "id": int(channel_id), "title": str(channel_id), "route": route_name,
                    "ok": False, "role": "назначение" if is_destination else "источник",
                    "detail": "Канал недоступен для бота",
                })
    return {"ok": True, "checks": checks}


@app.get("/api/users")
async def api_list_users(request: Request):
    user_id = await miniapp_user(request)
    require_owner(user_id)
    result = await subscription_call("list_users", user_id=user_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось получить пользователей."))
    return {"ok": True, "users": result.get("users", [])}


@app.post("/api/users")
async def api_add_user(request: Request):
    user_id = await miniapp_user(request)
    require_owner(user_id)
    body = await request.json()
    try:
        target_id = int(body.get("user_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Укажите числовой Telegram ID.")
    prior_access = await subscription_call("access", user_id=target_id)
    if (
        prior_access.get("ok")
        and not prior_access.get("owner_granted")
        and prior_access.get("can_forward")
        and not prior_access.get("subscription_cancelled")
        and prior_access.get("last_payment_charge_id")
    ):
        await cancel_star_subscription(target_id, prior_access["last_payment_charge_id"])
        await subscription_call("mark_cancelled", user_id=target_id)
    result = await db_call("add_user", user_id=user_id, channel_id=target_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось добавить пользователя."))
    granted = await subscription_call("grant_user", user_id=user_id, invoice_payload=str(target_id))
    if not granted.get("ok"):
        raise HTTPException(status_code=400, detail=granted.get("error", "Не удалось выдать бесплатный доступ."))
    return {"ok": True, "user_id": target_id, "status": "active"}


@app.patch("/api/users/{target_id}")
async def api_set_user_status(target_id: int, request: Request):
    user_id = await miniapp_user(request)
    require_owner(user_id)
    body = await request.json()
    status_value = str(body.get("status", ""))
    if status_value not in ("active", "blocked"):
        raise HTTPException(status_code=400, detail="Недопустимый статус.")
    result = await db_call("set_user_status", user_id=user_id, channel_id=target_id, route_name=status_value)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось изменить доступ."))
    return {"ok": True, "user_id": target_id, "status": status_value}


@app.delete("/api/users/{target_id}")
async def api_delete_user(target_id: int, request: Request):
    user_id = await miniapp_user(request)
    require_owner(user_id)
    result = await db_call("delete_user", user_id=user_id, channel_id=target_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось удалить пользователя."))
    return {"ok": True}


@app.patch("/api/users/{target_id}/subscription")
async def api_manage_user_subscription(target_id: int, request: Request):
    user_id = await miniapp_user(request)
    require_owner(user_id)
    body = await request.json()
    action = str(body.get("action", ""))
    if action not in ("extend", "revoke"):
        raise HTTPException(status_code=400, detail="Недопустимое действие.")
    if action == "revoke":
        users = await subscription_call("list_users", user_id=user_id)
        target = next((item for item in users.get("users", []) if int(item.get("user_id", 0)) == target_id), None)
        if not target:
            raise HTTPException(status_code=404, detail="Пользователь не найден.")
        charge_id = target.get("last_payment_charge_id")
        if charge_id and target.get("subscription_until"):
            try:
                expiry = datetime.fromisoformat(str(target["subscription_until"]).replace("Z", "+00:00"))
            except ValueError:
                expiry = datetime.now(timezone.utc)
            if expiry > datetime.now(timezone.utc):
                await cancel_star_subscription(target_id, charge_id)
    days = 30
    if action == "extend":
        try:
            days = int(body.get("days", 30))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Количество дней должно быть числом.")
        if days < 1 or days > 3650:
            raise HTTPException(status_code=400, detail="Можно добавить от 1 до 3650 дней.")
    result = await subscription_call(
        "extend_subscription" if action == "extend" else "revoke_subscription",
        user_id=user_id,
        invoice_payload=f"{target_id}:{days}" if action == "extend" else str(target_id),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось изменить подписку."))
    return {"ok": True}


@app.get("/api/telegram-status")
async def telegram_status(request: Request):
    user_id = await miniapp_user(request)
    require_owner(user_id)
    if bot is None:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured")
    info = await bot.get_webhook_info()
    return {
        "ok": True,
        "url_configured": bool(info.url),
        "url_matches_service": info.url.rstrip("/") == f"{PUBLIC_BASE_URL}/telegram/webhook",
        "pending_update_count": info.pending_update_count,
        "last_error_date": info.last_error_date.isoformat() if info.last_error_date else None,
        "last_error_message": info.last_error_message,
        "allowed_updates": info.allowed_updates,
        "max_connections": info.max_connections,
    }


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

    raw_update = await request.json()
    subscription_update = raw_update.get("subscription")
    if subscription_update:
        subscription_user = subscription_update.get("user") or {}
        subscription_user_id = int(subscription_user.get("id") or 0)
        payload_user_id = parse_subscription_payload(subscription_update.get("invoice_payload", ""))
        state = str(subscription_update.get("state", ""))
        if subscription_user_id and payload_user_id == subscription_user_id:
            if state == "canceled":
                await subscription_call("mark_cancelled", user_id=subscription_user_id)
                await bot.send_message(subscription_user_id, "Автопродление подписки отключено. Доступ сохранится до конца оплаченного периода.")
            elif state == "active":
                await subscription_call("mark_cancelled", user_id=subscription_user_id, invoice_payload="false")
                await bot.send_message(subscription_user_id, "Автопродление подписки снова включено.")
            elif state == "failed":
                await bot.send_message(subscription_user_id, "Не удалось автоматически продлить подписку. Проверьте баланс Telegram Stars; доступ сохранится до даты окончания текущего периода.")
        return {"ok": True}
    update = Update.de_json(raw_update, bot)
    if update.pre_checkout_query:
        query = update.pre_checkout_query
        payload_user_id = parse_subscription_payload(query.invoice_payload)
        valid = (
            payload_user_id == query.from_user.id
            and query.currency == "XTR"
            and query.total_amount == SUBSCRIPTION_STARS
        )
        if valid:
            try:
                access = await subscription_call("access", user_id=query.from_user.id, timeout=3)
                terms = await terms_call("get", query.from_user.id, timeout=3)
                valid = bool(
                    access.get("ok")
                    and not access.get("owner_granted")
                    and not access.get("can_forward")
                    and terms.get("accepted")
                )
            except Exception:
                log.exception("Pre-checkout validation failed for user %s", query.from_user.id)
                valid = False
        await bot.answer_pre_checkout_query(
            query.id,
            ok=valid,
            error_message=None if valid else "Счёт недействителен. Создайте новую ссылку на оплату.",
        )
        return {"ok": True}
    log.info(
        "Telegram update received: update_id=%s message=%s channel_post=%s edited_channel_post=%s",
        update.update_id,
        bool(update.message),
        bool(update.channel_post),
        bool(update.edited_channel_post),
    )
    if update.message:
        try:
            await handle_private_message(update.message)
        except Exception:
            log.exception("Private command handler failed")
            raise HTTPException(status_code=500, detail="Command processing failed")
    elif update.channel_post:
        post = update.channel_post
        try:
            log.info(
                "Received channel post: chat_id=%s title=%r message_id=%s media_group_id=%s protected=%s",
                post.chat.id,
                post.chat.title,
                post.message_id,
                post.media_group_id,
                getattr(post.chat, "has_protected_content", None),
            )
            settings = await subscription_call("forward_config")
            if not settings.get("ok"):
                raise RuntimeError("Could not read channel routes")
            matches = [
                route for route in settings.get("routes") or []
                if post.chat.id in {int(item) for item in route.get("source_channel_ids") or []}
            ]
            if not matches:
                log.info("No forwarding route configured for source channel %s", post.chat.id)
            else:
                for matched in matches:
                    route_owner_id = int(matched.get("owner_user_id") or 0)
                    destination = matched.get("destination_channel_id")
                    if not destination:
                        log.warning("Route %s has no destination; source channel %s skipped", matched.get("id"), post.chat.id)
                        continue
                    quota = await subscription_call("consume_forward", user_id=route_owner_id)
                    if not quota.get("ok") or not quota.get("allowed"):
                        log.info("Forward skipped: user=%s reason=%s", route_owner_id, quota.get("reason", quota.get("error")))
                        continue
                    try:
                        destination_chat = await bot.get_chat(int(destination))
                        log.info(
                            "Forward attempt: source=%s message=%s destination=%s destination_title=%r",
                            post.chat.id, post.message_id, destination, destination_chat.title,
                        )
                        # Forward exactly this one Telegram message. Album members arrive
                        # as separate channel_post updates; forwarding them one-by-one keeps
                        # every photo/video as its own post instead of rebuilding an album.
                        # Do not replace this with forward_messages or send_media_group.
                        await bot.forward_message(
                            chat_id=int(destination),
                            from_chat_id=post.chat.id,
                            message_id=post.message_id,
                        )
                        log.info(
                            "Native forward completed: route=%s source=%s destination=%s message=%s",
                            matched.get("id"), post.chat.id, destination, post.message_id,
                        )
                    except TelegramError as exc:
                        log.exception(
                            "Telegram rejected forwarding to destination=%s for source=%s message=%s: %s",
                            destination, post.chat.id, post.message_id, exc,
                        )
        except TelegramError as exc:
            # Telegram retries webhook deliveries after non-2xx responses.
            # Telegram API BadRequest errors are permanent for this update, so acknowledge
            # them after logging instead of retrying the same impossible forward repeatedly.
            log.exception(
                "Telegram rejected forwarding source=%s message=%s: %s",
                post.chat.id, post.message_id, exc,
            )
        except Exception:
            log.exception("Channel post processing failed for source channel %s", post.chat.id)
            raise HTTPException(status_code=502, detail="Forwarding failed")
    return {"ok": True}



async def run_broadcast(job_id: str, message_text: str, recipients: list[int]):
    """Send an owner-approved plain-text broadcast with conservative rate limiting."""
    global broadcast_state
    async with broadcast_lock:
        if broadcast_state.get("job_id") != job_id:
            return
        broadcast_state.update({
            "status": "running", "total": len(recipients), "sent": 0,
            "failed": 0, "current": 0, "last_error": None,
        })
        for target_id in recipients:
            try:
                await bot.send_message(
                    chat_id=target_id,
                    text=message_text,
                    disable_web_page_preview=False,
                )
                broadcast_state["sent"] += 1
            except TelegramError as exc:
                broadcast_state["failed"] += 1
                broadcast_state["last_error"] = str(exc)[:300]
                log.warning("Broadcast delivery failed for Telegram user %s: %s", target_id, exc)
            except Exception as exc:
                broadcast_state["failed"] += 1
                broadcast_state["last_error"] = str(exc)[:300]
                log.exception("Unexpected broadcast error for Telegram user %s", target_id)
            finally:
                broadcast_state["current"] += 1
            # Stay comfortably below Telegram's approximate private-chat broadcast limit.
            await asyncio.sleep(0.05)
        broadcast_state["status"] = "completed"
        broadcast_state["finished_at"] = datetime.now(timezone.utc).isoformat()
        log.info(
            "Broadcast %s completed: sent=%s failed=%s total=%s",
            job_id, broadcast_state["sent"], broadcast_state["failed"], broadcast_state["total"],
        )


@app.post("/api/broadcast")
async def api_start_broadcast(request: Request, background_tasks: BackgroundTasks):
    global broadcast_state
    user_id = await miniapp_user(request)
    require_owner(user_id)
    body = await request.json()
    message_text = str(body.get("text", "")).strip()
    if not message_text:
        raise HTTPException(status_code=400, detail="Введите текст рассылки.")
    if len(message_text) > 4096:
        raise HTTPException(status_code=400, detail="Максимальная длина сообщения — 4096 символов.")
    if broadcast_state.get("status") == "running":
        raise HTTPException(status_code=409, detail="Рассылка уже выполняется. Дождитесь завершения.")
    users_result = await subscription_call("list_users", user_id=user_id)
    if not users_result.get("ok"):
        raise HTTPException(status_code=400, detail=users_result.get("error", "Не удалось получить список пользователей."))
    recipients = sorted({
        int(item["user_id"])
        for item in (users_result.get("users") or [])
        if item.get("user_id") is not None and str(item.get("user_id")).isdigit()
        and int(item["user_id"]) != user_id
    })
    if not recipients:
        raise HTTPException(status_code=400, detail="Пока нет пользователей для рассылки.")
    job_id = str(int(time.time() * 1000))
    broadcast_state = {
        "job_id": job_id, "status": "queued", "total": len(recipients),
        "sent": 0, "failed": 0, "current": 0,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None, "last_error": None,
    }
    background_tasks.add_task(run_broadcast, job_id, message_text, recipients)
    return {"ok": True, "job_id": job_id, "total": len(recipients), "status": "queued"}


@app.get("/api/broadcast/status")
async def api_broadcast_status(request: Request):
    user_id = await miniapp_user(request)
    require_owner(user_id)
    return {"ok": True, **broadcast_state}
