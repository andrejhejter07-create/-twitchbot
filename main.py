"""Telegram control plane for Twitch AI Viewer and live notifications."""
import asyncio
import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path

import httpx
from telegram import BotCommand, MenuButtonCommands, Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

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
DATA_FILE = Path(os.environ.get("NOTIFICATION_DATA_FILE", str(DATA_DIR / "notifications.json")))
PROMPT_FILE = Path(os.environ.get("SYSTEM_PROMPT_FILE", str(DATA_DIR / "system_prompt.txt")))
BLOCKLIST_FILE = Path(os.environ.get("BLOCKLIST_FILE", str(DATA_DIR / "blocklist.txt")))
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
CLIENT_ID = os.environ.get("TWITCH_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]

PROMPT_SOURCE = BASE_DIR / "prompts" / "system_prompt.txt"
BLOCKLIST_SOURCE = BASE_DIR / "prompts" / "blocklist.txt"
viewer_process = None
auth_process = None
watcher_task = None
app_token = {"value": None}
data = {"subs": {}, "live": {}}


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


async def require_admin(update):
    # This shared bot is intentionally open to every Telegram user.
    return True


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
    live = set()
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
                live.add(stream["user_login"].lower())
    return live


async def watcher(app):
    while True:
        try:
            logins = list(data.get("subs", {}).keys())
            if logins:
                live_now = await fetch_live(logins)
                for login in logins:
                    was_live = data.setdefault("live", {}).get(login, False)
                    is_live = login in live_now
                    if is_live and not was_live:
                        for chat_id in list(data["subs"].get(login, [])):
                            await app.bot.send_message(chat_id,
                                f"🔴 {login} начал стрим!\nhttps://twitch.tv/{login}")
                    data["live"][login] = is_live
                save()
        except Exception as exc:
            log.error("Ошибка проверки стримов: %s", type(exc).__name__)
        await asyncio.sleep(30)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "Управление Twitch AI Viewer:\n"
        "/viewer_auth — подключить Twitch-аккаунт\n"
        "/viewer_on и /viewer_off — запустить или остановить анализ чата\n"
        "/viewer_status — статус бота\n"
        "/getprompt и /setprompt — посмотреть или изменить промпт\n\n"
        "Уведомления о стримах: /watch, /unwatch, /list.\n"
        "Команды управления и промпт общие и доступны всем пользователям.\n"
        "Список команд доступен через меню слева от поля ввода.")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, ctx)


async def cmd_watch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.effective_message.reply_text("Формат: /watch ник_стримера или ссылка на Twitch")
        return
    login = parse_login(ctx.args[0])
    chat_id = update.effective_chat.id
    subscribers = data.setdefault("subs", {}).setdefault(login, [])
    if chat_id not in subscribers:
        subscribers.append(chat_id)
    save()
    await update.effective_message.reply_text(f"Слежу за {login}; напишу, когда начнётся стрим.")


async def cmd_unwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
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
    chat_id = update.effective_chat.id
    mine = [login for login, ids in data.get("subs", {}).items() if chat_id in ids]
    await update.effective_message.reply_text(
        "Твои подписки:\n" + "\n".join(mine) if mine else "Подписок пока нет.")


def viewer_env():
    env = os.environ.copy()
    env["DATA_DIR"] = str(DATA_DIR)
    env["SYSTEM_PROMPT_FILE"] = str(PROMPT_FILE)
    env["BLOCKLIST_FILE"] = str(BLOCKLIST_FILE)
    env["LOG_FILE"] = str(DATA_DIR / "bot.log")
    return env


def viewer_missing_settings():
    required = ("GEMINI_API_KEY", "TWITCH_CLIENT_ID", "TWITCH_BOT_USERNAME", "TWITCH_CHANNEL")
    return [name for name in required if not os.environ.get(name, "").strip()]


async def launch_viewer():
    global viewer_process
    if viewer_process and viewer_process.returncode is None:
        return False
    missing = viewer_missing_settings()
    if missing:
        raise RuntimeError("В Railway не заданы переменные: " + ", ".join(missing))
    if not (DATA_DIR / "tokens.json").exists():
        raise RuntimeError("Сначала подключи Twitch командой /viewer_auth.")
    viewer_process = await asyncio.create_subprocess_exec(
        sys.executable, "-u", str(BASE_DIR / "bot.py"),
        cwd=str(BASE_DIR), env=viewer_env())
    return True


async def stop_viewer():
    global viewer_process
    proc = viewer_process
    if not proc or proc.returncode is not None:
        viewer_process = None
        return False
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=10)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
    viewer_process = None
    return True


