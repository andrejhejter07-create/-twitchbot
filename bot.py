"""Автономный ИИ-зритель Twitch: оркестратор.

    python bot.py             # обычный запуск (режим задаётся DRY_RUN в .env)
    python bot.py --check     # проверка Twitch-токена, канала и модели Gemini, без подключения к чату
    python bot.py --demo      # один тестовый запрос к Gemini на выдуманном чате (тратит 1 запрос квоты)
    python bot.py --clear-data  # удалить сохранённую историю чата и отправленные сообщения
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import random
import sys
import time
from collections import Counter
from pathlib import Path

from config import Config, ConfigError, load_config
from context_manager import ChatContext
from decision_engine import DecisionEngine
from gemini_client import GeminiClient, GeminiError, QuotaTracker
from logger_config import register_secret, setup_logging
from message_filter import IncomingFilter, load_blocklist, validate_outgoing
from models import ChatMessage
from rate_limiter import SendLimiter
from storage import Storage

log = logging.getLogger("bot.main")


class SingleInstanceLock:
    """Не даёт запустить второй экземпляр бота (блокировка файла средствами ОС, снимается при падении процесса)."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._fh.close()
            self._fh = None
            return False
        return True

    def release(self) -> None:
        if self._fh:
            try:
                if os.name == "nt":
                    import msvcrt
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self._fh.close()
            self._fh = None


