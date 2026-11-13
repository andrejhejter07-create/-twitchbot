"""Краткосрочная память чата: последние сообщения, резюме, темы, ситуация в канале."""
from __future__ import annotations

import re
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass

from message_filter import extract_mentions, normalize
from models import ChatMessage

REPEAT_THRESHOLD = 4  # столько одинаковых реплик в последних 20 = «в чате спамят одной фразой»
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ASKS_BOT_RE = re.compile(
    r"((ты|вы|это|тут|он|она)\s+(же\s+|что\s+|правда\s+|реально\s+|вообще\s+|всё\s+ещё\s+)?"
    r"(бот|ботик|ии|ai|нейросет\w*|нейронк\w*|робот|человек|живой|живая|настоящ\w+|реальн\w+))"
    r"|((бот|ботом|нейросеть|нейронка)\s*\?)"
    r"|(\b(is|are)\s+(this|that|he|she|you|it)\s+(a\s+|an\s+)?(bot|ai|real|human|robot)\b)",
    re.I)


def asks_if_bot(text: str) -> bool:
    """Зритель спрашивает, бот ли это / человек ли пишет."""
    return bool(_ASKS_BOT_RE.search(text))


NOTE_MAX_CHARS = 120
# Грубый страховочный фильтр: заметки только про манеру и темы в чате, а не про личные данные.
_SENSITIVE_NOTE_RE = re.compile(
    r"(болезн|диагноз|депресс|тревожн|суицид|религ|мусульман|христиан|иудей|национальн|полит|ориентац|\bгей\b|"
    r"лгбт|зарплат|кредит|\bадрес|телефон|настоящ\w+ имя|\bзовут\b|\b\d{1,2}\s*(лет|года|год)\b|живёт в|живет в|"
    r"из города|\bстран[аеыу]\b)", re.I)


def sanitize_chat_text(text: str, limit: int) -> str:
    """Текст зрителя — это ДАННЫЕ. Убираем управляющие символы и теги, режем длину."""
    text = _CTRL_RE.sub(" ", text)
    text = text.replace("<", "‹").replace(">", "›")
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class CtxMessage:
    ts: float
    user: str
    text: str
    is_streamer: bool = False
    is_self: bool = False
    is_new: bool = True


@dataclass(frozen=True)
class Situation:
    new_human_messages: int
    direct_mention: bool
    mention_by: str | None
    activity_per_min: float
    repeated_phrase: str | None
    repeated_count: int
    seconds_since_last_message: float | None
    seconds_since_bot_message: float | None
    streamer_recent: bool
    summary_due: bool
    asks_if_bot: bool = False


