import argparse
import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv

from .db import Store
from .desk import Desk
from .newsroom import Newsroom
from .ui import router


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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AutoPost Telegram")
    parser.add_argument(
        "--ui-only", action="store_true", help="Воркер запущен отдельно"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(serve("ui" if args.ui_only else "all"))
