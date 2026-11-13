"""Ограничения частоты отправки и автоотключение при ошибках."""
from __future__ import annotations

import random
import time
from collections import defaultdict, deque
from typing import Callable


class SendLimiter:
    """Решает, можно ли боту писать в канал прямо сейчас. Время и random подставляются в тестах."""

    def __init__(self, min_gap: float, jitter: float, per_minute: int, per_hour: int,
                 max_consecutive: int, long_pause_after: int, long_pause_seconds: float,
                 clock: Callable[[], float] = time.time, rng: random.Random | None = None):
        self.min_gap, self.jitter = min_gap, jitter
        self.per_minute, self.per_hour = per_minute, per_hour
        self.max_consecutive = max_consecutive
        self.long_pause_after, self.long_pause_seconds = long_pause_after, long_pause_seconds
        self._clock = clock
        self._rng = rng or random.Random()
        self._sent: dict[str, deque[float]] = defaultdict(deque)
        self._next_allowed: dict[str, float] = defaultdict(float)
        self._consecutive: dict[str, int] = defaultdict(int)
        self._fail_streak = 0
        self._disabled_until = 0.0
        self.hard_disabled_reason: str | None = None

    # --- восстановление после перезапуска ---
    def restore(self, channel: str, timestamps: list[float]) -> None:
        now = self._clock()
        for ts in sorted(timestamps):
            if now - ts <= 3600:
                self._sent[channel].append(ts)
        if self._sent[channel]:
            self._next_allowed[channel] = max(self._next_allowed[channel],
                                              self._sent[channel][-1] + self.min_gap)

    def _prune(self, channel: str, now: float) -> None:
        q = self._sent[channel]
        while q and now - q[0] > 3600:
            q.popleft()

    def can_send(self, channel: str) -> tuple[bool, str]:
        now = self._clock()
        if self.hard_disabled_reason:
            return False, f"отправка отключена: {self.hard_disabled_reason}"
        if now < self._disabled_until:
            return False, f"автоотключение после ошибок ещё {int(self._disabled_until - now)} с"
        self._prune(channel, now)
        q = self._sent[channel]
        if now < self._next_allowed[channel]:
            return False, f"пауза между сообщениями ещё {int(self._next_allowed[channel] - now)} с"
        if sum(1 for t in q if now - t < 60) >= self.per_minute:
            return False, "лимит сообщений в минуту"
        if len(q) >= self.per_hour:
            return False, "лимит сообщений в час"
        if self._consecutive[channel] >= self.max_consecutive:
            return False, "уже писал несколько раз подряд — жду реплик зрителей"
        recent_half_hour = [t for t in q if now - t < 1800]
        if len(recent_half_hour) >= self.long_pause_after and now - q[-1] < self.long_pause_seconds:
            return False, "длинная пауза после серии сообщений"
        return True, ""

    def record_send(self, channel: str) -> None:
        now = self._clock()
        self._sent[channel].append(now)
        self._consecutive[channel] += 1
        self._next_allowed[channel] = now + self.min_gap + self._rng.uniform(0, self.jitter)
        self._fail_streak = 0

    def note_human_message(self, channel: str) -> None:
        self._consecutive[channel] = 0

    # --- ошибки отправки ---
    def record_failure(self, fatal: bool = False, reason: str = "") -> None:
        self._fail_streak += 1
        if fatal:
            self.hard_disabled_reason = reason or "критическая ошибка Twitch"
        elif self._fail_streak >= 3:
            self._disabled_until = self._clock() + 900
            self._fail_streak = 0

    def disable_for(self, seconds: float) -> None:
        self._disabled_until = max(self._disabled_until, self._clock() + seconds)

