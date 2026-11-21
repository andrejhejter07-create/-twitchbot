"""Telegram control plane for Twitch AI Viewer and live notifications."""
import asyncio
import json
import logging
import os
import re
import shutil
import sys
import uuid
from pathlib import Path

import httpx
from telegram import (BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonCommands, Update)
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


class TelegramTokenFilter(logging.Filter):
    def filter(self, record):
        token = os.environ.get("TELEGRAM_TOKEN", "")
        if token:
            try:
                message = record.getMessage()
                if token in message:
                    record.msg = message.replace(token, "[REDACTED]")
                    record.args = ()
            except Exception:
                pass
        return True


for handler in logging.getLogger().handlers:
    handler.addFilter(TelegramTokenFilter())
log = logging.getLogger("controller")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
DATA_ROOT = DATA_DIR
DATA_FILE = Path(os.environ.get("NOTIFICATION_DATA_FILE", str(DATA_ROOT / "notifications.json")))
CURRENT_USER_ID = None
user_scope_lock = asyncio.Lock()
PROMPT_FILE = Path(os.environ.get("SYSTEM_PROMPT_FILE", str(DATA_DIR / "system_prompt.txt")))
BLOCKLIST_FILE = Path(os.environ.get("BLOCKLIST_FILE", str(DATA_DIR / "blocklist.txt")))
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
CLIENT_ID = os.environ.get("TWITCH_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]

PROMPT_SOURCE = BASE_DIR / "prompts" / "system_prompt.txt"
BLOCKLIST_SOURCE = BASE_DIR / "prompts" / "blocklist.txt"
viewer_processes = {}
auth_processes = {}
prompt_editors = set()
prompt_buffers = {}
bot_configs = {}
watcher_task = None
app_token = {"value": None}
data = {"subs": {}, "live": {}, "users": {}, "banned_users": [], "watch_acknowledged": {}, "watch_notified": {}, "manual_targets": {}}
sms_drafts = {}
profile_wizards = {}
prompt_section_pending = {}
BOT_CONFIG_FILE = DATA_DIR / "bots.json"
SETTINGS_FILE = DATA_DIR / "viewer_settings.json"
EDITABLE_SETTING_KEYS = (
    "USE_OWN_ACCOUNT", "DRY_RUN", "GEMINI_MODEL", "GEMINI_TIMEOUT_SECONDS",
    "GEMINI_MAX_RETRIES", "GEMINI_MAX_OUTPUT_TOKENS", "GEMINI_TEMPERATURE",
    "GEMINI_MAX_REQUESTS_PER_MINUTE", "GEMINI_MAX_REQUESTS_PER_DAY",
    "GEMINI_DAILY_TOKEN_LIMIT", "CHECK_INTERVAL_MIN_SECONDS",
    "CHECK_INTERVAL_MAX_SECONDS", "MIN_NEW_MESSAGES",
    "MIN_SECONDS_BETWEEN_MESSAGES", "SEND_JITTER_SECONDS",
    "MAX_MESSAGES_PER_MINUTE", "MAX_MESSAGES_PER_HOUR",
    "MAX_CONSECUTIVE_BOT_MESSAGES", "LONG_PAUSE_AFTER_MESSAGES",
    "LONG_PAUSE_SECONDS", "HIGH_ACTIVITY_MESSAGES_PER_MINUTE",
    "CHATTINESS", "ALLOW_TOPIC_START", "ADDRESS_USERS",
    "MENTION_COOLDOWN_SECONDS", "IDLE_TOPIC_AFTER_SECONDS",
    "BOT_LANGUAGE", "BOT_PERSONALITY", "HUMOR_STYLE", "SARCASM_LEVEL",
    "MAX_MESSAGE_LENGTH", "CONTEXT_MEMORY_MESSAGES",
    "CONTEXT_PROMPT_MESSAGES", "CONTEXT_MAX_CHARS_PER_MESSAGE",
    "SUMMARY_EVERY_DROPPED", "PERSIST_CHAT_HISTORY",
    "VIEWER_NOTES", "VIEWER_NOTES_MAX_USERS", "PERSIST_VIEWER_NOTES",
    "VIEWER_NOTES_RETENTION_DAYS", "HISTORY_RETENTION_HOURS",
    "CONTROL_PREFIX", "IGNORED_USERS",
)
viewer_settings = {}



def ensure_runtime_files():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for target, source in ((PROMPT_FILE, PROMPT_SOURCE), (BLOCKLIST_FILE, BLOCKLIST_SOURCE)):
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() and source.exists():
            shutil.copyfile(source, target)
    if DATA_FILE.exists():
        try:
            loaded = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except (OSError, json.JSONDecodeError) as exc:
            log.error("Не удалось прочитать файл подписок: %s", type(exc).__name__)

    load_bot_configs()
    load_viewer_settings()


def save():
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(DATA_FILE.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, DATA_FILE)


def parse_login(value):
    value = value.strip().lower()
    match = re.search(r"twitch\.tv/([a-z0-9_]+)", value)
    return match.group(1) if match else value.lstrip("@").strip()


def is_admin(update):
    return bool(update.effective_user and ADMIN_ID and update.effective_user.id == ADMIN_ID)


async def authorize(update, admin=False):
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or chat.type != "private" or chat.id != user.id:
        return False
    if admin and not is_admin(update):
        if update.effective_message:
            await update.effective_message.reply_text("Эта команда доступна только владельцу бота.")
        return False
    data.setdefault("users", {})[str(user.id)] = {
        "id": user.id, "username": user.username or "", "name": user.full_name or ""
    }
    save()
    if int(user.id) in data.setdefault("banned_users", []):
        await update.effective_message.reply_text("Доступ к боту отключён владельцем.")
        return False
    return True


async def require_admin(update):
    return await authorize(update, admin=True)


def _runtime_key(name):
    return f"{CURRENT_USER_ID or 'system'}:{name}"


def _current_process_names(processes):
    prefix = f"{CURRENT_USER_ID}:"
    return [key[len(prefix):] for key in processes if CURRENT_USER_ID is not None and key.startswith(prefix)]


def _current_process_items(processes):
    prefix = f"{CURRENT_USER_ID}:"
    return [(key[len(prefix):], proc) for key, proc in processes.items()
            if CURRENT_USER_ID is not None and key.startswith(prefix)]


def _user_data_dir(user_id):
    return DATA_ROOT / "users" / str(user_id)


def _copy_legacy_owner_data(user_id, target_dir):
    if user_id != ADMIN_ID:
        return
    target_dir.mkdir(parents=True, exist_ok=True)
    names = ["bots.json", "viewer_settings.json", "system_prompt.txt", "blocklist.txt",
             "tokens.json", "bot.db", "bot.log"]
    try:
        names.extend(p.name for p in DATA_ROOT.glob("tokens_*.json"))
        names.extend(p.name for p in DATA_ROOT.glob("bot_*.db"))
        names.extend(p.name for p in DATA_ROOT.glob("bot_*.log"))
    except OSError:
        pass
    for name in set(names):
        source, target = DATA_ROOT / name, target_dir / name
        if source.is_file() and not target.exists():
            try:
                shutil.copy2(source, target)
            except OSError as exc:
                log.error("Не удалось перенести настройки профиля (%s): %s", name, type(exc).__name__)


async def _run_in_user_scope(update, ctx, callback):
    global CURRENT_USER_ID, DATA_DIR, PROMPT_FILE, BLOCKLIST_FILE, BOT_CONFIG_FILE, SETTINGS_FILE, bot_configs, viewer_settings
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or chat.type != "private" or chat.id != user.id:
        return
    async with user_scope_lock:
        prior = (CURRENT_USER_ID, DATA_DIR, PROMPT_FILE, BLOCKLIST_FILE, BOT_CONFIG_FILE,
                 SETTINGS_FILE, bot_configs, viewer_settings)
        try:
            CURRENT_USER_ID = user.id
            DATA_DIR = _user_data_dir(user.id)
            _copy_legacy_owner_data(user.id, DATA_DIR)
            PROMPT_FILE = DATA_DIR / "system_prompt.txt"
            BLOCKLIST_FILE = DATA_DIR / "blocklist.txt"
            BOT_CONFIG_FILE = DATA_DIR / "bots.json"
            SETTINGS_FILE = DATA_DIR / "viewer_settings.json"
            bot_configs, viewer_settings = {}, {}
            ensure_runtime_files()
            return await callback(update, ctx)
        finally:
            (CURRENT_USER_ID, DATA_DIR, PROMPT_FILE, BLOCKLIST_FILE, BOT_CONFIG_FILE,
             SETTINGS_FILE, bot_configs, viewer_settings) = prior


def scoped_handler(callback):
    async def run(update, ctx):
        return await _run_in_user_scope(update, ctx, callback)
    return run


async def get_app_token(client):
    if not CLIENT_ID or not CLIENT_SECRET:
        raise RuntimeError("В Railway не заданы TWITCH_CLIENT_ID и TWITCH_CLIENT_SECRET.")
    response = await client.post("https://id.twitch.tv/oauth2/token", params={
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "client_credentials",
    })
    response.raise_for_status()
    app_token["value"] = response.json()["access_token"]


async def fetch_live(logins):
    live = {}
    async with httpx.AsyncClient(timeout=15) as client:
        if not app_token["value"]:
            await get_app_token(client)
        for offset in range(0, len(logins), 100):
            chunk = logins[offset:offset + 100]
            params = [("user_login", login) for login in chunk]
            headers = {"Client-Id": CLIENT_ID, "Authorization": f"Bearer {app_token['value']}"}
            response = await client.get("https://api.twitch.tv/helix/streams", params=params, headers=headers)
            if response.status_code == 401:
                await get_app_token(client)
                headers["Authorization"] = f"Bearer {app_token['value']}"
                response = await client.get("https://api.twitch.tv/helix/streams", params=params, headers=headers)
            response.raise_for_status()
            for stream in response.json().get("data", []):
                login = stream["user_login"].lower()
                live[login] = {"id": str(stream.get("id", "")), "started_at": stream.get("started_at", "")}
    return live


async def watcher(app):
    while True:
        try:
            logins = list(data.get("subs", {}).keys())
            if logins:
                live_now = await fetch_live(logins)
                notified = data.setdefault("watch_notified", {})
                for login in logins:
                    stream = live_now.get(login)
                    if not stream:
                        data.setdefault("live", {})[login] = False
                        continue
                    stream_id = stream.get("id") or stream.get("started_at")
                    data.setdefault("live", {})[login] = stream_id
                    if not stream_id:
                        continue
                    for chat_id in list(data["subs"].get(login, [])):
                        chat_key = str(chat_id)
                        sent_for_user = notified.setdefault(chat_key, {})
                        acknowledged = data.setdefault("watch_acknowledged", {}).setdefault(chat_key, {})
                        if sent_for_user.get(login) == stream_id or acknowledged.get(login) == stream_id:
                            continue
                        await app.bot.send_message(
                            chat_id,
                            f"🔴 {login} начал стрим!\nhttps://twitch.tv/{login}",
                            reply_markup=InlineKeyboardMarkup([[
                                InlineKeyboardButton("Понял", callback_data=f"watch:ack|{login}|{stream_id}")
                            ]]),
                        )
                        sent_for_user[login] = stream_id
                        save()
                save()
        except httpx.HTTPStatusError as exc:
            # Не логируем URL запроса: Twitch credentials передаются при получении app token.
            detail = (exc.response.text or "")[:400].replace("\\n", " ")
            log.error("Twitch API: HTTP %s при проверке эфиров; ответ: %s",
                      exc.response.status_code, detail or "пустой ответ")
        except Exception as exc:
            log.exception("Ошибка цикла уведомлений о стримах (%s)", type(exc).__name__)
        await asyncio.sleep(30)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    await update.effective_message.reply_text(
        "Управление Twitch AI Viewer:\n"
        "/bots — список аккаунтов, каналов, токенов и статусов\n"
        "/addbot имя login — добавить Twitch-аккаунт\n"
        "/setchannel имя streamer — выбрать канал для аккаунта\n"
        "/viewer_auth имя — авторизовать его Twitch\n"
        "/viewer_on имя и /viewer_off имя — запуск и остановка профиля\n"
        "/viewer_status имя — состояние профиля; без имени — все профили\n"
        "/notepad — изменить system prompt, Twitch-логин, каналы и настройки Viewer\n\n"
        "Уведомления о стримах: /watch, /unwatch, /list.\n"
        "/message — выбрать профиль для ручной отправки; /sms текст — подготовить сообщение с подтверждением.\n"
        "Управление доступно в личном чате; профили и настройки у каждого свои.\n"
        "Список команд доступен через меню слева от поля ввода.")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    await update.effective_message.reply_text(
        "📖 ИНСТРУКЦИЯ — Twitch AI Viewer\n\n"
        "Быстрый запуск\n"
        "1. /addbot — ответь на три вопроса: имя профиля, Twitch-аккаунт бота, канал стримера.\n"
        "2. /connect — выбери профиль и подключи Twitch. Подтверди вход по ссылке, которую пришлёт бот.\n"
        "3. /on — выбери профиль, чтобы запустить. /off — выбери профиль, чтобы остановить.\n\n"
        "Профили и настройки\n"
        "/bots — список профилей с ID и их состояние.\n"
        "/status — проверить состояние.\n"
        "/setchannel ИМЯ логин_стримера — сменить канал профиля.\n"
        "/delete ID — удалить выбранный профиль и его Twitch-токен.\n"
        "/notepad — настроить личность, юмор, system prompt и параметры.\n"
        "/notepad_file — открыть полный блокнот настроек.\n\n"
        "Уведомления о стримах\n"
        "/watch логин — получать сообщение, когда стример начнёт эфир.\n"
        "/unwatch логин — отключить уведомления. /list — показать подписки.\n\n"
        "/message — выбрать профиль и канал для ручной отправки. Затем /sms текст покажет предпросмотр "
        "с кнопками «Отправить» и «Отмена». Команда обрабатывает только указанный текст и не перехватывает /on или /off.\n\n"
        "Каждый пользователь управляет своими профилями в личном чате с ботом."
    )


async def watch_ack_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not await authorize(update): return
    parts = query.data.split("|")
    if len(parts) != 3:
        return
    login, stream_id = parts[1], parts[2]
    chat_key = str(update.effective_chat.id)
    if update.effective_chat.id not in data.setdefault("subs", {}).get(login, []):
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("Подписка на этого стримера уже отключена.")
        return
    if data.setdefault("live", {}).get(login) != stream_id:
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("Это уведомление уже устарело; оно не изменит слежение за текущим эфиром.")
        return
    acknowledged = data.setdefault("watch_acknowledged", {}).setdefault(chat_key, {})
    if acknowledged.get(login) == stream_id:
        await query.edit_message_reply_markup(reply_markup=None)
        return
    acknowledged[login] = stream_id
    data.setdefault("watch_notified", {}).setdefault(chat_key, {})[login] = stream_id
    save()
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text("Принято. Для этого эфира повторных уведомлений не будет.")


async def cmd_watch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not ctx.args:
        await update.effective_message.reply_text("Формат: /watch ник_стримера или ссылка на Twitch")
        return
    login = parse_login(ctx.args[0])
    if not re.fullmatch(r"[a-z0-9_]{1,25}", login):
        await update.effective_message.reply_text("Не распознал Twitch-логин. Укажи ник или ссылку на канал.")
        return
    chat_id = update.effective_chat.id
    subscribers = data.setdefault("subs", {}).setdefault(login, [])
    if chat_id not in subscribers:
        subscribers.append(chat_id)
    save()
    await update.effective_message.reply_text(f"Слежу за {login}; напишу, когда начнётся стрим.")


async def cmd_unwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not ctx.args:
        await update.effective_message.reply_text("Формат: /unwatch ник_стримера")
        return
    login = parse_login(ctx.args[0])
    chat_id = update.effective_chat.id
    subscribers = data.setdefault("subs", {}).get(login, [])
    if chat_id in subscribers:
        subscribers.remove(chat_id)
        if not subscribers:
            data["subs"].pop(login, None)
        save()
    await update.effective_message.reply_text(f"Уведомления о {login} отключены.")


async def cmd_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    chat_id = update.effective_chat.id
    mine = [login for login, ids in data.get("subs", {}).items() if chat_id in ids]
    await update.effective_message.reply_text(
        "Твои подписки:\n" + "\n".join(mine) if mine else "Подписок пока нет.")



async def cmd_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not bot_configs:
        await update.effective_message.reply_text("Сначала создай Twitch-профиль командой /addbot.")
        return
    buttons = [[InlineKeyboardButton(
        f"#{cfg.get('id', '?')} · {name} · {cfg.get('username', 'без логина')}",
        callback_data=f"manual:profile|{name}",
    )] for name, cfg in bot_configs.items()]
    await update.effective_message.reply_text(
        "Выбери профиль, от имени которого будут отправляться сообщения:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def cmd_sms(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    user_key = str(update.effective_user.id)
    target = data.setdefault("manual_targets", {}).get(user_key)
    if not target:
        await update.effective_message.reply_text("Сначала выбери профиль командой /message.")
        return
    profile = target.get("profile", "")
    channel = target.get("channel", "")
    if profile not in bot_configs or channel not in bot_configs[profile].get("channels", []):
        data["manual_targets"].pop(user_key, None)
        save()
        await update.effective_message.reply_text("Выбранный профиль или канал больше недоступен. Выбери его заново: /message.")
        return
    message = " ".join(ctx.args).strip()
    if not message:
        await update.effective_message.reply_text("Формат: /sms текст сообщения. После этого появится предпросмотр.")
        return
    if "\n" in message or "\r" in message or len(message) > 500:
        await update.effective_message.reply_text("Сообщение должно быть одной строкой длиной не более 500 символов.")
        return
    draft_id = uuid.uuid4().hex[:16]
    sms_drafts[draft_id] = {
        "user_id": update.effective_user.id,
        "profile": profile,
        "channel": channel,
        "text": message,
        "sending": False,
    }
    cfg = bot_configs[profile]
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("Отправить", callback_data=f"sms:send|{draft_id}"),
        InlineKeyboardButton("Отмена", callback_data=f"sms:cancel|{draft_id}"),
    ]])
    await update.effective_message.reply_text(
        f"Предпросмотр сообщения в twitch.tv/{channel} от аккаунта {cfg.get('username', profile)}:\n\n{message}",
        reply_markup=keyboard,
    )


