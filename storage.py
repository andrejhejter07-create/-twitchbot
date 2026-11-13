"""SQLite: отправленные сообщения бота, счётчики квоты, (опционально) история чата."""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, channel TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_sent_ts ON sent_messages(ts);
CREATE TABLE IF NOT EXISTS usage (
    day TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, channel TEXT NOT NULL,
    login TEXT NOT NULL, text TEXT NOT NULL, is_streamer INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_chat_ts ON chat_history(ts);
CREATE TABLE IF NOT EXISTS viewer_notes (
    channel TEXT NOT NULL, login TEXT NOT NULL, note TEXT NOT NULL, ts REAL NOT NULL,
    PRIMARY KEY (channel, login));
"""


class Storage:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def _exec(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall()
            self._conn.commit()
            return rows

    # --- отправленные сообщения ---
    def record_sent(self, channel: str, text: str, ts: float | None = None) -> None:
        self._exec("INSERT INTO sent_messages(ts, channel, text) VALUES (?,?,?)",
                   (ts if ts is not None else time.time(), channel, text))

    def recent_sent(self, channel: str, limit: int = 10) -> list[tuple[float, str]]:
        rows = self._exec("SELECT ts, text FROM sent_messages WHERE channel=? ORDER BY ts DESC LIMIT ?",
                          (channel, limit))
        return list(reversed(rows))

    def sent_timestamps(self, channel: str, since_ts: float) -> list[float]:
        rows = self._exec("SELECT ts FROM sent_messages WHERE channel=? AND ts>=? ORDER BY ts", (channel, since_ts))
        return [r[0] for r in rows]

    # --- учёт квоты ---
    def add_usage(self, day: str, requests: int = 0, prompt_tokens: int = 0, output_tokens: int = 0) -> None:
        self._exec(
            "INSERT INTO usage(day, requests, prompt_tokens, output_tokens) VALUES (?,?,?,?) "
            "ON CONFLICT(day) DO UPDATE SET requests=requests+excluded.requests, "
            "prompt_tokens=prompt_tokens+excluded.prompt_tokens, output_tokens=output_tokens+excluded.output_tokens",
            (day, requests, prompt_tokens, output_tokens))

    def get_usage(self, day: str) -> tuple[int, int, int]:
        rows = self._exec("SELECT requests, prompt_tokens, output_tokens FROM usage WHERE day=?", (day,))
        return rows[0] if rows else (0, 0, 0)

    # --- история чата (только если PERSIST_CHAT_HISTORY=true) ---
    def save_chat(self, channel: str, ts: float, login: str, text: str, is_streamer: bool) -> None:
        self._exec("INSERT INTO chat_history(ts, channel, login, text, is_streamer) VALUES (?,?,?,?,?)",
                   (ts, channel, login, text, int(is_streamer)))

    def load_chat(self, channel: str, since_ts: float, limit: int) -> list[tuple[float, str, str, bool]]:
        rows = self._exec(
            "SELECT ts, login, text, is_streamer FROM chat_history WHERE channel=? AND ts>=? "
            "ORDER BY ts DESC LIMIT ?", (channel, since_ts, limit))
        return [(r[0], r[1], r[2], bool(r[3])) for r in reversed(rows)]

    # --- заметки о зрителях (только если PERSIST_VIEWER_NOTES=true) ---
    def save_note(self, channel: str, login: str, note: str, ts: float) -> None:
        self._exec(
            "INSERT INTO viewer_notes(channel, login, note, ts) VALUES (?,?,?,?) "
            "ON CONFLICT(channel, login) DO UPDATE SET note=excluded.note, ts=excluded.ts",
            (channel, login, note, ts))

    def load_notes(self, channel: str, since_ts: float) -> list[tuple[str, str, float]]:
        rows = self._exec("SELECT login, note, ts FROM viewer_notes WHERE channel=? AND ts>=? ORDER BY ts",
                          (channel, since_ts))
        return [(r[0], r[1], r[2]) for r in rows]

    def purge_notes(self, older_than_ts: float) -> None:
        self._exec("DELETE FROM viewer_notes WHERE ts<?", (older_than_ts,))

    def purge_chat(self, older_than_ts: float) -> None:
        self._exec("DELETE FROM chat_history WHERE ts<?", (older_than_ts,))

    def clear_chat(self) -> None:
        self._exec("DELETE FROM chat_history")

    def clear_all(self) -> None:
        for table in ("chat_history", "sent_messages", "viewer_notes"):  # счётчики квоты сохраняем
            self._exec(f"DELETE FROM {table}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

