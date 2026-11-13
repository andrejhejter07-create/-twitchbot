"""Общие структуры данных."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChatMessage:
    message_id: str
    channel_login: str
    channel_id: str
    user_id: str
    user_login: str
    user_name: str
    text: str
    timestamp: float
    is_broadcaster: bool = False
    is_moderator: bool = False
    is_vip: bool = False
    is_subscriber: bool = False
    message_type: str = "text"