async def _send_manual_twitch_message(profile: str, channel: str, message: str):
    import aiohttp
    from twitch_auth import AuthError, TokenStore, TwitchAuth
    from twitch_client import TwitchChatClient

    async def ignore_chat_message(_message):
        return None

    token_path = _bot_token_path(profile)
    if not token_path.exists():
        raise AuthError(f"У профиля {profile} нет Twitch-токена. Подключи его командой /connect {profile}.")
    async with aiohttp.ClientSession() as session:
        auth = TwitchAuth(CLIENT_ID, CLIENT_SECRET, TokenStore(token_path), session)
        await auth.ensure_valid()
        client = TwitchChatClient(session, auth, (channel,), ignore_chat_message)
        await client.resolve_channels()
        result = await client.send_message(channel, message)
        if not result.ok:
            raise RuntimeError(f"Twitch не отправил сообщение: {result.reason or 'ошибка отправки'} (HTTP {result.status}).")
        return result


async def manual_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not await authorize(update): return
    parts = query.data.split("|")
    user_key = str(update.effective_user.id)

    if parts[0] == "manual:profile":
        name = parts[1] if len(parts) > 1 else ""
        cfg = bot_configs.get(name)
        if not cfg:
            await query.edit_message_text("Профиль не найден. Открой /message и выбери профиль снова.")
            return
        channels = cfg.get("channels", [])
        if not channels:
            await query.edit_message_text(f"У профиля {name} нет каналов. Добавь канал через /setchannel.")
            return
        if len(channels) > 1:
            buttons = [[InlineKeyboardButton(
                channel, callback_data=f"mch|{name}|{channel}"
            )] for channel in channels]
            await query.edit_message_text(
                f"Профиль {name} выбран. В нём несколько каналов — выбери, куда писать:",
                reply_markup=InlineKeyboardMarkup(buttons),
            )
            return
        channel = channels[0]
        data.setdefault("manual_targets", {})[user_key] = {"profile": name, "channel": channel}
        save()
        await query.edit_message_text(
            f"Выбран профиль {name}, канал {channel}. Для каждого сообщения отправляй /sms текст."
        )
        return

    if parts[0] == "mch":
        if len(parts) != 3:
            await query.edit_message_text("Не удалось определить канал. Выбери профиль заново: /message.")
            return
        name, channel = parts[1], parts[2]
        cfg = bot_configs.get(name)
        if not cfg or channel not in cfg.get("channels", []):
            await query.edit_message_text("Профиль или канал изменился. Выбери его снова: /message.")
            return
        data.setdefault("manual_targets", {})[user_key] = {"profile": name, "channel": channel}
        save()
        await query.edit_message_text(
            f"Выбран профиль {name}, канал {channel}. Для каждого сообщения отправляй /sms текст."
        )
        return

    draft_id = parts[1] if len(parts) > 1 else ""
    draft = sms_drafts.get(draft_id)
    if not draft or draft.get("user_id") != update.effective_user.id:
        await query.edit_message_text("Черновик уже закрыт или устарел. Создай новый командой /sms текст.")
        return
    if parts[0] == "sms:cancel":
        sms_drafts.pop(draft_id, None)
        await query.edit_message_text("Сообщение отменено.")
        return
    if parts[0] != "sms:send":
        return
    if draft.get("sending"):
        await query.edit_message_text("Отправка уже выполняется.")
        return
    draft["sending"] = True
    try:
        await _send_manual_twitch_message(draft["profile"], draft["channel"], draft["text"])
    except Exception as exc:
        sms_drafts.pop(draft_id, None)
        await query.edit_message_text(
            f"Не удалось отправить сообщение: {exc}\nЧерновик закрыт. Если нужно, создай новый через /sms текст."
        )
        return
    sms_drafts.pop(draft_id, None)
    await query.edit_message_text(
        f"Сообщение отправлено в twitch.tv/{draft['channel']} от профиля {draft['profile']}."
    )

