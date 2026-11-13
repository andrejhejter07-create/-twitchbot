"""Логирование с автоматическим вырезанием секретов."""
from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SECRETS: set[str] = set()
_PATTERNS = [
    re.compile(r"(?i)\b(oauth:?\s*|bearer\s+)[a-z0-9_\-]{10,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"(?i)(access_token|refresh_token|client_secret|api[_-]?key|device_code)(['\"]?\s*[:=]\s*['\"]?)[^\s'\",}&]+"),
]


def register_secret(value: str | None) -> None:
    """Запомнить строку, которую нельзя выводить в логи."""
    if value and len(value) >= 6:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for secret in _SECRETS:
        text = text.replace(secret, "***")
    text = _PATTERNS[0].sub(lambda m: m.group(1) + "***", text)
    text = _PATTERNS[1].sub("***", text)
    text = _PATTERNS[2].sub(lambda m: m.group(1) + m.group(2) + "***", text)
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(level: str = "INFO", log_file: Path | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # русские буквы в PowerShell
        except Exception:
            pass
    root = logging.getLogger("bot")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.handlers.clear()
    root.propagate = False
    fmt = RedactingFormatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(RedactingFormatter("%(asctime)s %(levelname)-7s %(name)s %(message)s"))
        root.addHandler(fh)
    # сторонние библиотеки не должны печатать URL с токенами
    for noisy in ("aiohttp", "google_genai", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