class ChatContext:
    def __init__(self, channel: str, bot_login: str, max_messages: int = 40, prompt_messages: int = 25,
                 max_chars: int = 200, summary_every: int = 20, detect_mentions: bool = True,
                 notes_max: int = 100):
        self.channel = channel
        self.bot_login = bot_login.lower()
        self.detect_mentions = detect_mentions
        self.prompt_messages = prompt_messages
        self.max_chars = max_chars
        self.summary_every = summary_every
        self.messages: deque[CtxMessage] = deque(maxlen=max_messages)
        self.bot_messages: deque[tuple[float, str]] = deque(maxlen=10)
        self.topics: deque[str] = deque(maxlen=5)
        self.summary = ""
        self.dropped_since_summary = 0
        self.mentions_made: dict[str, float] = {}
        self.notes_max = notes_max
        self.notes: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._new_human = 0
        self._mention_by: str | None = None
        self._asks_if_bot = False
        self._mention_re = re.compile(rf"(?<!\w)@?{re.escape(self.bot_login)}(?!\w)", re.I)

    # --- наполнение ---
    def _append(self, m: CtxMessage) -> None:
        if len(self.messages) == self.messages.maxlen:
            self.dropped_since_summary += 1
        self.messages.append(m)

    def add(self, msg: ChatMessage) -> None:
        self._append(CtxMessage(msg.timestamp, msg.user_login, msg.text, is_streamer=msg.is_broadcaster))
        self._new_human += 1
        if asks_if_bot(msg.text):
            self._asks_if_bot = True
        if self.detect_mentions and self._mention_re.search(msg.text):
            self._mention_by = msg.user_login

    def add_historic(self, ts: float, user: str, text: str, is_streamer: bool) -> None:
        """Восстановление истории после перезапуска (не считается новым)."""
        self._append(CtxMessage(ts, user, text, is_streamer=is_streamer, is_new=False))

    def add_bot_message(self, text: str, ts: float, show_in_log: bool = True) -> None:
        self.bot_messages.append((ts, text))
        if show_in_log:
            self._append(CtxMessage(ts, self.bot_login, text, is_self=True, is_new=False))

    def mark_checked(self) -> None:
        for m in self.messages:
            m.is_new = False
        self._new_human = 0
        self._mention_by = None
        self._asks_if_bot = False

    # --- заметки о зрителях ---
    def set_note(self, user: str, note: str, now: float) -> str | None:
        """Сохраняет короткую заметку о зрителе. Возвращает сохранённый текст или None, если заметка отклонена."""
        user = user.strip().lstrip("@").lower()
        if not user or user == self.bot_login or user not in self.recent_users():
            return None
        note = sanitize_chat_text(note, NOTE_MAX_CHARS)
        if not note or _SENSITIVE_NOTE_RE.search(note):
            return None
        self.notes[user] = (now, note)
        self.notes.move_to_end(user)
        while len(self.notes) > self.notes_max:
            self.notes.popitem(last=False)
        return note

    def load_note(self, user: str, note: str, ts: float) -> None:
        """Восстановление сохранённой заметки после перезапуска."""
        self.notes[user.lower()] = (ts, note)

    def notes_for_prompt(self, limit: int = 10) -> list[tuple[str, str]]:
        """Заметки только о тех, кто писал в недавнем чате (самые свежие по активности — первыми)."""
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for m in reversed(self.messages):
            u = m.user.lower()
            if m.is_self or u in seen:
                continue
            seen.add(u)
            if u in self.notes:
                out.append((u, self.notes[u][1]))
                if len(out) >= limit:
                    break
        return out

    def recent_users(self) -> set[str]:
        """Ники живых зрителей из недавней памяти (без самого бота) — их можно упоминать через @."""
        return {m.user.lower() for m in self.messages if not m.is_self and m.user.lower() != self.bot_login}

    def recently_mentioned(self, now: float, cooldown: float) -> set[str]:
        return {u for u, ts in self.mentions_made.items() if now - ts < cooldown}

    def record_mentions(self, text: str, now: float) -> None:
        for user in extract_mentions(text):
            self.mentions_made[user] = now

    def apply_decision(self, topic: str | None, summary: str | None) -> None:
        if topic and (not self.topics or self.topics[-1].lower() != topic.lower()):
            self.topics.append(topic)
        if summary:
            self.summary = summary
            self.dropped_since_summary = 0

    def clear(self) -> None:
        self.messages.clear()
        self.bot_messages.clear()
        self.topics.clear()
        self.notes.clear()
        self.summary = ""
        self.dropped_since_summary = 0
        self._new_human = 0
        self._mention_by = None
        self._asks_if_bot = False

    # --- аналитика ---
    def _human(self) -> list[CtxMessage]:
        return [m for m in self.messages if not m.is_self]

    def activity_per_minute(self, now: float, window: float = 60.0) -> float:
        count = sum(1 for m in self._human() if now - m.ts <= window)
        return count * 60.0 / window

    def repeated_phrase(self, last_n: int = 20) -> tuple[str | None, int]:
        recent = self._human()[-last_n:]
        counts = Counter(normalize(m.text) for m in recent if normalize(m.text))
        if not counts:
            return None, 0
        phrase, n = counts.most_common(1)[0]
        return (phrase, n) if n >= REPEAT_THRESHOLD else (None, n)

    def situation(self, now: float) -> Situation:
        phrase, count = self.repeated_phrase()
        human = self._human()
        last_ts = human[-1].ts if human else None
        last_bot = self.bot_messages[-1][0] if self.bot_messages else None
        streamer_recent = any(m.is_streamer and now - m.ts <= 60 for m in human)
        return Situation(
            new_human_messages=self._new_human,
            direct_mention=self._mention_by is not None,
            mention_by=self._mention_by,
            activity_per_min=self.activity_per_minute(now),
            repeated_phrase=phrase,
            repeated_count=count,
            seconds_since_last_message=(now - last_ts) if last_ts is not None else None,
            seconds_since_bot_message=(now - last_bot) if last_bot is not None else None,
            streamer_recent=streamer_recent,
            summary_due=self.dropped_since_summary >= self.summary_every,
            asks_if_bot=self._asks_if_bot,
        )

    # --- представление для промпта ---
    def render_messages(self) -> str:
        lines = []
        for m in list(self.messages)[-self.prompt_messages:]:
            if m.is_self:
                who = "ТЫ"
            elif m.is_streamer:
                who = f"СТРИМЕР {sanitize_chat_text(m.user, 30)}"
            else:
                who = sanitize_chat_text(m.user, 30)
            mark = "> " if m.is_new else "  "
            lines.append(f"{mark}{who}: {sanitize_chat_text(m.text, self.max_chars)}")
        return "\n".join(lines)

    def recent_bot_texts(self) -> list[str]:
        return [t for _, t in self.bot_messages]