def _valid_bot_name(value):
    value = value.strip().lower()
    return bool(re.fullmatch(r"[a-z0-9_-]{1,24}", value))


def _bot_token_path(name, data_dir=None):
    root = Path(data_dir) if data_dir is not None else DATA_DIR
    return root / ("tokens.json" if name == "default" else f"tokens_{name}.json")


def load_viewer_settings():
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                viewer_settings.update({key: str(value) for key, value in saved.items()
                                        if key in EDITABLE_SETTING_KEYS})
        except (OSError, json.JSONDecodeError) as exc:
            log.error("Не удалось прочитать настройки Viewer: %s", type(exc).__name__)
    if not viewer_settings:
        viewer_settings.update({key: os.environ[key] for key in EDITABLE_SETTING_KEYS
                                if key in os.environ})
        save_viewer_settings()


def save_viewer_settings():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(viewer_settings, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)


def load_bot_configs():
    if BOT_CONFIG_FILE.exists():
        try:
            loaded = json.loads(BOT_CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                bot_configs.update({k: v for k, v in loaded.items()
                                    if _valid_bot_name(k) and isinstance(v, dict)})
        except (OSError, json.JSONDecodeError) as exc:
            log.error("Не удалось прочитать список Twitch-профилей: %s", type(exc).__name__)
    next_id = max((int(v.get("id", 0)) for v in bot_configs.values()
                   if str(v.get("id", "")).isdigit()), default=0) + 1
    for cfg in bot_configs.values():
        if not str(cfg.get("id", "")).isdigit():
            cfg["id"] = next_id
            next_id += 1
    if "default" not in bot_configs:
        bot_configs["default"] = {
            "id": next_id,
            "username": os.environ.get("TWITCH_BOT_USERNAME", "").strip().lstrip("@").lower(),
            "channels": [parse_login(x) for x in os.environ.get("TWITCH_CHANNEL", "").split(",") if x.strip()],
        }
    save_bot_configs()


def save_bot_configs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BOT_CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(bot_configs, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, BOT_CONFIG_FILE)


def viewer_env(name):
    cfg = bot_configs[name]
    env = os.environ.copy()
    env["DATA_DIR"] = str(DATA_DIR)
    env["SYSTEM_PROMPT_FILE"] = str(PROMPT_FILE)
    env["BLOCKLIST_FILE"] = str(BLOCKLIST_FILE)
    env["TWITCH_BOT_USERNAME"] = cfg.get("username", "")
    env["TWITCH_CHANNEL"] = ",".join(cfg.get("channels", []))
    env["TWITCH_TOKEN_FILE"] = str(_bot_token_path(name))
    env["DB_FILE"] = str(DATA_DIR / ("bot.db" if name == "default" else f"bot_{name}.db"))
    env["LOG_FILE"] = str(DATA_DIR / ("bot.log" if name == "default" else f"bot_{name}.log"))
    env.update(viewer_settings)
    # Per-profile identity and channel remain authoritative over the generic settings file.
    env["TWITCH_BOT_USERNAME"] = cfg.get("username", "")
    env["TWITCH_CHANNEL"] = ",".join(cfg.get("channels", []))
    env["TWITCH_TOKEN_FILE"] = str(_bot_token_path(name))
    env["DB_FILE"] = str(DATA_DIR / ("bot.db" if name == "default" else f"bot_{name}.db"))
    return env


def token_status(name, data_dir=None):
    path = _bot_token_path(name, data_dir=data_dir)
    if not path.exists():
        return "Twitch: токен ещё не сохранён; выполни /viewer_auth " + name
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        login = saved.get("login") or "аккаунт не определён"
        scopes = ", ".join(saved.get("scopes") or [])
        suffix = f"; права: {scopes}" if scopes else ""
        return f"Twitch: токен сохранён для {login}{suffix}. Проверка будет при запуске."
    except (OSError, json.JSONDecodeError):
        return "Twitch: файл токена повреждён; повтори /viewer_auth " + name


def viewer_missing_settings(name):
    cfg = bot_configs[name]
    missing = []
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        missing.append("GEMINI_API_KEY")
    if not os.environ.get("TWITCH_CLIENT_ID", "").strip():
        missing.append("TWITCH_CLIENT_ID")
    if not cfg.get("username"):
        missing.append(f"имя Twitch для профиля {name} (/addbot)")
    if not cfg.get("channels"):
        missing.append(f"канал стримера для профиля {name} (/setchannel)")
    return missing


async def launch_viewer(name="default"):
    if name not in bot_configs:
        raise RuntimeError(f"Профиль {name} не найден. Сначала выполни /addbot {name} twitch_login.")
    current = viewer_processes.get(_runtime_key(name))
    if current and current.returncode is None:
        return False
    missing = viewer_missing_settings(name)
    if missing:
        raise RuntimeError("Не заданы настройки: " + ", ".join(missing))
    if not _bot_token_path(name).exists():
        raise RuntimeError(f"Сначала подключи Twitch командой /viewer_auth {name}.")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-u", str(BASE_DIR / "bot.py"),
        cwd=str(BASE_DIR), env=viewer_env(name))
    viewer_processes[_runtime_key(name)] = proc
    return True