class Bot:
    def __init__(self, cfg: Config, storage: Storage, engine: DecisionEngine, limiter: SendLimiter,
                 quota: QuotaTracker, twitch, blocklist: list[str] | None = None,
                 clock=time.time, sleep=asyncio.sleep, rng: random.Random | None = None):
        self.cfg = cfg
        self.storage = storage
        self.engine = engine
        self.limiter = limiter
        self.quota = quota
        self.twitch = twitch  # объект с send_message(channel, text) и channel_ids
        self.blocklist = blocklist or []
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self.incoming = IncomingFilter(cfg.twitch_bot_username, cfg.ignored_users,
                                       shared_account=cfg.use_own_account)
        self.contexts: dict[str, ChatContext] = {
            ch: ChatContext(ch, cfg.twitch_bot_username, cfg.context_memory_messages,
                            cfg.context_prompt_messages, cfg.context_max_chars, cfg.summary_every_dropped,
                            detect_mentions=not cfg.use_own_account, notes_max=cfg.viewer_notes_max_users)
            for ch in cfg.twitch_channels}
        self.stats: Counter = Counter()
        self.paused = False
        self._last_gemini_state = "ok"
        self.pause_file = cfg.data_dir / "PAUSE"

    # ---------- восстановление после перезапуска ----------
    def restore_state(self) -> None:
        now = self._clock()
        for ch, ctx in self.contexts.items():
            self.limiter.restore(ch, self.storage.sent_timestamps(ch, now - 3600))
            for ts, text in self.storage.recent_sent(ch, 10):
                ctx.add_bot_message(text, ts, show_in_log=False)
            if self.cfg.viewer_notes and self.cfg.persist_viewer_notes:
                horizon = now - self.cfg.viewer_notes_retention_days * 86400
                self.storage.purge_notes(horizon)
                for login, note, ts in self.storage.load_notes(ch, horizon):
                    ctx.load_note(login, note, ts)
            if self.cfg.persist_chat_history:
                self.storage.purge_chat(now - self.cfg.history_retention_hours * 3600)
                for ts, login, text, is_streamer in self.storage.load_chat(
                        ch, now - self.cfg.history_retention_hours * 3600, self.cfg.context_memory_messages):
                    ctx.add_historic(ts, login, text, is_streamer)

    # ---------- этапы 1-3: приём сообщения ----------
    async def on_message(self, msg: ChatMessage) -> None:
        self.stats["received"] += 1
        ctx = self.contexts.get(msg.channel_login)
        if ctx is None:
            return
        if self._is_control(msg):
            self._handle_control(msg, ctx)
            return
        result = self.incoming.check(msg)
        if not result.accepted:
            self.stats[f"filtered_{result.reason}"] += 1
            log.debug("Отфильтровано (%s): %s", result.reason, msg.user_login)
            return
        ctx.add(msg)
        self.limiter.note_human_message(msg.channel_login)
        self.stats["accepted"] += 1
        if self.cfg.persist_chat_history:
            self.storage.save_chat(msg.channel_login, msg.timestamp, msg.user_login, msg.text, msg.is_broadcaster)

    def _is_control(self, msg: ChatMessage) -> bool:
        return (msg.text.strip().lower().startswith(self.cfg.control_prefix)
                and (msg.is_broadcaster or msg.is_moderator))

    def _handle_control(self, msg: ChatMessage, ctx: ChatContext) -> None:
        arg = msg.text.strip().lower()[len(self.cfg.control_prefix):].strip()
        if arg == "pause":
            self.paused = True
            log.warning("Пауза включена командой от %s", msg.user_login)
        elif arg == "resume":
            self.paused = False
            log.warning("Пауза снята командой от %s", msg.user_login)
        elif arg == "status":
            req, _, _ = self.quota.today()
            log.info("СТАТУС: пауза=%s dry_run=%s запросов Gemini сегодня=%d", self.paused, self.cfg.dry_run, req)
        elif arg == "clear":
            ctx.clear()
            log.warning("Память канала очищена командой от %s", msg.user_login)

    def _is_paused(self) -> bool:
        return self.paused or self.pause_file.exists()

    # ---------- этапы 4-10: цикл решений ----------
    async def tick(self, channel: str) -> None:
        ctx = self.contexts[channel]
        now = self._clock()
        sit = ctx.situation(now)
        if self.cfg.use_own_account and sit.asks_if_bot:
            ctx.mark_checked()
            self.stats["asks_if_bot_skipped"] += 1
            log.info("[%s] В чате спрашивают, бот ли это. Молчу, ответить должен владелец аккаунта", channel)
            return
        ok, why = self.engine.should_consult(sit, self.limiter.can_send(channel), self._is_paused())
        if not ok:
            log.debug("[%s] к Gemini не обращаюсь: %s", channel, why)
            return
        log.info("[%s] Обращаюсь к Gemini: %s", channel, why)
        try:
            decision, p_tok, o_tok = await self.engine.decide(ctx, sit, channel)
        except GeminiError as exc:
            self._report_gemini_problem(exc)
            return
        self._last_gemini_state = "ok"
        ctx.mark_checked()
        self.stats["gemini_calls"] += 1
        ctx.apply_decision(decision.topic, decision.summary)
        if self.cfg.viewer_notes:
            for login, note in decision.viewer_notes.items():
                saved = ctx.set_note(login, note, now)
                if saved:
                    self.stats["notes_saved"] += 1
                    log.info("[%s] Заметка о %s: %s", channel, login, saved)
                    if self.cfg.persist_viewer_notes:
                        self.storage.save_note(channel, login.lower(), saved, now)
                else:
                    log.debug("[%s] Заметка о %s отклонена", channel, login)
        if not decision.parsed_ok:
            log.warning("[%s] Некорректный ответ Gemini (%s) — молчу", channel, decision.reason)
            return
        if not decision.should_reply:
            log.info("[%s] Решил промолчать: %s (токены: %d+%d)", channel, decision.reason or "без причины", p_tok, o_tok)
            return
        ok, text, bad = validate_outgoing(
            decision.message, self.cfg.max_message_length, ctx.recent_bot_texts(), self.blocklist,
            allow_mentions=self.cfg.address_users, known_users=ctx.recent_users(),
            blocked_mentions=ctx.recently_mentioned(self._clock(), self.cfg.mention_cooldown_seconds),
            own_login=self.cfg.twitch_bot_username)
        if not ok:
            self.stats["rejected_output"] += 1
            log.info("[%s] Ответ отклонён проверкой (%s): %r", channel, bad, decision.message[:80])
            return
        can, why = self.limiter.can_send(channel)
        if not can:
            log.info("[%s] Готовое сообщение не отправлено: %s", channel, why)
            return
        log.info("[%s] Решил ответить: %s", channel, decision.reason or "без причины")
        await self._deliver(channel, ctx, text)

    async def _deliver(self, channel: str, ctx: ChatContext, text: str) -> None:
        await self._sleep(self._rng.uniform(1.0, 3.5))  # небольшая «человеческая» задержка
        if self._is_paused():
            return
        now = self._clock()
        if self.cfg.dry_run:
            log.info("[%s] [DRY_RUN] Бот написал бы: %s", channel, text)
            self.limiter.record_send(channel)
            ctx.record_mentions(text, now)
            ctx.add_bot_message(text, now, show_in_log=False)
            self.stats["dry_run_messages"] += 1
            return
        self.incoming.register_sent(text, now)
        result = await self.twitch.send_message(channel, text)
        if result.ok:
            self.incoming.register_sent_id(result.message_id)
            self.limiter.record_send(channel)
            self.storage.record_sent(channel, text, now)
            ctx.record_mentions(text, now)
            ctx.add_bot_message(text, now)
            self.stats["sent"] += 1
            log.info("[%s] Отправлено: %s", channel, text)
            return
        self.stats["send_failed"] += 1
        self.limiter.record_failure(fatal=result.fatal, reason=result.reason)
        log.error("[%s] Не удалось отправить (HTTP %s): %s", channel, result.status, result.reason)
        if result.fatal:
            log.error("Отправка отключена до перезапуска. Проверь, не забанен ли аккаунт бота и права токена.")

    def _report_gemini_problem(self, exc: GeminiError) -> None:
        state = exc.kind
        if exc.kind == "empty":
            log.warning("Gemini вернул пустой ответ — молчу")
            return
        if exc.kind == "self_limit":
            log.debug("Собственный лимит запросов: %s", exc)
            return
        if state != self._last_gemini_state:  # не спамим одинаковыми сообщениями
            texts = {
                "quota_daily": "Бесплатная квота Gemini на сегодня исчерпана — перехожу в режим наблюдения до сброса "
                               "(полночь по тихоокеанскому времени).",
                "rate_limited": "Gemini ограничил частоту запросов (429) — пауза, режим наблюдения.",
                "unavailable": "Gemini временно недоступен — режим наблюдения, попробую позже.",
                "fatal": "Gemini отклонил запрос (ключ/модель/параметры). Исправь .env и перезапусти бота. "
                         f"Детали: {exc}",
            }
            log.error(texts.get(exc.kind, str(exc)))
            self._last_gemini_state = state

    async def decision_loop(self) -> None:
        while True:
            await self._sleep(self._rng.uniform(self.cfg.check_interval_min, self.cfg.check_interval_max))
            for channel in list(self.contexts):
                try:
                    await self.tick(channel)
                except Exception:  # один сбой не должен останавливать бота
                    log.exception("Ошибка в цикле решений (канал %s)", channel)

    async def stats_loop(self) -> None:
        while True:
            await self._sleep(300)
            req, p_tok, o_tok = self.quota.today()
            log.info("СТАТИСТИКА: получено=%d принято=%d вызовов Gemini=%d (сегодня всего запросов=%d, токенов≈%d) "
                     "отправлено=%d dry_run=%d %s",
                     self.stats["received"], self.stats["accepted"], self.stats["gemini_calls"], req,
                     p_tok + o_tok, self.stats["sent"], self.stats["dry_run_messages"],
                     "[ПАУЗА]" if self._is_paused() else "")