async def cmd_viewer_on(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update):
        return
    try:
        started = await launch_viewer()
        await update.effective_message.reply_text(
            "Twitch AI Viewer запускается. Команда /viewer_status покажет состояние."
            if started else "Twitch AI Viewer уже запущен.")
    except Exception as exc:
        await update.effective_message.reply_text(str(exc))


async def cmd_viewer_off(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update):
        return
    stopped = await stop_viewer()
    await update.effective_message.reply_text("Twitch AI Viewer остановлен." if stopped
                                              else "Twitch AI Viewer сейчас не запущен.")


async def cmd_viewer_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update):
        return
    if viewer_process and viewer_process.returncode is None:
        status = "запущен"
    elif viewer_process:
        status = f"завершился с кодом {viewer_process.returncode}"
    else:
        status = "остановлен"
    auth_status = "идёт авторизация Twitch" if auth_process and auth_process.returncode is None else "Twitch не авторизуется"
    await update.effective_message.reply_text(f"AI Viewer: {status}. {auth_status}.")


async def _forward_auth_output(proc, chat_id, telegram_bot):
    global auth_process
    try:
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                await telegram_bot.send_message(chat_id, line[:3900])
        code = await proc.wait()
        await telegram_bot.send_message(
            chat_id,
            "Авторизация Twitch завершилась успешно." if code == 0
            else f"Авторизация Twitch завершилась с ошибкой (код {code}). Проверь логи Railway.")
    except Exception as exc:
        log.error("Не удалось передать статус авторизации в Telegram: %s", type(exc).__name__)
    finally:
        if auth_process is proc:
            auth_process = None


