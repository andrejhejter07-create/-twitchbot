import os, re, json, asyncio, logging
import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
CLIENT_ID = os.environ["TWITCH_CLIENT_ID"]
CLIENT_SECRET = os.environ["TWITCH_CLIENT_SECRET"]
DATA_FILE = "data.json"

data = {"subs": {}, "live": {}}
if os.path.exists(DATA_FILE):
    data = json.load(open(DATA_FILE, encoding="utf-8"))

def save():
    json.dump(data, open(DATA_FILE, "w", encoding="utf-8"), ensure_ascii=False)

def parse_login(text):
    text = text.strip().lower()
    m = re.search(r"twitch\.tv/([a-z0-9_]+)", text)
    return m.group(1) if m else text.lstrip("@")

_token = {"value": None}

async def get_app_token(client):
    r = await client.post("https://id.twitch.tv/oauth2/token", params={
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
        "grant_type": "client_credentials"})
    _token["value"] = r.json()["access_token"]

async def fetch_live(logins):
    result = set()
    async with httpx.AsyncClient(timeout=15) as client:
        if not _token["value"]:
            await get_app_token(client)
        for i in range(0, len(logins), 100):
            chunk = logins[i:i+100]
            params = [("user_login", l) for l in chunk]
            headers = {"Client-Id": CLIENT_ID, "Authorization": f"Bearer {_token['value']}"}
            r = await client.get("https://api.twitch.tv/helix/streams", params=params, headers=headers)
            if r.status_code == 401:
                await get_app_token(client)
                continue
            for s in r.json().get("data", []):
                result.add(s["user_login"].lower())
    return result

async def watcher(app):
    while True:
        try:
            logins = list(data["subs"].keys())
            if logins:
                live_now = await fetch_live(logins)
                for login in logins:
                    was = data["live"].get(login, False)
                    now = login in live_now
                    if now and not was:
                        for chat_id in data["subs"][login]:
                            await app.bot.send_message(chat_id,
                                f"🔴 {login} начал стрим!\nhttps://twitch.tv/{login}")
                    data["live"][login] = now
                save()
        except Exception as e:
            logging.error(f"watcher: {e}")
        await asyncio.sleep(30)

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Команды:\n/watch ник_или_ссылка — следить за стримером\n"
        "/unwatch ник — перестать\n/list — мои подписки")

async def cmd_watch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("Напиши: /watch ник или ссылку")
        return
    login = parse_login(ctx.args[0])
    chat_id = update.effective_chat.id
    subs = data["subs"].setdefault(login, [])
    if chat_id not in subs:
        subs.append(chat_id)
    save()
    await update.message.reply_text(f"Слежу за {login}. Пришлю сообщение, когда он выйдет в эфир.")

async def cmd_unwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        return
    login = parse_login(ctx.args[0])
    chat_id = update.effective_chat.id
    if login in data["subs"] and chat_id in data["subs"][login]:
        data["subs"][login].remove(chat_id)
        if not data["subs"][login]:
            del data["subs"][login]
        save()
    await update.message.reply_text(f"Больше не слежу за {login}.")

async def cmd_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    mine = [l for l, ids in data["subs"].items() if chat_id in ids]
    await update.message.reply_text("Твои подписки:\n" + "\n".join(mine) if mine else "Подписок нет.")

import time
import google.generativeai as genai
from twitchio.ext import commands as tcommands
from telegram.ext import MessageHandler, filters

genai.configure(api_key=os.environ["GEMINI_API_KEY"])
MAX_BOTS = 4

data.setdefault("bots", {})
running = {}