# ======================= запуск =======================
async def build_and_run(cfg: Config, args: argparse.Namespace) -> int:
    import aiohttp
    from twitch_auth import AuthError, TokenStore, TwitchAuth
    from twitch_client import TwitchChatClient

    storage = Storage(cfg.db_file)
    quota = QuotaTracker(cfg.gemini_max_rpm, cfg.gemini_max_rpd, cfg.gemini_daily_token_limit, storage)
    gemini = GeminiClient(cfg.gemini_api_key, cfg.gemini_model, cfg.gemini_timeout_s, cfg.gemini_max_retries,
                          cfg.gemini_max_output_tokens, cfg.gemini_temperature, quota)
    if not cfg.system_prompt_file.exists():
        log.error("Не найден файл системного промпта: %s", cfg.system_prompt_file)
        return 1
    engine = DecisionEngine(cfg, gemini, quota, cfg.system_prompt_file.read_text(encoding="utf-8"))
    limiter = SendLimiter(cfg.min_seconds_between_messages, cfg.send_jitter_seconds, cfg.max_messages_per_minute,
                          cfg.max_messages_per_hour, cfg.max_consecutive_bot_messages,
                          cfg.long_pause_after_messages, cfg.long_pause_seconds)

    ok, info = await gemini.check_model()
    (log.info if ok else log.error)("Gemini: %s", info)
    if not ok:
        return 1

    async with aiohttp.ClientSession() as session:
        auth = TwitchAuth(cfg.twitch_client_id, cfg.twitch_client_secret, TokenStore(cfg.token_file), session)
        try:
            tokens = await auth.ensure_valid()
        except AuthError as exc:
            log.error("%s", exc)
            return 1
        log.info("Twitch: вход выполнен как %s", tokens.login)
        if cfg.use_own_account:
            log.warning("Режим USE_OWN_ACCOUNT: сообщения бота будут публиковаться от имени %s и выглядеть "
                        "как твои собственные.", tokens.login)
        if tokens.login != cfg.twitch_bot_username:
            log.warning("TWITCH_BOT_USERNAME (%s) не совпадает с авторизованным аккаунтом (%s)",
                        cfg.twitch_bot_username, tokens.login)

        bot_holder: dict[str, Bot] = {}

        async def on_message(msg: ChatMessage) -> None:
            await bot_holder["bot"].on_message(msg)

        client = TwitchChatClient(session, auth, cfg.twitch_channels, on_message)
        try:
            await client.resolve_channels()
        except AuthError as exc:
            log.error("%s", exc)
            return 1
        log.info("Канал(ы): %s", ", ".join(cfg.twitch_channels))

        if args.check:
            log.info("Проверка пройдена: токен, канал и модель в порядке.")
            return 0

        bot = Bot(cfg, storage, engine, limiter, quota, client, load_blocklist(cfg.blocklist_file))
        bot_holder["bot"] = bot
        bot.restore_state()
        log.info("Режим: %s", "DRY_RUN (ничего не отправляю)" if cfg.dry_run else "БОЕВОЙ (пишу в чат)")

        tasks = [asyncio.create_task(client.run_forever(), name="twitch"),
                 asyncio.create_task(bot.decision_loop(), name="decisions"),
                 asyncio.create_task(bot.stats_loop(), name="stats"),
                 asyncio.create_task(_validate_loop(auth), name="validate")]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for t in done:
                if t.exception():
                    raise t.exception()  # type: ignore[misc]
        except AuthError as exc:
            log.error("Остановка из-за проблемы авторизации: %s", exc)
            return 1
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    return 0


