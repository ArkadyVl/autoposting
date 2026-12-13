import argparse
import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.utils.token import TokenValidationError
from aiohttp_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError
from dotenv import load_dotenv

from .db import Store
from .desk import Desk
from .newsroom import Newsroom
from .ui import router

log = logging.getLogger(__name__)


async def proxy_errors(make_request, bot, method):
    # aiohttp-socks exceptions can bypass aiogram's ClientError handler.
    try:
        return await make_request(bot, method)
    except (ProxyConnectionError, ProxyTimeoutError, ProxyError) as err:
        raise TelegramNetworkError(method=method, message=type(err).__name__) from None


async def wait_for_telegram(bot, *, via_proxy):
    """Prime bot.me() before polling or taking a job from the queue."""
    delay = 1
    while True:
        try:
            async with asyncio.timeout(10):
                await bot.me()
            return
        except TelegramUnauthorizedError:
            raise SystemExit(
                "Telegram отклонил BOT_TOKEN. Проверь токен в .env."
            ) from None
        except (
            TelegramNetworkError,
            TelegramServerError,
            TimeoutError,
            TelegramRetryAfter,
        ) as err:
            pause = (
                max(delay, err.retry_after)
                if isinstance(err, TelegramRetryAfter)
                else delay
            )
            log.warning(
                "Telegram getMe %s (%s). Повтор через %s с.",
                "через прокси" if via_proxy else "напрямую",
                type(err).__name__,
                pause,
            )
        await asyncio.sleep(pause)
        delay = min(delay * 2, 30)


async def serve(mode="all"):
    from .worker import run_worker

    load_dotenv(Path.cwd() / ".env", encoding="utf-8-sig")
    try:
        allowed = {
            int(x.strip())
            for x in os.getenv("ALLOWED_USER_IDS", "").split(",")
            if x.strip()
        }
        proxy = os.getenv("PROXY_URL") or None
        tg_proxy = os.getenv("TELEGRAM_PROXY_URL", proxy) or None
        bot = Bot(os.getenv("BOT_TOKEN", ""), session=AiohttpSession(proxy=tg_proxy))
        if tg_proxy:
            bot.session.middleware(proxy_errors)
    except (TokenValidationError, ValueError):
        raise SystemExit(
            "Проверь BOT_TOKEN, прокси и ALLOWED_USER_IDS в .env"
        ) from None
    if not allowed:
        print(
            "Список доступа пуст. Отправь боту /start и добавь свой ID в ALLOWED_USER_IDS."
        )
    store = Store(os.getenv("DATABASE_URL") or "sqlite+aiosqlite:///autopost.db")
    try:
        await store.init()
        await wait_for_telegram(bot, via_proxy=bool(tg_proxy))
        async with httpx.AsyncClient(proxy=proxy, timeout=50) as client:
            desk = Desk(store, bot, Newsroom(client), allowed, combined=mode == "all")
            if mode == "worker":
                await run_worker(desk)
                return
            dp = Dispatcher(events_isolation=SimpleEventIsolation())
            dp.include_router(router(desk))
            worker = asyncio.create_task(run_worker(desk)) if mode == "all" else None
            try:
                await dp.start_polling(bot, close_bot_session=False)
            finally:
                if worker:
                    worker.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker
    finally:
        await bot.session.close()
        await store.engine.dispose()


def run(mode):
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with suppress(KeyboardInterrupt):
        asyncio.run(serve(mode))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AutoPost Telegram")
    parser.add_argument(
        "--ui-only", action="store_true", help="Воркер запущен отдельно"
    )
    args = parser.parse_args()
    run("ui" if args.ui_only else "all")
