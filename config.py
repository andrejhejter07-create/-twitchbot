"""Загрузка настроек из .env. У всех параметров консервативные значения по умолчанию."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


class ConfigError(Exception):
    """Ошибка в настройках (.env)."""


def _str(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return default if value is None or not value.strip() else value.strip()


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on", "да")


def _int(name: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
    raw = _str(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}: ожидалось целое число, получено {raw!r}") from None
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ConfigError(f"{name}: значение {value} вне диапазона [{lo}, {hi}]")
    return value


def _float(name: str, default: float, lo: float | None = None, hi: float | None = None) -> float:
    raw = _str(name, str(default))
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        raise ConfigError(f"{name}: ожидалось число, получено {raw!r}") from None
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ConfigError(f"{name}: значение {value} вне диапазона [{lo}, {hi}]")
    return value


def _list(name: str, default: str = "") -> tuple[str, ...]:
    raw = _str(name, default)
    return tuple(x.strip().lstrip("#").lower() for x in raw.split(",") if x.strip())


def _path(name: str, default: Path) -> Path:
    raw = _str(name, "")
    if not raw:
        return default
    p = Path(raw)
    return p if p.is_absolute() else BASE_DIR / p


@dataclass(frozen=True)
class Config:
    # секреты
    gemini_api_key: str
    twitch_client_id: str
    twitch_client_secret: str
    twitch_bot_username: str
    twitch_channels: tuple[str, ...]
    # режим
    dry_run: bool
    use_own_account: bool
    # Gemini
    gemini_model: str
    gemini_timeout_s: float
    gemini_max_retries: int
    gemini_max_output_tokens: int
    gemini_temperature: float
    gemini_max_rpm: int
    gemini_max_rpd: int
    gemini_daily_token_limit: int
    # частота
    check_interval_min: float
    check_interval_max: float
    min_new_messages: int
    min_seconds_between_messages: float
    send_jitter_seconds: float
    max_messages_per_minute: int
    max_messages_per_hour: int
    max_consecutive_bot_messages: int
    long_pause_after_messages: int
    long_pause_seconds: float
    high_activity_per_minute: int
    # характер
    chattiness: float
    allow_topic_start: bool
    address_users: bool
    mention_cooldown_seconds: float
    idle_topic_after_seconds: float
    bot_language: str
    bot_personality: str
    humor_style: str
    sarcasm_level: int
    max_message_length: int
    # память
    context_memory_messages: int
    context_prompt_messages: int
    context_max_chars: int
    summary_every_dropped: int
    persist_chat_history: bool
    viewer_notes: bool
    viewer_notes_max_users: int
    persist_viewer_notes: bool
    viewer_notes_retention_days: float
    history_retention_hours: float
    # управление
    control_prefix: str
    ignored_users: tuple[str, ...]
    # пути и логи
    data_dir: Path
    token_file: Path
    db_file: Path
    system_prompt_file: Path
    blocklist_file: Path
    log_level: str
    log_file: Path

    def problems(self, need_gemini: bool = True, need_twitch: bool = True) -> list[str]:
        """Список проблем конфигурации (пустой — всё в порядке)."""
        out: list[str] = []
        if need_gemini and not self.gemini_api_key:
            out.append("GEMINI_API_KEY не заполнен")
        if need_twitch:
            if not self.twitch_client_id:
                out.append("TWITCH_CLIENT_ID не заполнен")
            if not self.twitch_bot_username:
                out.append("TWITCH_BOT_USERNAME не заполнен")
            if not self.twitch_channels:
                out.append("TWITCH_CHANNEL не заполнен")
        if self.check_interval_min > self.check_interval_max:
            out.append("CHECK_INTERVAL_MIN_SECONDS больше CHECK_INTERVAL_MAX_SECONDS")
        if self.context_prompt_messages > self.context_memory_messages:
            out.append("CONTEXT_PROMPT_MESSAGES больше CONTEXT_MEMORY_MESSAGES")
        return out


def load_config(env_file: Path | None = None) -> Config:
    load_dotenv(env_file or BASE_DIR / ".env", override=False)
    data_dir = _path("DATA_DIR", BASE_DIR / "data")
    return Config(
        gemini_api_key=_str("GEMINI_API_KEY"),
        twitch_client_id=_str("TWITCH_CLIENT_ID"),
        twitch_client_secret=_str("TWITCH_CLIENT_SECRET"),
        twitch_bot_username=_str("TWITCH_BOT_USERNAME").lstrip("@").lower(),
        twitch_channels=_list("TWITCH_CHANNEL"),
        dry_run=_bool("DRY_RUN", True),
        use_own_account=_bool("USE_OWN_ACCOUNT", False),
        gemini_model=_str("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        gemini_timeout_s=_float("GEMINI_TIMEOUT_SECONDS", 30, 5, 300),
        gemini_max_retries=_int("GEMINI_MAX_RETRIES", 3, 0, 6),
        gemini_max_output_tokens=_int("GEMINI_MAX_OUTPUT_TOKENS", 1024, 128, 8192),
        gemini_temperature=_float("GEMINI_TEMPERATURE", 1.0, 0, 2),
        gemini_max_rpm=_int("GEMINI_MAX_REQUESTS_PER_MINUTE", 4, 1, 1000),
        gemini_max_rpd=_int("GEMINI_MAX_REQUESTS_PER_DAY", 150, 1, 100000),
        gemini_daily_token_limit=_int("GEMINI_DAILY_TOKEN_LIMIT", 0, 0),
        check_interval_min=_float("CHECK_INTERVAL_MIN_SECONDS", 15, 1),
        check_interval_max=_float("CHECK_INTERVAL_MAX_SECONDS", 30, 1),
        min_new_messages=_int("MIN_NEW_MESSAGES", 3, 1, 100),
        min_seconds_between_messages=_float("MIN_SECONDS_BETWEEN_MESSAGES", 90, 5),
        send_jitter_seconds=_float("SEND_JITTER_SECONDS", 30, 0),
        max_messages_per_minute=_int("MAX_MESSAGES_PER_MINUTE", 1, 1, 20),
        max_messages_per_hour=_int("MAX_MESSAGES_PER_HOUR", 12, 1, 500),
        max_consecutive_bot_messages=_int("MAX_CONSECUTIVE_BOT_MESSAGES", 2, 1, 20),
        long_pause_after_messages=_int("LONG_PAUSE_AFTER_MESSAGES", 4, 1, 100),
        long_pause_seconds=_float("LONG_PAUSE_SECONDS", 600, 0),
        high_activity_per_minute=_int("HIGH_ACTIVITY_MESSAGES_PER_MINUTE", 40, 5, 10000),
        chattiness=_float("CHATTINESS", 0.6, 0.0, 1.0),
        allow_topic_start=_bool("ALLOW_TOPIC_START", True),
        address_users=_bool("ADDRESS_USERS", True),
        mention_cooldown_seconds=_float("MENTION_COOLDOWN_SECONDS", 300, 0),
        idle_topic_after_seconds=_float("IDLE_TOPIC_AFTER_SECONDS", 180, 10),
        bot_language=_str("BOT_LANGUAGE", "русский"),
        bot_personality=_str("BOT_PERSONALITY", "дружелюбный наблюдательный зритель с лёгкой иронией"),
        humor_style=_str("HUMOR_STYLE", "сухая ирония и короткие подколки без перехода на личности"),
        sarcasm_level=_int("SARCASM_LEVEL", 1, 0, 3),
        max_message_length=_int("MAX_MESSAGE_LENGTH", 120, 20, 450),
        context_memory_messages=_int("CONTEXT_MEMORY_MESSAGES", 40, 10, 200),
        context_prompt_messages=_int("CONTEXT_PROMPT_MESSAGES", 25, 5, 200),
        context_max_chars=_int("CONTEXT_MAX_CHARS_PER_MESSAGE", 200, 40, 500),
        summary_every_dropped=_int("SUMMARY_EVERY_DROPPED", 20, 5, 1000),
        persist_chat_history=_bool("PERSIST_CHAT_HISTORY", False),
        viewer_notes=_bool("VIEWER_NOTES", True),
        viewer_notes_max_users=_int("VIEWER_NOTES_MAX_USERS", 100, 10, 2000),
        persist_viewer_notes=_bool("PERSIST_VIEWER_NOTES", False),
        viewer_notes_retention_days=_float("VIEWER_NOTES_RETENTION_DAYS", 7, 0.1),
        history_retention_hours=_float("HISTORY_RETENTION_HOURS", 12, 0.1),
        control_prefix=_str("CONTROL_PREFIX", "!viewerbot").lower(),
        ignored_users=_list("IGNORED_USERS", "nightbot,streamelements,moobot,fossabot,streamlabs,wizebot"),
        data_dir=data_dir,
        token_file=_path("TWITCH_TOKEN_FILE", data_dir / "tokens.json"),
        db_file=_path("DB_FILE", data_dir / "bot.db"),
        system_prompt_file=_path("SYSTEM_PROMPT_FILE", BASE_DIR / "prompts" / "system_prompt.txt"),
        blocklist_file=_path("BLOCKLIST_FILE", BASE_DIR / "prompts" / "blocklist.txt"),
        log_level=_str("LOG_LEVEL", "INFO").upper(),
        log_file=_path("LOG_FILE", data_dir / "bot.log"),
    )