class ChatBot(tcommands.Bot):
    def __init__(self, bot_id, cfg):
        super().__init__(token=cfg["oauth"], prefix="!", initial_channels=[cfg["channel"]])
        self.cfg = cfg
        self.bot_id = bot_id
        self.history = []
        self.last_reply = 0
        self.model = genai.GenerativeModel(
            "gemini-1.5-flash", system_instruction=cfg["prompt"])

    async def event_message(self, message):
        if message.echo or not message.content:
            return
        self.history.append(f"{message.author.name}: {message.content}")
        self.history = self.history[-20:]
        now = time.time()
        if now - self.last_reply < 8:
            return
        prompt = ("Вот последние сообщения чата:\n" + "\n".join(self.history) +
                  "\n\nЕсли в чате идёт живой диалог, коротко ответь в своём характере. "
                  "Если диалога нет, ответь ровно словом SKIP.")
        try:
            resp = await asyncio.to_thread(self.model.generate_content, prompt)
            text = resp.text.strip()
            if text and text != "SKIP":
                self.last_reply = now
                await message.channel.send(text[:400])
                self.history.append(f"{self.cfg['nick']}: {text}")
        except Exception as e:
            logging.error(f"gemini {self.bot_id}: {e}")

async def start_bot(bot_id):
    cfg = data["bots"][bot_id]
    bot = ChatBot(bot_id, cfg)
    task = asyncio.create_task(bot.start())
    running[bot_id] = (bot, task)

async def stop_bot(bot_id):
    if bot_id in running:
        bot, task = running.pop(bot_id)
        await bot.close()
        task.cancel()

ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))

async def cmd_addbot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Добавлять ботов может только владелец.")
        return
    if len(ctx.args) < 4:
        await update.message.reply_text(
            "Формат: /addbot имя ник_бота oauth_токен канал_стримера\n"
            "Потом промпт характера отдельной командой: /setprompt имя текст")
        return
    name, nick, oauth, channel = ctx.args[:4]
    if len(data["bots"]) >= MAX_BOTS and name not in data["bots"]:
        await update.message.reply_text(f"Максимум {MAX_BOTS} ботов.")
        return
    if not oauth.startswith("oauth:"):
        oauth = "oauth:" + oauth
    data["bots"][name] = {"nick": nick, "oauth": oauth,
        "channel": parse_login(channel), "prompt": "Ты дружелюбный зритель чата."}
    save()
    await update.message.reply_text(f"Бот {name} добавлен. Запуск: /on {name}")
    try:
        await update.message.delete()
    except Exception:
        pass

async def cmd_setprompt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID or len(ctx.args) < 2:
        return
    name = ctx.args[0]
    if name in data["bots"]:
        data["bots"][name]["prompt"] = " ".join(ctx.args[1:])
        save()
        await update.message.reply_text("Промпт обновлён. Перезапусти бота: /off и /on")

async def cmd_on(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID or not ctx.args:
        return
    name = ctx.args[0]
    if name not in data["bots"]:
        await update.message.reply_text("Такого бота нет.")
        return
    await start_bot(name)
    await update.message.reply_text(f"{name} запущен.")

async def cmd_off(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID or not ctx.args:
        return
    await stop_bot(ctx.args[0])
    await update.message.reply_text(f"{ctx.args[0]} остановлен.")

async def cmd_bots(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    lines = [f"{n}: канал {c['channel']}, {'работает' if n in running else 'выключен'}"
             for n, c in data["bots"].items()]
    await update.message.reply_text("\n".join(lines) if lines else "Ботов пока нет.")

async def post_init(app):
    asyncio.create_task(watcher(app))
    for name in data["bots"]:
        if data["bots"][name].get("autostart", True):
            await start_bot(name)

def main():
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("watch", cmd_watch))
    app.add_handler(CommandHandler("unwatch", cmd_unwatch))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("addbot", cmd_addbot))
    app.add_handler(CommandHandler("setprompt", cmd_setprompt))
    app.add_handler(CommandHandler("on", cmd_on))
    app.add_handler(CommandHandler("off", cmd_off))
    app.add_handler(CommandHandler("bots", cmd_bots))
    app.run_polling()

if __name__ == "__main__":
    main()