async def stop_viewer(name):
    proc = viewer_processes.get(_runtime_key(name))
    if not proc or proc.returncode is not None:
        viewer_processes.pop(_runtime_key(name), None)
        return False
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=10)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
    viewer_processes.pop(_runtime_key(name), None)
    return True


async def cmd_addbot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not ctx.args:
        profile_wizards[update.effective_user.id] = {"step": "name"}
        await update.effective_message.reply_text("Как назвать профиль? Введи короткое имя, например azazevootrik.")
        return
    if len(ctx.args) < 2:
        await update.effective_message.reply_text("Формат: /addbot имя_профиля twitch_login")
        return
    name = ctx.args[0].strip().lower()
    username = ctx.args[1].strip().lstrip("@").lower()
    if not _valid_bot_name(name) or name == "default":
        await update.effective_message.reply_text("Имя профиля: 1–24 символа a-z, 0-9, _ или -; default занято.")
        return
    if not re.fullmatch(r"[a-z0-9_]{1,25}", username):
        await update.effective_message.reply_text("Укажи логин Twitch, например /addbot second my_twitch_login.")
        return
    if name in bot_configs:
        await update.effective_message.reply_text(f"Профиль {name} уже существует.")
        return
    next_id = max((int(v.get("id", 0)) for v in bot_configs.values()), default=0) + 1
    bot_configs[name] = {"id": next_id, "username": username, "channels": []}
    save_bot_configs()
    await update.effective_message.reply_text(
        f"Профиль {name} создан для Twitch-аккаунта {username}. "
        f"Теперь выбери канал: /setchannel {name} streamer_login, затем /viewer_auth {name}.")


async def cmd_setchannel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if len(ctx.args) < 2:
        await update.effective_message.reply_text("Формат: /setchannel имя_профиля streamer_login[,другой_канал]")
        return
    name = ctx.args[0].strip().lower()
    if name not in bot_configs:
        await update.effective_message.reply_text(f"Профиль {name} не найден. Создай его командой /addbot.")
        return
    raw = " ".join(ctx.args[1:])
    channels = list(dict.fromkeys(parse_login(x) for x in raw.split(",") if x.strip()))
    if not channels or any(not re.fullmatch(r"[a-z0-9_]{1,25}", ch) for ch in channels):
        await update.effective_message.reply_text("Не распознал канал. Укажи Twitch-логин или ссылку на канал.")
        return
    bot_configs[name]["channels"] = channels
    save_bot_configs()
    running = viewer_processes.get(_runtime_key(name))
    if running and running.returncode is None:
        await stop_viewer(name)
        try:
            await launch_viewer(name)
            result = "Канал сохранён; профиль перезапущен с новой настройкой."
        except Exception as exc:
            result = f"Канал сохранён, но профиль не запустился: {exc}"
    else:
        result = "Канал сохранён. Профиль подключится к нему при /viewer_on " + name
    await update.effective_message.reply_text(result)