async def cmd_viewer_auth(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    global auth_process
    if not await require_admin(update):
        return
    if not os.environ.get("TWITCH_CLIENT_ID", "").strip():
        await update.effective_message.reply_text("Сначала добавь TWITCH_CLIENT_ID в переменные Railway.")
        return
    if auth_process and auth_process.returncode is None:
        await update.effective_message.reply_text("Авторизация уже идёт; проверь сообщения выше.")
        return
    try:
        auth_process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(BASE_DIR / "auth.py"),
            cwd=str(BASE_DIR), env=viewer_env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        await update.effective_message.reply_text(
            "Начинаю безопасное подключение Twitch. Следуй инструкции и коду, которые пришлю следующим сообщением.")
        asyncio.create_task(_forward_auth_output(auth_process, update.effective_chat.id, ctx.bot))
    except Exception as exc:
        auth_process = None
        await update.effective_message.reply_text(f"Не удалось начать авторизацию: {type(exc).__name__}")


async def cmd_getprompt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        prompt = PROMPT_FILE.read_text(encoding="utf-8")
    except OSError:
        await update.effective_message.reply_text("Файл промпта пока не найден.")
        return
    for offset in range(0, len(prompt), 3800):
        await update.effective_message.reply_text(prompt[offset:offset + 3800])


async def cmd_prompt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await cmd_getprompt(update, ctx)


prompt_editors = set()


async def cmd_notepad(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    prompt_editors.add(user_id)
    try:
        content = PROMPT_FILE.read_bytes()
    except OSError:
        content = b""
    if content:
        from io import BytesIO
        from telegram import InputFile
        document = InputFile(BytesIO(content), filename="system_prompt.txt")
        await ctx.bot.send_document(
            chat_id=update.effective_chat.id,
            document=document,
            caption="Это текущий system prompt. Отредактируй файл и отправь его сюда как .txt. "
                    "Можно также отправить новый текст сообщением. Отмена: /cancel.")
    else:
        await update.effective_message.reply_text(
            "Отправь сюда новый текст промпта или .txt файл. Отмена: /cancel.")


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    prompt_editors.discard(update.effective_user.id)
    await update.effective_message.reply_text("Редактирование промпта отменено.")


async def handle_prompt_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id not in prompt_editors:
        return
    try:
        reply = await _save_prompt(update.effective_message.text or "")
    except ValueError as exc:
        await update.effective_message.reply_text(str(exc))
        return
    prompt_editors.discard(user_id)
    await update.effective_message.reply_text(reply)


async def handle_prompt_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id not in prompt_editors:
        return
    document = update.effective_message.document
    if not document.file_name or not document.file_name.lower().endswith(".txt"):
        await update.effective_message.reply_text("Нужен файл .txt. Редактирование ещё открыто.")
        return
    if document.file_size and document.file_size > 64 * 1024:
        await update.effective_message.reply_text("Файл промпта больше 64 КБ.")
        return
    try:
        telegram_file = await document.get_file()
        raw = await telegram_file.download_as_bytearray()
        prompt = bytes(raw).decode("utf-8")
        reply = await _save_prompt(prompt)
    except (UnicodeDecodeError, ValueError) as exc:
        await update.effective_message.reply_text(f"Не удалось сохранить: {exc}")
        return
    except Exception as exc:
        await update.effective_message.reply_text(f"Не удалось прочитать файл: {type(exc).__name__}")
        return
    prompt_editors.discard(user_id)
    await update.effective_message.reply_text(reply)


async def _save_prompt(prompt):
    global viewer_process
    prompt = prompt.strip()
    if not prompt:
        raise ValueError("Промпт не может быть пустым.")
    if len(prompt.encode("utf-8")) > 64 * 1024:
        raise ValueError("Файл промпта больше 64 КБ.")
    PROMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROMPT_FILE.write_text(prompt + "\n", encoding="utf-8")
    if viewer_process and viewer_process.returncode is None:
        await stop_viewer()
        try:
            await launch_viewer()
            return "Промпт сохранён. AI Viewer перезапущен с новым характером."
        except Exception as exc:
            return f"Промпт сохранён, но бот не запустился: {exc}"
    return "Промпт сохранён. Новая версия применится при /viewer_on."


async def cmd_setprompt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.effective_message.text or ""
    prompt = text.partition(" ")[2]
    if not prompt.strip():
        await update.effective_message.reply_text("Формат: /setprompt новый текст промпта. Для редактирования файла используй /notepad.")
        return
    try:
        reply = await _save_prompt(prompt)
    except ValueError as exc:
        reply = str(exc)
    await update.effective_message.reply_text(reply)


async def cmd_resetprompt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update):
        return
    if not PROMPT_SOURCE.exists():
        await update.effective_message.reply_text("Исходный промпт не найден в проекте.")
        return
    shutil.copyfile(PROMPT_SOURCE, PROMPT_FILE)
    if viewer_process and viewer_process.returncode is None:
        await stop_viewer()
        try:
            await launch_viewer()
            reply = "Исходный промпт восстановлен; AI Viewer перезапущен."
        except Exception as exc:
            reply = f"Промпт восстановлен, но бот не запустился: {exc}"
    else:
        reply = "Исходный промпт восстановлен."
    await update.effective_message.reply_text(reply)


COMMANDS = [
    BotCommand("start", "Открыть управление ботом"),
    BotCommand("help", "Показать список команд"),
    BotCommand("viewer_auth", "Подключить Twitch"),
    BotCommand("viewer_on", "Запустить AI Viewer"),
    BotCommand("viewer_off", "Остановить AI Viewer"),
    BotCommand("viewer_status", "Проверить состояние AI Viewer"),
    BotCommand("prompt", "Показать текущий system prompt"),
    BotCommand("getprompt", "Показать текущий system prompt"),
    BotCommand("setprompt", "Заменить промпт текстом"),
    BotCommand("notepad", "Редактировать system_prompt.txt"),
    BotCommand("cancel", "Отменить редактирование"),
    BotCommand("resetprompt", "Восстановить исходный промпт"),
    BotCommand("watch", "Следить за стримером"),
    BotCommand("unwatch", "Отключить уведомления"),
    BotCommand("list", "Показать подписки"),
]


async def post_init(app: Application):
    global watcher_task
    await app.bot.set_my_commands(COMMANDS)
    await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    watcher_task = asyncio.create_task(watcher(app), name="stream-notifications")


async def post_shutdown(app: Application):
    global watcher_task, auth_process
    if watcher_task:
        watcher_task.cancel()
        await asyncio.gather(watcher_task, return_exceptions=True)
    await stop_viewer()
    if auth_process and auth_process.returncode is None:
        auth_process.terminate()
        try:
            await asyncio.wait_for(auth_process.wait(), timeout=5)
        except asyncio.TimeoutError:
            auth_process.kill()
            await auth_process.wait()


def main():
    ensure_runtime_files()
    app = (Application.builder().token(TELEGRAM_TOKEN)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    for command, callback in (
        ("start", cmd_start), ("help", cmd_help),
        ("watch", cmd_watch), ("unwatch", cmd_unwatch), ("list", cmd_list),
        ("viewer_auth", cmd_viewer_auth), ("viewer_on", cmd_viewer_on),
        ("viewer_off", cmd_viewer_off), ("viewer_status", cmd_viewer_status),
        ("prompt", cmd_prompt), ("getprompt", cmd_getprompt),
        ("setprompt", cmd_setprompt), ("notepad", cmd_notepad),
        ("cancel", cmd_cancel), ("resetprompt", cmd_resetprompt),
    ):
        app.add_handler(CommandHandler(command, callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_prompt_text))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_prompt_document))
    app.run_polling()


if __name__ == "__main__":
    main()
