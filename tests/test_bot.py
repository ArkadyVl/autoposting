import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.methods import GetMe
from aiohttp_socks import ProxyConnectionError

from autopost.bot import serve, wait_for_telegram


class TelegramStartup(unittest.IsolatedAsyncioTestCase):
    async def test_proxy_recovers_before_polling_and_get_me_is_cached(self):
        requests = []
        identity = object()

        async def offline_then_online(bot, method, **kwargs):
            self.assertIsInstance(method, GetMe)
            requests.append(method)
            if len(requests) == 1:
                raise ProxyConnectionError("private proxy details")
            return identity

        async def poll(bot, **kwargs):
            self.assertEqual(len(requests), 2)
            self.assertIs(await bot.me(), identity)

        env = {
            "BOT_TOKEN": "42:fake",
            "PROXY_URL": "socks5://127.0.0.1:2080",
            "ALLOWED_USER_IDS": "123",
            "DATABASE_URL": "sqlite+aiosqlite://",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch("autopost.bot.load_dotenv"),
            patch.object(
                AiohttpSession, "make_request", side_effect=offline_then_online
            ),
            patch.object(Dispatcher, "start_polling", side_effect=poll) as polling,
            patch("autopost.bot.asyncio.sleep", new=AsyncMock()),
            self.assertLogs("autopost.bot", level="WARNING") as logs,
        ):
            await serve("ui")
        polling.assert_awaited_once()
        self.assertEqual(len(requests), 2)
        self.assertIn("через прокси", logs.output[0])
        self.assertNotIn("private", str(logs.output))

    async def test_startup_backoff_rate_limit_and_cancellation(self):
        bot = AsyncMock(spec=Bot)
        bot.me.side_effect = [
            TelegramNetworkError(GetMe(), "ClientOSError"),
            TimeoutError(),
            TelegramServerError(GetMe(), "temporary"),
            TelegramRetryAfter(GetMe(), "rate limited", retry_after=45),
            TimeoutError(),
            TimeoutError(),
            TimeoutError(),
            asyncio.CancelledError(),
        ]
        with (
            patch("autopost.bot.asyncio.sleep", new=AsyncMock()) as pause,
            self.assertLogs("autopost.bot", level="WARNING"),
            self.assertRaises(asyncio.CancelledError),
        ):
            await wait_for_telegram(bot, via_proxy=False)
        self.assertEqual(
            [call.args[0] for call in pause.await_args_list], [1, 2, 4, 45, 16, 30, 30]
        )

    async def test_rejected_token_is_not_retried_or_logged(self):
        bot = AsyncMock(spec=Bot)
        bot.me.side_effect = TelegramUnauthorizedError(GetMe(), "private")
        with self.assertRaises(SystemExit) as exc:
            await wait_for_telegram(bot, via_proxy=False)
        self.assertIn("BOT_TOKEN", str(exc.exception))
        self.assertNotIn("private", str(exc.exception))
        bot.me.assert_awaited_once()
