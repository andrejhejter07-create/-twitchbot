"""Фильтрация входящих сообщений и проверка исходящих."""
from __future__ import annotations

import re
import unicodedata
from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from models import ChatMessage

_URL_RE = re.compile(r"(https?://|www\.|\b[a-z0-9\-]+\.(com|ru|tv|net|org|gg|io|ly|me)\b)", re.I)
_SECRET_RE = re.compile(r"(oauth:[a-z0-9]{10,}|AIza[0-9A-Za-z_\-]{20,}|bearer\s+[a-z0-9_\-]{15,})", re.I)
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\U000e0000"), None)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MENTION_RE = re.compile(r"@([A-Za-z0-9_]{2,25})")


def extract_mentions(text: str) -> list[str]:
    """Логины, упомянутые через @ (в нижнем регистре)."""
    return [m.lower() for m in _MENTION_RE.findall(text)]


def normalize(text: str) -> str:
    """Для сравнения: нижний регистр, без пунктуации, схлопнутые повторы букв («ахахахах» ~ «ахах»)."""
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).lower()
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"(.)\1{2,}", r"\1\1", text)
    return re.sub(r"\s+", " ", text).strip()


def similarity(a: str, b: str) -> float:
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ratio = SequenceMatcher(None, na, nb).ratio()
    ta, tb = set(na.split()), set(nb.split())
    jaccard = len(ta & tb) / len(ta | tb) if ta | tb else 0.0
    return max(ratio, jaccard)


@dataclass(frozen=True)
class FilterResult:
    accepted: bool
    reason: str = ""


class IncomingFilter:
    """Отсеивает технический шум: свои сообщения, чужих ботов, команды, спам-дубли."""

    def __init__(self, own_login: str, ignored_users: tuple[str, ...] = (), max_len: int = 400,
                 dup_window_s: float = 20.0, shared_account: bool = False):
        self.own_login = own_login.lower()
        # shared_account: бот пишет с личного аккаунта владельца. Тогда по логину «своё» от «человеческого» не
        # отличить, и эхо сообщений бота опознаётся по id отправленного сообщения или по тексту.
        self.shared_account = shared_account
        self._sent_ids: deque[str] = deque(maxlen=50)
        self._sent_texts: deque[tuple[float, str]] = deque(maxlen=20)
        self.ignored = {u.lower() for u in ignored_users}
        self.max_len = max_len
        self.dup_window_s = dup_window_s
        self._recent: dict[str, deque[tuple[float, str]]] = {}

    def register_sent(self, text: str, ts: float) -> None:
        """Вызывается ДО отправки: эхо может прийти раньше, чем вернётся ответ Helix."""
        self._sent_texts.append((ts, normalize(text)))

    def register_sent_id(self, message_id: str) -> None:
        if message_id:
            self._sent_ids.append(message_id)

    def _is_own_echo(self, msg: ChatMessage) -> bool:
        if msg.message_id in self._sent_ids:
            return True
        norm = normalize(msg.text)
        return any(abs(msg.timestamp - ts) <= 30 and norm == t for ts, t in self._sent_texts)

    def check(self, msg: ChatMessage) -> FilterResult:
        login = msg.user_login.lower()
        if login == self.own_login:
            if not self.shared_account or self._is_own_echo(msg):
                return FilterResult(False, "own")
        if login in self.ignored:
            return FilterResult(False, "ignored_bot")
        text = msg.text.strip()
        if not text:
            return FilterResult(False, "empty")
        if text.startswith("!") or text.startswith("/"):
            return FilterResult(False, "command")
        if len(text) > self.max_len:
            return FilterResult(False, "too_long")
        norm = normalize(text)
        if not norm:  # одни знаки препинания
            return FilterResult(False, "no_text")
        history = self._recent.setdefault(login, deque(maxlen=5))
        for ts, prev in history:
            if msg.timestamp - ts <= self.dup_window_s and prev == norm:
                return FilterResult(False, "dup_same_user")
        history.append((msg.timestamp, norm))
        return FilterResult(True)


def load_blocklist(path: Path) -> list[str]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip().lower()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def validate_outgoing(text: str, max_len: int, recent_bot_messages: list[str],
                      blocklist: list[str] | None = None, similarity_threshold: float = 0.8,
                      allow_mentions: bool = True, known_users: set[str] | None = None,
                      blocked_mentions: set[str] | None = None, own_login: str = ""
                      ) -> tuple[bool, str, str]:
    """Проверка исходящего сообщения. Возвращает (ok, очищенный_текст, причина_отказа)."""
    cleaned = _CTRL_RE.sub(" ", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip('"«»“”').strip()
    if not cleaned:
        return False, "", "пустое сообщение"
    if cleaned[0] in "/.!\\":  # команды Twitch / других ботов
        return False, cleaned, "сообщение похоже на команду"
    if len(cleaned) > max_len:
        return False, cleaned, f"слишком длинное ({len(cleaned)} > {max_len})"
    if _URL_RE.search(cleaned):
        return False, cleaned, "содержит ссылку"
    if _SECRET_RE.search(cleaned):
        return False, cleaned, "похоже на секрет/токен"
    if cleaned.count("@") > 1:
        return False, cleaned, "слишком много упоминаний"
    mentions = extract_mentions(cleaned)
    if cleaned.count("@") and not mentions:
        return False, cleaned, "некорректное упоминание"
    if mentions:
        if not allow_mentions:
            return False, cleaned, "упоминания (@) отключены настройкой ADDRESS_USERS"
        who = mentions[0]
        if own_login and who == own_login.lower():
            return False, cleaned, "бот пытается обратиться к самому себе"
        if known_users is not None and who not in known_users:
            return False, cleaned, f"@{who} не писал(а) в недавнем чате"
        if blocked_mentions and who in blocked_mentions:
            return False, cleaned, f"@{who} уже получал(а) обращение совсем недавно"
    low = cleaned.lower()
    for bad in blocklist or []:
        if bad in low:
            return False, cleaned, f"запрещённая фраза из blocklist: {bad!r}"
    for prev in recent_bot_messages:
        if similarity(cleaned, prev) >= similarity_threshold:
            return False, cleaned, "повтор недавнего сообщения"
    return True, cleaned, ""

