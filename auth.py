"""Одноразовая авторизация аккаунта бота в Twitch (Device Code Flow).

    python auth.py            # получить и сохранить токены в data/tokens.json
    python auth.py --revoke   # отозвать токен и удалить файл
"""
from __future__ import annotations

import argparse
import asyncio
import sys

import aiohttp

from config import ConfigError, load_config
from logger_config import register_secret
from twitch_auth import AuthError, TokenStore, TwitchAuth


async def run(revoke: bool) -> int:
    cfg = load_config()
    if not cfg.twitch_client_id:
        print("Заполни TWITCH_CLIENT_ID в .env (см. README, шаг про приложение Twitch).")
        return 1
    register_secret(cfg.twitch_client_secret)
    async with aiohttp.ClientSession() as session:
        auth = TwitchAuth(cfg.twitch_client_id, cfg.twitch_client_secret, TokenStore(cfg.token_file), session)
        if revoke:
            ok = await auth.revoke()
            print("Токен отозван на стороне Twitch, локальный файл удалён." if ok
                  else "Локальный файл удалён. Отзыв на стороне Twitch не подтверждён — "
                       "отключи приложение вручную: twitch.tv/settings/connections")
            return 0
        try:
            tokens = await auth.device_flow()
        except AuthError as exc:
            print(f"Ошибка: {exc}")
            return 1
        print(f"Готово! Авторизован аккаунт: {tokens.login}")
        print(f"Права: {', '.join(tokens.scopes)}")
        if cfg.twitch_bot_username and tokens.login != cfg.twitch_bot_username:
            print(f"ВНИМАНИЕ: TWITCH_BOT_USERNAME={cfg.twitch_bot_username}, а авторизован {tokens.login}. "
                  "Поправь .env или авторизуйся нужным аккаунтом.")
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Авторизация бота в Twitch")
    parser.add_argument("--revoke", action="store_true", help="отозвать токен и удалить data/tokens.json")
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(run(args.revoke)))
    except ConfigError as exc:
        print(f"Ошибка настроек: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)