async def _validate_loop(auth) -> None:
    """Twitch требует периодически проверять токен долгоживущих подключений (раз в час)."""
    import aiohttp
    while True:
        await asyncio.sleep(3600)
        try:
            await auth.ensure_valid()
        except aiohttp.ClientError as exc:
            log.warning("Не удалось проверить токен (%s) — попробую в следующий раз", exc)


async def run_demo(cfg: Config) -> int:
    """Проверка генерации: один запрос к Gemini на выдуманном чате."""
    storage = Storage(cfg.db_file)
    quota = QuotaTracker(cfg.gemini_max_rpm, cfg.gemini_max_rpd, cfg.gemini_daily_token_limit, storage)
    gemini = GeminiClient(cfg.gemini_api_key, cfg.gemini_model, cfg.gemini_timeout_s, cfg.gemini_max_retries,
                          cfg.gemini_max_output_tokens, cfg.gemini_temperature, quota)
    engine = DecisionEngine(cfg, gemini, quota, cfg.system_prompt_file.read_text(encoding="utf-8"))
    ctx = ChatContext("demo", cfg.twitch_bot_username or "viewerbot", 40, 25, cfg.context_max_chars)
    now = time.time()
    fake = [("streamer", "Да как я опять умер?!", True), ("viewer1", "АХАХАХАХ", False),
            ("viewer2", "это уже пятый раз за сегодня", False), ("viewer3", "F", False)]
    for i, (user, text, is_streamer) in enumerate(fake):
        ctx.add(ChatMessage(str(i), "demo", "1", str(i), user, user, text, now - 10 + i, is_broadcaster=is_streamer))
    sit = ctx.situation(now)
    try:
        decision, p, o = await engine.decide(ctx, sit, "demo")
    except GeminiError as exc:
        log.error("Gemini не ответил (%s): %s", exc.kind, exc)
        return 1
    log.info("Ответ Gemini: should_reply=%s message=%r reason=%r (токены %d+%d)",
             decision.should_reply, decision.message, decision.reason, p, o)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Автономный ИИ-зритель Twitch (Gemini)")
    parser.add_argument("--check", action="store_true", help="проверить токен, канал и модель и выйти")
    parser.add_argument("--demo", action="store_true", help="один тестовый запрос к Gemini на выдуманном чате")
    parser.add_argument("--clear-data", action="store_true", help="удалить сохранённую историю чата и сообщения бота")
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"Ошибка настроек .env: {exc}")
        return 1
    setup_logging(cfg.log_level, cfg.log_file)
    for secret in (cfg.gemini_api_key, cfg.twitch_client_secret):
        register_secret(secret)

    if args.clear_data:
        storage = Storage(cfg.db_file)
        storage.clear_all()
        storage.close()
        log.info("История чата и список отправленных сообщений удалены.")
        return 0

    problems = cfg.problems(need_gemini=True, need_twitch=not args.demo)
    if problems:
        for p in problems:
            log.error("Настройки: %s", p)
        log.error("Заполни .env (образец — .env.example) и запусти снова.")
        return 1

    lock = SingleInstanceLock(cfg.data_dir / f"{cfg.token_file.stem}.lock")
    if not lock.acquire():
        log.error("Бот уже запущен в другом окне. Закрой его или дождись остановки.")
        return 1
    try:
        if args.demo:
            return asyncio.run(run_demo(cfg))
        return asyncio.run(build_and_run(cfg, args))
    except KeyboardInterrupt:
        log.info("Остановлено пользователем (Ctrl+C).")
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())