def profile_status(name):
    cfg = bot_configs[name]
    proc = viewer_processes.get(_runtime_key(name))
    running = bool(proc and proc.returncode is None)
    label = "Работает ✅" if running else "Не работает ❌"
    return f"Профиль #{cfg.get('id', '?')} «{name}» — {label}"

async def cmd_bots(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not bot_configs:
        await update.effective_message.reply_text("Профилей пока нет.")
        return
    await update.effective_message.reply_text("\n\n".join(profile_status(name) for name in bot_configs))


async def cmd_viewer_on(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not ctx.args:
        buttons = [[InlineKeyboardButton(f"#{c.get('id')} · {n}", callback_data=f"viewer:on|{n}")]
                   for n, c in bot_configs.items()]
        if not buttons:
            await update.effective_message.reply_text("Профилей пока нет. Сначала создай его командой /addbot.")
            return
        await update.effective_message.reply_text("Какой профиль запустить?", reply_markup=InlineKeyboardMarkup(buttons))
        return
    name = ctx.args[0].strip().lower()
    try:
        started = await launch_viewer(name)
        await update.effective_message.reply_text(
            f"Профиль {name} запускается. Состояние: /viewer_status {name}"
            if started else f"Профиль {name} уже запущен.")
    except Exception as exc:
        await update.effective_message.reply_text(str(exc))


async def cmd_viewer_off(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not ctx.args:
        buttons = [[InlineKeyboardButton(f"#{c.get('id')} · {n}", callback_data=f"viewer:off|{n}")]
                   for n, c in bot_configs.items()]
        if not buttons:
            await update.effective_message.reply_text("Профилей пока нет. Сначала создай его командой /addbot.")
            return
        await update.effective_message.reply_text("Какой профиль остановить?", reply_markup=InlineKeyboardMarkup(buttons))
        return
    name = ctx.args[0].strip().lower()
    if name == "all":
        names = _current_process_names(viewer_processes)
        stopped = [n for n in names if await stop_viewer(n)]
        reply = "Остановлены: " + (", ".join(stopped) or "ни один профиль не работал.")
    else:
        stopped = await stop_viewer(name)
        reply = f"Профиль {name} остановлен." if stopped else f"Профиль {name} сейчас не запущен."
    await update.effective_message.reply_text(reply)


async def cmd_viewer_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if ctx.args:
        name = ctx.args[0].strip().lower()
        if name not in bot_configs:
            await update.effective_message.reply_text(f"Профиль {name} не найден. Список: /bots")
            return
        await update.effective_message.reply_text(profile_status(name))
        return
    await cmd_bots(update, ctx)


async def _forward_auth_output(name, proc, chat_id, telegram_bot, process_key, data_dir):
    try:
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                await telegram_bot.send_message(chat_id, line[:3900])
        code = await proc.wait()
        if code == 0:
            summary = token_status(name, data_dir=data_dir)
            await telegram_bot.send_message(chat_id, f"Авторизация профиля {name} завершилась успешно.\n{summary}")
        else:
            await telegram_bot.send_message(
                chat_id, f"Авторизация профиля {name} завершилась с ошибкой (код {code}). Проверь логи Railway.")
    except Exception as exc:
        log.error("Не удалось передать статус авторизации в Telegram: %s", type(exc).__name__)
    finally:
        if auth_processes.get(process_key) is proc:
            auth_processes.pop(process_key, None)


async def cmd_viewer_auth(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not ctx.args:
        buttons = [[InlineKeyboardButton(f"#{c.get('id')} · {n}", callback_data=f"connect|{n}")]
                   for n, c in bot_configs.items()]
        if buttons:
            await update.effective_message.reply_text("Какой Twitch-профиль подключить?", reply_markup=InlineKeyboardMarkup(buttons))
        else:
            await update.effective_message.reply_text("Профилей пока нет. Сначала создай его: /addbot.")
        return
    name = ctx.args[0].strip().lower()
    if name not in bot_configs:
        await update.effective_message.reply_text(f"Профиль {name} не найден. Создай его через /addbot.")
        return
    if not os.environ.get("TWITCH_CLIENT_ID", "").strip():
        await update.effective_message.reply_text("В Railway не задан TWITCH_CLIENT_ID.")
        return
    active = auth_processes.get(_runtime_key(name))
    if active and active.returncode is None:
        await update.effective_message.reply_text(f"Авторизация профиля {name} уже идёт.")
        return
    try:
        auth_process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(BASE_DIR / "auth.py"),
            cwd=str(BASE_DIR), env=viewer_env(name),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        auth_processes[_runtime_key(name)] = auth_process
        await update.effective_message.reply_text(
            f"Подключаю Twitch-профиль {name}. Следуй инструкции и коду, которые пришлю следующим сообщением.")
        asyncio.create_task(_forward_auth_output(
            name, auth_process, update.effective_chat.id, ctx.bot, _runtime_key(name), DATA_DIR))
    except Exception as exc:
        auth_processes.pop(_runtime_key(name), None)
        await update.effective_message.reply_text(f"Не удалось начать авторизацию: {type(exc).__name__}")


def render_notepad():
    lines = [
        "# Notepad: безопасные настройки Viewer.",
        "# GEMINI_API_KEY, TWITCH_CLIENT_SECRET и TELEGRAM_TOKEN намеренно не включены.",
        "# Измени значения после знака = и отправь файл обратно боту.",
        "",
        "# Параметры приложения",
    ]
    for key in EDITABLE_SETTING_KEYS:
        value = viewer_settings.get(key, os.environ.get(key, ""))
        lines.append(f"{key}={value}")
    lines.extend(["", "# Twitch-профили: меняй логин и каналы после знака =."])
    for name, cfg in bot_configs.items():
        if name == "default":
            lines.append(f"TWITCH_BOT_USERNAME={cfg.get('username', '')}")
            lines.append(f"TWITCH_CHANNEL={','.join(cfg.get('channels', []))}")
        else:
            lines.append(f"PROFILE__{name}__USERNAME={cfg.get('username', '')}")
            lines.append(f"PROFILE__{name}__CHANNELS={','.join(cfg.get('channels', []))}")
    lines.extend(["", "### SYSTEM_PROMPT_BEGIN"])
    try:
        lines.extend(PROMPT_FILE.read_text(encoding="utf-8").rstrip().splitlines())
    except OSError:
        pass
    lines.append("### SYSTEM_PROMPT_END")
    return "\n".join(lines) + "\n"


async def cmd_notepad(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    buttons = [
        [InlineKeyboardButton("Личность", callback_data="prompt:personality"),
         InlineKeyboardButton("Юмор", callback_data="prompt:humor")],
        [InlineKeyboardButton("System prompt", callback_data="prompt:system"),
         InlineKeyboardButton("Стиль ответа", callback_data="prompt:style")],
        [InlineKeyboardButton("Профиль и Twitch", callback_data="prompt:profiles")],
    ]
    await update.effective_message.reply_text("Выбери раздел настроек:", reply_markup=InlineKeyboardMarkup(buttons))
    return
    user_id = update.effective_user.id
    prompt_editors.add(user_id)
    prompt_buffers.pop(user_id, None)
    content = render_notepad()
    await update.effective_message.reply_text(
        "Скопируй текст Notepad из следующих сообщений, отредактируй его и отправь обратно. "
        "Если будет несколько частей, отправляй их по порядку. Я соберу их до строки "
        "### SYSTEM_PROMPT_END. Секретных ключей в тексте нет. Отмена: /cancel."
    )
    chunks = []
    remaining = content
    while remaining:
        limit = 3500
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < 1:
            split_at = limit
        else:
            split_at += 1
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
    for chunk in chunks:
        await update.effective_message.reply_text(chunk)


async def cmd_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args or ctx.args[0].lower() != "confirm":
        await update.effective_message.reply_text(
            "Сброс удалит все Twitch-профили, сохранённые Twitch-токены, "
            "историю/базы Viewer и изменённые настройки и промпт. "
            "Уведомления /watch и их подписки останутся. "
            "Чтобы подтвердить, отправь /clear confirm."
        )
        return

    names = set(bot_configs) | set(_current_process_names(viewer_processes)) | {"default"}
    stopped = []
    for name in _current_process_names(viewer_processes):
        if await stop_viewer(name):
            stopped.append(name)
    for name, proc in _current_process_items(auth_processes):
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        auth_processes.pop(_runtime_key(name), None)

    for name in names:
        files = [
            _bot_token_path(name),
            DATA_DIR / ("bot.db" if name == "default" else f"bot_{name}.db"),
            DATA_DIR / ("bot.log" if name == "default" else f"bot_{name}.log"),
        ]
        for path in files:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                log.error("Не удалось удалить файл Viewer (%s): %s", path.name, type(exc).__name__)

    for path in (BOT_CONFIG_FILE, SETTINGS_FILE):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            log.error("Не удалось сбросить файл настроек (%s): %s", path.name, type(exc).__name__)

    bot_configs.clear()
    load_bot_configs()
    viewer_settings.clear()
    load_viewer_settings()
    prompt_buffers.clear()
    prompt_editors.clear()

    if PROMPT_SOURCE.exists():
        PROMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROMPT_SOURCE, PROMPT_FILE)
    else:
        PROMPT_FILE.unlink(missing_ok=True)

    await update.effective_message.reply_text(
        "Сброс завершён. Оставлен только профиль default с базовыми Railway-настройками; "
        "Twitch-токены удалены. Укажи канал командой /setchannel default логин_стримера, "
        "затем подключи Twitch: /viewer_auth default. "
        "Уведомления /watch не затронуты."
    )


async def cmd_notepad_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    user_id = update.effective_user.id
    prompt_editors.add(user_id)
    prompt_buffers.pop(user_id, None)
    content = render_notepad()
    await update.effective_message.reply_text(
        "Скопируй файл настроек ниже, внеси изменения и отправь его обратно. Отмена: /cancel."
    )
    for start in range(0, len(content), 3500):
        await update.effective_message.reply_text(content[start:start + 3500])


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    profile_wizards.pop(update.effective_user.id, None)
    user_id = update.effective_user.id
    prompt_editors.discard(user_id)
    prompt_buffers.pop(user_id, None)
    await update.effective_message.reply_text("Редактирование Notepad отменено.")


async def _apply_notepad(text):
    lines = text.splitlines()
    try:
        start = lines.index("### SYSTEM_PROMPT_BEGIN")
        end = lines.index("### SYSTEM_PROMPT_END")
    except ValueError:
        raise ValueError("В файле Notepad не найдены границы system prompt.")
    prompt = "\n".join(lines[start + 1:end]).strip()
    if not prompt:
        raise ValueError("System prompt не может быть пустым.")
    if len(prompt.encode("utf-8")) > 64 * 1024:
        raise ValueError("System prompt больше 64 КБ.")

    new_settings = dict(viewer_settings)
    new_profiles = json.loads(json.dumps(bot_configs))
    changed_settings = 0
    changed_profiles = set()
    ignored = 0
    for line in lines[:start]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key, value = key.strip(), value.strip()
        if key in EDITABLE_SETTING_KEYS:
            if new_settings.get(key) != value:
                new_settings[key] = value
                changed_settings += 1
            continue
        if key in {"TWITCH_BOT_USERNAME", "TWITCH_CHANNEL"}:
            name = "default"
            field = "USERNAME" if key == "TWITCH_BOT_USERNAME" else "CHANNELS"
            match = True
        else:
            match = re.fullmatch(r"PROFILE__([a-z0-9_-]+)__(USERNAME|CHANNELS)", key)
        if match:
            if key not in {"TWITCH_BOT_USERNAME", "TWITCH_CHANNEL"}:
                name, field = match.group(1), match.group(2)
            if name not in new_profiles:
                ignored += 1
                continue
            if field == "USERNAME":
                username = value.lstrip("@").lower()
                if not re.fullmatch(r"[a-z0-9_]{1,25}", username):
                    raise ValueError(f"Неверный Twitch-логин в профиле {name}.")
                if new_profiles[name].get("username") != username:
                    new_profiles[name]["username"] = username
                    changed_profiles.add(name)
            else:
                channels = list(dict.fromkeys(parse_login(x) for x in value.split(",") if x.strip()))
                if any(not re.fullmatch(r"[a-z0-9_]{1,25}", channel) for channel in channels):
                    raise ValueError(f"Неверный Twitch-канал в профиле {name}.")
                if new_profiles[name].get("channels", []) != channels:
                    new_profiles[name]["channels"] = channels
                    changed_profiles.add(name)
            continue
        # Secret or unknown variables are deliberately ignored.
        ignored += 1

    viewer_settings.clear()
    viewer_settings.update(new_settings)
    bot_configs.clear()
    bot_configs.update(new_profiles)
    save_viewer_settings()
    save_bot_configs()
    PROMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROMPT_FILE.write_text(prompt + "\n", encoding="utf-8")

    names, failures = await _restart_running_viewers()
    summary = ["Notepad сохранён: настройки, профили и system prompt обновлены."]
    if names:
        summary.append("Запущенные профили перезапущены: " + ", ".join(names) + ".")
    if changed_profiles:
        summary.append("Для изменённых Twitch-логинов может потребоваться повторный /viewer_auth.")
    if ignored:
        summary.append(f"Неподдерживаемые или секретные строки проигнорированы: {ignored}.")
    if failures:
        summary.append("Ошибки перезапуска: " + "; ".join(failures))
    return "\n".join(summary)


async def handle_prompt_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.effective_message.text or ""
    if user_id in profile_wizards:
        if not await authorize(update): return
        wizard = profile_wizards[user_id]
        if wizard["step"] == "name":
            name = text.strip().lower()
            if not _valid_bot_name(name) or name == "default" or name in bot_configs:
                await update.effective_message.reply_text("Имя занято или неверное. Используй 1–24 символа: a-z, 0-9, _ или -.")
                return
            wizard.update(name=name, step="username")
            await update.effective_message.reply_text("Напиши Twitch-логин аккаунта, от имени которого бот будет писать.")
            return
        if wizard["step"] == "username":
            username = text.strip().lstrip("@").lower()
            if not re.fullmatch(r"[a-z0-9_]{1,25}", username):
                await update.effective_message.reply_text("Не распознал Twitch-логин. Напиши ещё раз.")
                return
            wizard.update(username=username, step="channel")
            await update.effective_message.reply_text("Напиши Twitch-логин стримера или ссылку на его канал.")
            return
        channel = parse_login(text)
        if not re.fullmatch(r"[a-z0-9_]{1,25}", channel):
            await update.effective_message.reply_text("Не распознал канал. Напиши логин или ссылку на Twitch.")
            return
        name, username = wizard["name"], wizard["username"]
        profile_id = max((int(c.get("id", 0)) for c in bot_configs.values()), default=0) + 1
        bot_configs[name] = {"id": profile_id, "username": username, "channels": [channel]}
        save_bot_configs()
        profile_wizards.pop(user_id, None)
        await update.effective_message.reply_text(
            f"Готово: профиль #{profile_id} «{name}» настроен. Аккаунт: {username}; стример: {channel}. "
            f"Подключение: /connect {name}, затем /on.")
        return
    if user_id in prompt_section_pending:
        if not await authorize(update): return
        section = prompt_section_pending.pop(user_id)
        value = text.strip()
        if section == "personality":
            viewer_settings["BOT_PERSONALITY"] = value
            save_viewer_settings()
            await update.effective_message.reply_text("Личность бота сохранена.")
        elif section == "humor":
            viewer_settings["HUMOR_STYLE"] = value
            save_viewer_settings()
            await update.effective_message.reply_text("Стиль юмора сохранён.")
        elif section == "system":
            await update.effective_message.reply_text(await _save_prompt(value))
        elif section == "style":
            allowed = {"CHATTINESS", "SARCASM_LEVEL"}
            for item in value.split(","):
                if "=" in item:
                    key, val = item.split("=", 1)
                    if key.strip().upper() in allowed:
                        viewer_settings[key.strip().upper()] = val.strip()
            save_viewer_settings()
            await update.effective_message.reply_text("Стиль ответа сохранён.")
        return
    if user_id not in prompt_editors:
        return
    try:
        if "### SYSTEM_PROMPT_BEGIN" in text and "### SYSTEM_PROMPT_END" in text:
            prompt_buffers.pop(user_id, None)
            reply = await _apply_notepad(text)
        elif "### SYSTEM_PROMPT_BEGIN" in text or user_id in prompt_buffers:
            prompt_buffers[user_id] = (prompt_buffers.get(user_id, "") + "\n" + text).strip()
            if "### SYSTEM_PROMPT_END" not in prompt_buffers[user_id]:
                await update.effective_message.reply_text(
                    "Часть принята. Отправь следующую часть; завершить сборку нужно строкой "
                    "### SYSTEM_PROMPT_END."
                )
                return
            assembled = prompt_buffers.pop(user_id)
            reply = await _apply_notepad(assembled)
        else:
            reply = await _save_prompt(text)
    except ValueError as exc:
        await update.effective_message.reply_text(str(exc))
        return
    prompt_editors.discard(user_id)
    prompt_buffers.pop(user_id, None)
    await update.effective_message.reply_text(reply)


async def handle_prompt_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id not in prompt_editors:
        return
    document = update.effective_message.document
    if not document.file_name or not document.file_name.lower().endswith(".txt"):
        await update.effective_message.reply_text("Нужен файл .txt. Редактирование Notepad ещё открыто.")
        return
    if document.file_size and document.file_size > 128 * 1024:
        await update.effective_message.reply_text("Файл больше 128 КБ.")
        return
    try:
        telegram_file = await document.get_file()
        raw = await telegram_file.download_as_bytearray()
        text = bytes(raw).decode("utf-8")
        if "### SYSTEM_PROMPT_BEGIN" in text and "### SYSTEM_PROMPT_END" in text:
            reply = await _apply_notepad(text)
        else:
            reply = await _save_prompt(text)
    except (UnicodeDecodeError, ValueError) as exc:
        await update.effective_message.reply_text(f"Не удалось сохранить: {exc}")
        return
    except Exception as exc:
        await update.effective_message.reply_text(f"Не удалось прочитать файл: {type(exc).__name__}")
        return
    prompt_editors.discard(user_id)
    await update.effective_message.reply_text(reply)


async def _restart_running_viewers():
    names = [name for name, proc in _current_process_items(viewer_processes) if proc.returncode is None]
    failures = []
    for name in names:
        await stop_viewer(name)
        try:
            await launch_viewer(name)
        except Exception as exc:
            failures.append(f"{name}: {exc}")
    return names, failures


async def _save_prompt(prompt):
    prompt = prompt.strip()
    if not prompt:
        raise ValueError("Промпт не может быть пустым.")
    if len(prompt.encode("utf-8")) > 64 * 1024:
        raise ValueError("Файл промпта больше 64 КБ.")
    PROMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROMPT_FILE.write_text(prompt + "\n", encoding="utf-8")
    names, failures = await _restart_running_viewers()
    if failures:
        return "Промпт сохранён. Ошибки перезапуска: " + "; ".join(failures)
    if names:
        return "Промпт сохранён; запущенные профили перезапущены."
    return "Промпт сохранён. Новая версия применится при запуске профиля."


async def cmd_resetprompt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update):
        return
    if not PROMPT_SOURCE.exists():
        await update.effective_message.reply_text("Исходный промпт не найден в проекте.")
        return
    PROMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(PROMPT_SOURCE, PROMPT_FILE)
    names, failures = await _restart_running_viewers()
    if failures:
        reply = "Исходный промпт восстановлен. Ошибки перезапуска: " + "; ".join(failures)
    elif names:
        reply = "Исходный промпт восстановлен; запущенные профили перезапущены."
    else:
        reply = "Исходный промпт восстановлен."
    await update.effective_message.reply_text(reply)


COMMANDS = [
    BotCommand("start", "Открыть управление ботом"),
    BotCommand("instruction", "Инструкция: создание и запуск профиля"),
    BotCommand("addbot", "Пошагово создать профиль"),
    BotCommand("setchannel", "Выбрать каналы стримеров"),
    BotCommand("bots", "Показать Twitch-профили"),
    BotCommand("connect", "Подключить Twitch-аккаунт"),
    BotCommand("on", "Запустить профиль"),
    BotCommand("off", "Остановить профиль"),
    BotCommand("status", "Проверить состояние профилей"),
    BotCommand("delete", "Удалить профиль по ID"),
    BotCommand("users", "Список пользователей (владелец)"),
    BotCommand("ban", "Заблокировать пользователя"),
    BotCommand("unban", "Снять блокировку"),
    BotCommand("notepad", "Настроить личность, юмор и промпт"),
    BotCommand("notepad_file", "Открыть полный блокнот настроек"),
    BotCommand("cancel", "Отменить редактирование"),
    BotCommand("resetprompt", "Восстановить исходный промпт"),
    BotCommand("watch", "Следить за стримером"),
    BotCommand("unwatch", "Отключить уведомления"),
    BotCommand("list", "Показать подписки"),
    BotCommand("message", "Выбрать профиль для ручного сообщения"),
    BotCommand("sms", "Подготовить сообщение с подтверждением"),
]


USER_COMMANDS = [c for c in COMMANDS if c.command not in {"users", "ban", "unban"}]


async def prompt_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not await authorize(update): return
    section = query.data.split(":", 1)[1]
    uid = update.effective_user.id
    if section == "personality":
        current = viewer_settings.get("BOT_PERSONALITY", os.environ.get("BOT_PERSONALITY", ""))
        prompt_section_pending[uid] = section
        reply = f"Личность сейчас:\n{current}\n\nОтправь новый текст одним сообщением, чтобы заменить."
    elif section == "humor":
        current = viewer_settings.get("HUMOR_STYLE", os.environ.get("HUMOR_STYLE", ""))
        prompt_section_pending[uid] = section
        reply = f"Стиль юмора сейчас:\n{current}\n\nОтправь новый текст одним сообщением, чтобы заменить."
    elif section == "system":
        prompt_section_pending[uid] = section
        current = PROMPT_FILE.read_text(encoding="utf-8")
        reply = current[:3500] + ("\n…" if len(current) > 3500 else "") + "\n\nОтправь новый system prompt одним сообщением."
    elif section == "style":
        prompt_section_pending[uid] = section
        reply = "Текущие CHATTINESS=" + viewer_settings.get("CHATTINESS", os.environ.get("CHATTINESS", "0.6")) + ", SARCASM_LEVEL=" + viewer_settings.get("SARCASM_LEVEL", os.environ.get("SARCASM_LEVEL", "1")) + ". Отправь: CHATTINESS=0.6, SARCASM_LEVEL=1"
    else:
        reply = "\n\n".join(profile_status(n) for n in bot_configs) or "Профилей пока нет. Создать профиль: /addbot."
    await query.message.reply_text(reply)


async def connect_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not await authorize(update): return
    name = query.data.split("|", 1)[1]
    if name not in bot_configs:
        await query.edit_message_text("Профиль не найден. Посмотри список командой /bots.")
        return
    if not os.environ.get("TWITCH_CLIENT_ID", "").strip():
        await query.edit_message_text("В Railway не задан TWITCH_CLIENT_ID.")
        return
    active = auth_processes.get(_runtime_key(name))
    if active and active.returncode is None:
        await query.edit_message_text(f"Авторизация профиля {name} уже идёт.")
        return
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(BASE_DIR / "auth.py"),
            cwd=str(BASE_DIR), env=viewer_env(name),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        auth_processes[_runtime_key(name)] = proc
        await query.edit_message_text(
            f"Подключаю Twitch-профиль {name}. Следуй инструкции и коду, которые пришлю следующим сообщением.")
        asyncio.create_task(_forward_auth_output(
            name, proc, update.effective_chat.id, ctx.bot, _runtime_key(name), DATA_DIR))
    except Exception as exc:
        auth_processes.pop(_runtime_key(name), None)
        if "proc" in locals() and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        await query.edit_message_text(f"Не удалось начать авторизацию: {type(exc).__name__}")


async def viewer_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not await authorize(update): return
    action, name = query.data.split(":", 1)[1].split("|", 1)
    try:
        if action == "on":
            started = await launch_viewer(name)
            reply = f"Профиль {name} запускается." if started else f"Профиль {name} уже запущен."
        else:
            stopped = await stop_viewer(name)
            reply = f"Профиль {name} остановлен." if stopped else f"Профиль {name} сейчас не запущен."
    except Exception as exc:
        reply = str(exc)
    await query.edit_message_text(reply)


async def cmd_delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update): return
    if not ctx.args or not ctx.args[0].isdigit():
        await update.effective_message.reply_text("Укажи ID профиля: /delete 5. Список: /bots")
        return
    profile_id = int(ctx.args[0])
    name = next((n for n, c in bot_configs.items() if int(c.get("id", -1)) == profile_id), None)
    if name is None:
        await update.effective_message.reply_text(f"Профиль с ID {profile_id} не найден.")
        return
    await stop_viewer(name)
    bot_configs.pop(name)
    save_bot_configs()
    for path in (_bot_token_path(name), DATA_DIR / ("bot.db" if name == "default" else f"bot_{name}.db")):
        path.unlink(missing_ok=True)
    await update.effective_message.reply_text(f"Профиль #{profile_id} «{name}» и его Twitch-токен удалены.")


async def admin_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update, admin=True): return
    users = list(data.setdefault("users", {}).values())
    rows = [f"{u.get('name') or 'без имени'} (@{u.get('username') or 'нет username'}) — ID {u['id']}" +
            (" 🚫" if int(u['id']) in data.get("banned_users", []) else "") for u in users]
    await update.effective_message.reply_text("Пользователи бота:\n" + "\n".join(rows) if rows else "Пользователей пока нет.")


async def admin_ban(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update, admin=True): return
    if not ctx.args or not ctx.args[0].isdigit():
        await update.effective_message.reply_text("Формат: /ban TELEGRAM_ID")
        return
    uid = int(ctx.args[0])
    if uid == ADMIN_ID:
        await update.effective_message.reply_text("Нельзя заблокировать владельца.")
        return
    if uid not in data.setdefault("banned_users", []): data["banned_users"].append(uid)
    save()
    await update.effective_message.reply_text(f"Пользователь {uid} заблокирован.")


async def admin_unban(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update, admin=True): return
    if not ctx.args or not ctx.args[0].isdigit():
        await update.effective_message.reply_text("Формат: /unban TELEGRAM_ID")
        return
    uid = int(ctx.args[0])
    data["banned_users"] = [x for x in data.setdefault("banned_users", []) if int(x) != uid]
    save()
    await update.effective_message.reply_text(f"Пользователь {uid} разблокирован.")


async def post_init(app: Application):
    global watcher_task
    await app.bot.delete_my_commands()
    await app.bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeAllPrivateChats())
    if ADMIN_ID:
        await app.bot.set_my_commands(COMMANDS, scope=BotCommandScopeChat(chat_id=ADMIN_ID))
    await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    watcher_task = asyncio.create_task(watcher(app), name="stream-notifications")


