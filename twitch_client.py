"""Twitch: чтение чата через EventSub WebSocket, отправка через Helix «Send Chat Message»."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable

import aiohttp

from models import ChatMessage
from twitch_auth import AuthError, TwitchAuth

log = logging.getLogger("bot.twitch")

EVENTSUB_WS_URL = "wss://eventsub.wss.twitch.tv/ws"
HELIX = "https://api.twitch.tv/helix"


@dataclass(frozen=True)
class SendResult:
    ok: bool
    status: int = 0
    reason: str = ""
    fatal: bool = False
    message_id: str = ""


def parse_chat_event(event: dict, now: float | None = None) -> ChatMessage | None:
    """Преобразует событие channel.chat.message в ChatMessage. None — если событие не подходит."""
    try:
        # при Shared Chat приходят сообщения из чужих каналов — их игнорируем
        src = event.get("source_broadcaster_user_id")
        if src and src != event["broadcaster_user_id"]:
            return None
        badges = {b.get("set_id") for b in (event.get("badges") or [])}
        return ChatMessage(
            message_id=event["message_id"],
            channel_login=event["broadcaster_user_login"].lower(),
            channel_id=event["broadcaster_user_id"],
            user_id=event["chatter_user_id"],
            user_login=event["chatter_user_login"].lower(),
            user_name=event.get("chatter_user_name") or event["chatter_user_login"],
            text=str((event.get("message") or {}).get("text", "")),
            timestamp=now if now is not None else time.time(),
            is_broadcaster="broadcaster" in badges,
            is_moderator="moderator" in badges,
            is_vip="vip" in badges,
            is_subscriber="subscriber" in badges or "founder" in badges,
            message_type=str(event.get("message_type", "text")),
        )
    except (KeyError, TypeError, AttributeError):
        log.warning("Не удалось разобрать событие чата (неожиданный формат)")
        return None


class TwitchChatClient:
    def __init__(self, session: aiohttp.ClientSession, auth: TwitchAuth, channels: tuple[str, ...],
                 on_message: Callable[[ChatMessage], Awaitable[None]], ws_url: str = EVENTSUB_WS_URL):
        self.session = session
        self.auth = auth
        self.channels = channels
        self.on_message = on_message
        self.ws_url = ws_url
        self.channel_ids: dict[str, str] = {}
        self.connected = False
        self._seen: deque[str] = deque(maxlen=1000)
        self._seen_set: set[str] = set()
        self.subscribe_calls = 0
        self._session_id = ""

    # --- HTTP helpers ---
    async def _headers(self) -> dict:
        return {"Authorization": f"Bearer {await self.auth.get_token()}", "Client-Id": self.auth.client_id}

    async def resolve_channels(self) -> None:
        params = [("login", c) for c in self.channels]
        async with self.session.get(f"{HELIX}/users", params=params, headers=await self._headers(),
                                    timeout=aiohttp.ClientTimeout(total=20)) as resp:
            body = await resp.json(content_type=None)
            if resp.status == 401:
                await self.auth.refresh()
                raise aiohttp.ClientError("токен был обновлён, повторите")
            if resp.status != 200:
                raise aiohttp.ClientError(f"users: HTTP {resp.status} {body.get('message', '')}")
        for u in body.get("data", []):
            self.channel_ids[u["login"].lower()] = u["id"]
        missing = [c for c in self.channels if c not in self.channel_ids]
        if missing:
            raise AuthError(f"Канал(ы) не найдены на Twitch: {', '.join(missing)}. Проверь TWITCH_CHANNEL.")

    async def _subscribe(self, session_id: str, broadcaster_id: str) -> None:
        payload = {
            "type": "channel.chat.message", "version": "1",
            "condition": {"broadcaster_user_id": broadcaster_id, "user_id": self.auth.tokens.user_id},
            "transport": {"method": "websocket", "session_id": session_id},
        }
        for attempt in (1, 2):
            self.subscribe_calls += 1
            async with self.session.post(f"{HELIX}/eventsub/subscriptions", json=payload,
                                         headers=await self._headers(),
                                         timeout=aiohttp.ClientTimeout(total=15)) as resp:
                body = await resp.json(content_type=None)
                if resp.status in (200, 202):
                    return
                msg = body.get("message", "") if isinstance(body, dict) else ""
                if resp.status == 401 and attempt == 1:
                    await self.auth.refresh()
                    continue
                if resp.status in (401, 403):
                    raise AuthError(f"Twitch отказал в подписке на чат (HTTP {resp.status}: {msg}). "
                                    "Проверь права токена и что аккаунту бота разрешено читать этот чат; "
                                    "при необходимости запусти python auth.py.")
                raise aiohttp.ClientError(f"подписка на чат: HTTP {resp.status} {msg}")

    async def send_message(self, channel_login: str, text: str) -> SendResult:
        broadcaster_id = self.channel_ids[channel_login]
        for attempt in (1, 2):
            try:
                async with self.session.post(
                        f"{HELIX}/chat/messages",
                        json={"broadcaster_id": broadcaster_id, "sender_id": self.auth.tokens.user_id,
                              "message": text},
                        headers=await self._headers(), timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    status = resp.status
                    body = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                return SendResult(False, 0, f"сеть: {type(exc).__name__}")
            msg = body.get("message", "") if isinstance(body, dict) else ""
            if status == 401 and attempt == 1:
                try:
                    await self.auth.refresh()
                except AuthError as exc:
                    return SendResult(False, 401, str(exc), fatal=True)
                continue
            if status == 200:
                item = ((body or {}).get("data") or [{}])[0]
                if item.get("is_sent"):
                    return SendResult(True, 200, message_id=item.get("message_id", ""))
                drop = item.get("drop_reason") or {}
                return SendResult(False, 200, f"сообщение отклонено Twitch: {drop.get('code')} {drop.get('message', '')}")
            return SendResult(False, status, msg or f"HTTP {status}", fatal=status in (401, 403))
        return SendResult(False, 401, "не удалось авторизоваться", fatal=True)

    # --- WebSocket ---
    async def _read_welcome(self, ws) -> int:
        msg = await ws.receive(timeout=15)
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise ConnectionError(f"нет приветствия от Twitch (тип {msg.type})")
        data = json.loads(msg.data)
        if data["metadata"]["message_type"] != "session_welcome":
            raise ConnectionError("первое сообщение не session_welcome")
        self._session_id = data["payload"]["session"]["id"]
        return int(data["payload"]["session"].get("keepalive_timeout_seconds") or 10)

    def _is_duplicate(self, message_id: str) -> bool:
        if message_id in self._seen_set:
            return True
        if len(self._seen) == self._seen.maxlen:
            self._seen_set.discard(self._seen[0])
        self._seen.append(message_id)
        self._seen_set.add(message_id)
        return False

    async def run_session(self) -> None:
        """Одно WebSocket-подключение: до разрыва. Исключение — сигнал переподключиться."""
        ws = await self.session.ws_connect(self.ws_url)
        try:
            keepalive = await self._read_welcome(ws)
            # на новом подключении подписки нужно создать за 10 секунд после приветствия
            for channel in self.channels:
                await self._subscribe(self._session_id, self.channel_ids[channel])
            self.connected = True
            log.info("Подключено к чату Twitch: %s", ", ".join(self.channels))
            while True:
                try:
                    msg = await ws.receive(timeout=keepalive + 10)
                except asyncio.TimeoutError:
                    raise ConnectionError("Twitch давно ничего не присылал (keepalive timeout)") from None
                if msg.type == aiohttp.WSMsgType.TEXT:
                    new_ws = await self._handle_frame(json.loads(msg.data), ws)
                    if new_ws is not None:  # Twitch попросил перейти на другой сервер
                        old, ws = ws, new_ws[0]
                        keepalive = new_ws[1] or keepalive
                        await old.close()
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED,
                                  aiohttp.WSMsgType.ERROR):
                    raise ConnectionError(f"соединение закрыто (код {ws.close_code})")
        finally:
            self.connected = False
            await ws.close()

    async def _handle_frame(self, data: dict, ws):
        meta = data.get("metadata", {})
        mtype = meta.get("message_type")
        if mtype == "session_keepalive":
            return None
        if mtype == "notification":
            if self._is_duplicate(meta.get("message_id", "")):
                return None
            if meta.get("subscription_type") == "channel.chat.message":
                chat = parse_chat_event(data["payload"]["event"])
                if chat:
                    await self.on_message(chat)
            return None
        if mtype == "session_reconnect":
            url = data["payload"]["session"]["reconnect_url"]
            log.info("Twitch просит переподключиться на другой сервер — переключаюсь без потери подписок")
            new_ws = await self.session.ws_connect(url)
            try:
                keepalive = await self._read_welcome(new_ws)
            except Exception:
                await new_ws.close()
                raise
            return new_ws, keepalive
        if mtype == "revocation":
            sub = data["payload"]["subscription"]
            status = sub.get("status", "")
            log.error("Twitch отозвал подписку на чат: %s", status)
            if status in ("authorization_revoked", "user_removed"):
                raise AuthError("Доступ бота отозван на стороне Twitch. Запусти python auth.py")
            raise ConnectionError(f"подписка отозвана: {status}")
        return None

    async def run_forever(self) -> None:
        """Подключается и переподключается с нарастающей паузой. Останавливается только при AuthError."""
        backoff = 1.0
        while True:
            started = time.monotonic()
            try:
                await self.auth.ensure_valid()
                if not self.channel_ids:
                    await self.resolve_channels()
                await self.run_session()
            except AuthError:
                raise
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, ConnectionError, asyncio.TimeoutError, OSError, json.JSONDecodeError) as exc:
                if time.monotonic() - started > 60:
                    backoff = 1.0
                delay = min(60.0, backoff) + random.uniform(0, 1)
                log.warning("Соединение с Twitch потеряно (%s: %s). Переподключение через %.0f с",
                            type(exc).__name__, exc, delay)
                await asyncio.sleep(delay)
                backoff = min(60.0, backoff * 2)

