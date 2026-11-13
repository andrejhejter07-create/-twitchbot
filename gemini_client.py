"""Обёртка над Google Gemini API (официальный SDK google-genai): квота, повторы, классификация ошибок."""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from storage import Storage

log = logging.getLogger("bot.gemini")

FOREVER = 365 * 24 * 3600


def _pacific_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Los_Angeles")
    except Exception:  # нет tzdata — приблизительно UTC-8
        return timezone(timedelta(hours=-8))


def pacific_day(now: float | None = None) -> str:
    """Суточные лимиты (RPD) Gemini сбрасываются в полночь по тихоокеанскому времени."""
    dt = datetime.fromtimestamp(now if now is not None else time.time(), _pacific_tz())
    return dt.strftime("%Y-%m-%d")


def seconds_until_pacific_midnight(now: float | None = None) -> float:
    tz = _pacific_tz()
    dt = datetime.fromtimestamp(now if now is not None else time.time(), tz)
    nxt = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60.0, (nxt - dt).total_seconds())


class GeminiError(Exception):
    """kind: self_limit | quota_daily | rate_limited | unavailable | fatal | empty"""

    def __init__(self, kind: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


@dataclass(frozen=True)
class GeminiReply:
    text: str
    prompt_tokens: int
    output_tokens: int


_RETRY_RE = re.compile(r"(?:retrydelay['\"]?\s*[:=]\s*['\"]?|retry in |retry after )(\d+(?:\.\d+)?)s", re.I)


def parse_retry_delay(message: str) -> float | None:
    m = _RETRY_RE.search(message)
    return float(m.group(1)) if m else None


def classify_error(exc: BaseException) -> tuple[str, float | None]:
    """Возвращает (kind, retry_after). kind: transient | rate_limited | quota_daily | fatal."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return "transient", None
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    msg = str(exc)
    low = msg.lower()
    if code == 429 or "resource_exhausted" in low:
        if any(k in low for k in ("perday", "per day", "per_day", "daily")):
            return "quota_daily", seconds_until_pacific_midnight()
        return "rate_limited", parse_retry_delay(msg) or 60.0
    if code in (500, 502, 503, 504) or "unavailable" in low or "deadline" in low:
        return "transient", None
    if code in (400, 401, 403, 404):
        return "fatal", None
    return "transient", None  # неизвестное — считаем временным, но число повторов ограничено


class QuotaTracker:
    """Собственные предохранители бота + блокировки после ответов 429/5xx."""

    def __init__(self, max_rpm: int, max_rpd: int, daily_token_limit: int, storage: Storage,
                 clock: Callable[[], float] = time.time):
        self.max_rpm, self.max_rpd, self.daily_token_limit = max_rpm, max_rpd, daily_token_limit
        self.storage = storage
        self._clock = clock
        self._recent: deque[float] = deque()
        self.blocked_until = 0.0
        self.blocked_reason = ""

    def check(self) -> str | None:
        """None — можно делать запрос; иначе строка с причиной отказа."""
        now = self._clock()
        if now < self.blocked_until:
            left = self.blocked_until - now
            shown = "до перезапуска" if left > 30 * 24 * 3600 else f"ещё {int(left)} с"
            return f"Gemini недоступен ({self.blocked_reason}), {shown}"
        while self._recent and now - self._recent[0] > 60:
            self._recent.popleft()
        if len(self._recent) >= self.max_rpm:
            return f"собственный лимит {self.max_rpm} запросов/мин"
        requests, p_tok, o_tok = self.storage.get_usage(pacific_day(now))
        if requests >= self.max_rpd:
            return f"собственный дневной лимит {self.max_rpd} запросов исчерпан"
        if self.daily_token_limit and (p_tok + o_tok) >= self.daily_token_limit:
            return f"дневной лимит токенов {self.daily_token_limit} исчерпан"
        return None

    def record_request(self) -> None:
        now = self._clock()
        self._recent.append(now)
        self.storage.add_usage(pacific_day(now), requests=1)

    def record_tokens(self, prompt_tokens: int, output_tokens: int) -> None:
        self.storage.add_usage(pacific_day(self._clock()), prompt_tokens=prompt_tokens, output_tokens=output_tokens)

    def block(self, seconds: float, reason: str) -> None:
        self.blocked_until = max(self.blocked_until, self._clock() + seconds)
        self.blocked_reason = reason

    def today(self) -> tuple[int, int, int]:
        return self.storage.get_usage(pacific_day(self._clock()))


class GeminiClient:
    def __init__(self, api_key: str, model: str, timeout_s: float, max_retries: int,
                 max_output_tokens: int, temperature: float, quota: QuotaTracker):
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.max_output_tokens = max_output_tokens
        self.temperature = temperature
        self.quota = quota
        self._client: Any = None
        self._types: Any = None

    def _ensure(self) -> None:
        if self._client is None:
            from google import genai
            from google.genai import types
            self._client = genai.Client(api_key=self.api_key)
            self._types = types

    async def check_model(self) -> tuple[bool, str]:
        """Проверка, что модель существует для этого ключа (запрос метаданных, на квоту генерации не влияет)."""
        self._ensure()
        try:
            await asyncio.wait_for(self._client.aio.models.get(model=self.model), timeout=15)
            return True, f"модель {self.model} доступна"
        except Exception as exc:
            kind, _ = classify_error(exc)
            if kind == "fatal":
                return False, f"модель/ключ отклонены Gemini: {exc}"
            return True, f"не удалось проверить модель ({type(exc).__name__}); продолжаю"

    async def _call(self, system_instruction: str, prompt: str) -> Any:
        self._ensure()
        types = self._types
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=self.temperature,
            max_output_tokens=self.max_output_tokens,
            response_mime_type="application/json",
        )
        return await self._client.aio.models.generate_content(
            model=self.model, contents=prompt, config=config)

    async def generate_json(self, system_instruction: str, prompt: str) -> GeminiReply:
        reason = self.quota.check()
        if reason:
            raise GeminiError("self_limit", reason)
        last_exc: BaseException | None = None
        for attempt in range(self.max_retries + 1):
            reason = self.quota.check()  # каждая попытка — это реальный запрос в квоту
            if reason:
                raise GeminiError("self_limit", reason)
            self.quota.record_request()
            try:
                resp = await asyncio.wait_for(self._call(system_instruction, prompt), timeout=self.timeout_s)
            except Exception as exc:
                kind, retry_after = classify_error(exc)
                last_exc = exc
                if kind == "quota_daily":
                    self.quota.block(retry_after or 3600, "бесплатная квота на сутки исчерпана")
                    raise GeminiError("quota_daily", str(exc), retry_after) from exc
                if kind == "rate_limited":  # повторять сразу бессмысленно
                    wait = min(max(retry_after or 60, 15), 900)
                    self.quota.block(wait, "лимит запросов в минуту (429)")
                    raise GeminiError("rate_limited", str(exc), wait) from exc
                if kind == "fatal":
                    self.quota.block(FOREVER, "ошибка настройки ключа/модели")
                    raise GeminiError("fatal", str(exc)) from exc
                if attempt < self.max_retries:
                    delay = min(30.0, 2.0 * (2 ** attempt)) + random.uniform(0, 1)
                    log.warning("Gemini временная ошибка (%s), повтор через %.1f с (%d/%d)",
                                type(exc).__name__, delay, attempt + 1, self.max_retries)
                    await asyncio.sleep(delay)
                    continue
                break
            else:
                text = getattr(resp, "text", None)
                usage = getattr(resp, "usage_metadata", None)
                p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                o_tok = int(getattr(usage, "candidates_token_count", 0) or 0) + \
                    int(getattr(usage, "thoughts_token_count", 0) or 0)
                self.quota.record_tokens(p_tok, o_tok)
                if not text or not text.strip():
                    raise GeminiError("empty", "Gemini вернул пустой ответ (возможно, сработал фильтр безопасности)")
                return GeminiReply(text, p_tok, o_tok)
        cooldown = 120.0
        self.quota.block(cooldown, "временная недоступность API")
        raise GeminiError("unavailable", f"Gemini не отвечает после повторов: {last_exc}", cooldown)

