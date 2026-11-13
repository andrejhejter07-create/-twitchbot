"""OAuth Twitch: Device Code Flow, хранение/обновление токенов, проверка (validate)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

import aiohttp

from logger_config import register_secret

log = logging.getLogger("bot.auth")

OAUTH_BASE = "https://id.twitch.tv/oauth2"
# Минимум прав: читать чат (EventSub) и писать в чат (Send Chat Message API) от имени аккаунта бота.
REQUIRED_SCOPES = ("user:read:chat", "user:write:chat")
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
EXPIRY_MARGIN = 300  # обновляем токен за 5 минут до истечения


class AuthError(Exception):
    """Ошибка авторизации Twitch, которую нельзя исправить повтором (нужны действия пользователя)."""


@dataclass
class Tokens:
    access_token: str
    refresh_token: str
    expires_at: float
    user_id: str = ""
    login: str = ""
    scopes: list[str] = field(default_factory=list)


class TokenStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> Tokens | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return Tokens(**data)
        except (json.JSONDecodeError, TypeError, OSError):
            log.error("Файл токенов повреждён: %s. Запусти: python auth.py", self.path)
            return None

    def save(self, tokens: Tokens) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(tokens), ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)  # атомарная замена, чтобы не потерять токен при сбое

    def delete(self) -> None:
        if self.path.exists():
            self.path.unlink()


class TwitchAuth:
    def __init__(self, client_id: str, client_secret: str, store: TokenStore,
                 session: aiohttp.ClientSession, clock: Callable[[], float] = time.time):
        self.client_id = client_id
        self.client_secret = client_secret
        self.store = store
        self.session = session
        self._clock = clock
        self._lock = asyncio.Lock()
        self.tokens: Tokens | None = None

    # --- вспомогательное ---
    def _remember(self, tokens: Tokens) -> None:
        self.tokens = tokens
        register_secret(tokens.access_token)
        register_secret(tokens.refresh_token)
        self.store.save(tokens)

    async def _post(self, path: str, form: dict) -> tuple[int, dict]:
        async with self.session.post(f"{OAUTH_BASE}/{path}", data=form,
                                     timeout=aiohttp.ClientTimeout(total=20)) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:
                body = {}
            return resp.status, body if isinstance(body, dict) else {}

    async def validate(self, access_token: str) -> dict | None:
        """GET /oauth2/validate. None — токен недействителен (401)."""
        async with self.session.get(f"{OAUTH_BASE}/validate", headers={"Authorization": f"OAuth {access_token}"},
                                    timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status == 200:
                return await resp.json(content_type=None)
            if resp.status == 401:
                return None
            raise aiohttp.ClientError(f"validate вернул HTTP {resp.status}")

    # --- публичный API ---
    def load_saved(self) -> Tokens:
        tokens = self.store.load()
        if not tokens:
            raise AuthError("Нет сохранённых токенов Twitch. Сначала выполни: python auth.py")
        register_secret(tokens.access_token)
        register_secret(tokens.refresh_token)
        self.tokens = tokens
        return tokens

    async def ensure_valid(self) -> Tokens:
        """Проверяет токен; при необходимости обновляет; проверяет наличие нужных прав."""
        tokens = self.tokens or self.load_saved()
        info = await self.validate(tokens.access_token)
        if info is None:
            log.info("Токен Twitch недействителен или истёк — обновляю")
            await self.refresh()
            tokens = self.tokens  # type: ignore[assignment]
            info = await self.validate(tokens.access_token)
            if info is None:
                raise AuthError("Twitch не принимает токен даже после обновления. Запусти: python auth.py")
        if info.get("client_id") and info["client_id"] != self.client_id:
            raise AuthError("Токен выдан другому приложению (TWITCH_CLIENT_ID не совпадает). Запусти: python auth.py")
        tokens.user_id = str(info.get("user_id", tokens.user_id))
        tokens.login = str(info.get("login", tokens.login)).lower()
        tokens.scopes = list(info.get("scopes") or [])
        tokens.expires_at = self._clock() + int(info.get("expires_in", 0) or 0)
        missing = [s for s in REQUIRED_SCOPES if s not in tokens.scopes]
        if missing:
            raise AuthError(f"У токена не хватает прав: {', '.join(missing)}. Запусти: python auth.py")
        self._remember(tokens)
        return tokens

    async def get_token(self) -> str:
        async with self._lock:
            tokens = self.tokens or self.load_saved()
            if tokens.expires_at - EXPIRY_MARGIN < self._clock():
                await self._refresh_locked()
            return self.tokens.access_token  # type: ignore[union-attr]

    async def refresh(self) -> None:
        async with self._lock:
            await self._refresh_locked()

    async def _refresh_locked(self) -> None:
        tokens = self.tokens or self.load_saved()
        form = {"client_id": self.client_id, "grant_type": "refresh_token",
                "refresh_token": tokens.refresh_token}
        if self.client_secret:
            form["client_secret"] = self.client_secret
        status, body = await self._post("token", form)
        if status == 200 and body.get("access_token"):
            tokens.access_token = body["access_token"]
            tokens.refresh_token = body.get("refresh_token", tokens.refresh_token)
            tokens.expires_at = self._clock() + int(body.get("expires_in", 3600))
            self._remember(tokens)
            log.info("Токен Twitch обновлён")
            return
        if status in (400, 401):
            raise AuthError("Refresh-токен недействителен или отозван "
                            f"({body.get('message', status)}). Запусти: python auth.py")
        raise aiohttp.ClientError(f"обновление токена: HTTP {status}")  # временный сбой — повторит вызывающий

    async def device_flow(self, say: Callable[[str], None] = print,
                          sleep: Callable[[float], "asyncio.Future"] = asyncio.sleep) -> Tokens:
        """Авторизация без браузера на этой машине: пользователь вводит код на twitch.tv/activate."""
        status, body = await self._post("device", {"client_id": self.client_id, "scopes": " ".join(REQUIRED_SCOPES)})
        if status != 200 or "device_code" not in body:
            raise AuthError(f"Twitch не выдал код устройства (HTTP {status}: {body.get('message', body)}). "
                            "Проверь TWITCH_CLIENT_ID и что тип приложения — Public.")
        register_secret(body["device_code"])
        say("\n1) Открой в браузере: " + body.get("verification_uri", "https://www.twitch.tv/activate"))
        say("2) ВАЖНО: войди в Twitch под аккаунтом " + os.environ.get("TWITCH_BOT_USERNAME", "бота") + ".")
        say(f"3) Если код не подставился сам, введи: {body.get('user_code', '?')}")
        say("4) Нажми «Авторизовать». Жду подтверждения...\n")
        deadline = self._clock() + int(body.get("expires_in", 600))
        interval = max(int(body.get("interval", 5)), 1)
        while self._clock() < deadline:
            await sleep(interval)
            status, resp = await self._post("token", {
                "client_id": self.client_id, "scopes": " ".join(REQUIRED_SCOPES),
                "device_code": body["device_code"], "grant_type": DEVICE_GRANT,
                **({"client_secret": self.client_secret} if self.client_secret else {})})
            if status == 200 and resp.get("access_token"):
                tokens = Tokens(resp["access_token"], resp.get("refresh_token", ""),
                                self._clock() + int(resp.get("expires_in", 3600)))
                self.tokens = tokens
                register_secret(tokens.access_token)
                register_secret(tokens.refresh_token)
                return await self.ensure_valid()
            msg = str(resp.get("message", "")).lower()
            if "authorization_pending" in msg:
                continue
            if "slow_down" in msg:
                interval += 5
                continue
            raise AuthError(f"Авторизация не удалась: {resp.get('message', status)}")
        raise AuthError("Время ожидания подтверждения истекло. Запусти python auth.py ещё раз.")

    async def revoke(self) -> bool:
        """Отозвать текущий access-токен на стороне Twitch и удалить локальный файл."""
        tokens = self.tokens or self.store.load()
        ok = False
        if tokens:
            status, _ = await self._post("revoke", {"client_id": self.client_id, "token": tokens.access_token})
            ok = status == 200
        self.store.delete()
        return ok