async def post_shutdown(app: Application):
    global watcher_task
    if watcher_task:
        watcher_task.cancel()
        await asyncio.gather(watcher_task, return_exceptions=True)
    for key, proc in list(viewer_processes.items()):
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        viewer_processes.pop(key, None)
    for name, proc in list(auth_processes.items()):
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        auth_processes.pop(name, None)


def main():
    ensure_runtime_files()
    app = (Application.builder().token(TELEGRAM_TOKEN)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    for command, callback in (
        ("start", cmd_start), ("instruction", cmd_help), ("help", cmd_help),
        ("watch", cmd_watch), ("unwatch", cmd_unwatch), ("list", cmd_list),
        ("message", cmd_message), ("sms", cmd_sms),
        ("addbot", cmd_addbot), ("setchannel", cmd_setchannel), ("bots", cmd_bots),
        ("viewer_auth", cmd_viewer_auth), ("connect", cmd_viewer_auth),
        ("viewer_on", cmd_viewer_on), ("on", cmd_viewer_on),
        ("viewer_off", cmd_viewer_off), ("off", cmd_viewer_off),
        ("viewer_status", cmd_viewer_status), ("status", cmd_viewer_status),
        ("delete", cmd_delete), ("users", admin_users), ("ban", admin_ban), ("unban", admin_unban),
        ("notepad", cmd_notepad), ("notepad_file", cmd_notepad_file),
        ("cancel", cmd_cancel), ("resetprompt", cmd_resetprompt),
    ):
        app.add_handler(CommandHandler(command, scoped_handler(callback)))
    app.add_handler(CallbackQueryHandler(scoped_handler(prompt_callback), pattern=r"^prompt:"))
    app.add_handler(CallbackQueryHandler(scoped_handler(connect_callback), pattern=r"^connect\|"))
    app.add_handler(CallbackQueryHandler(scoped_handler(viewer_callback), pattern=r"^viewer:"))
    app.add_handler(CallbackQueryHandler(scoped_handler(manual_callback), pattern=r"^(manual:|sms:|mch\|)"))
    app.add_handler(CallbackQueryHandler(scoped_handler(watch_ack_callback), pattern=r"^watch:ack\|"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, scoped_handler(handle_prompt_text)))
    app.add_handler(MessageHandler(filters.Document.ALL, scoped_handler(handle_prompt_document)))
    app.run_polling()


if __name__ == "__main__":
    main()
