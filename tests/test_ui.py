"""Simulate Telegram updates through the actual aiogram Dispatcher."""

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import Update

from autopost.contracts import Source
from autopost.db import Store
from autopost.desk import Desk
from autopost.newsroom import Newsroom
from autopost.ui import router


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store("sqlite+aiosqlite://")
        await self.store.init()
        self.addAsyncCleanup(self.store.engine.dispose)
        self.bot = Bot("42:fake")
        self.addAsyncCleanup(self.bot.session.close)
        self.sent = []

        async def fake(bot, method, **kwargs):
            if isinstance(method, (SendMessage, EditMessageText)):
                self.sent.append(method)
            return True

        self.bot.session = AsyncMock(side_effect=fake)
        self.app = Desk(self.store, self.bot, Newsroom(None), {100})
        self.dp = Dispatcher()
        self.dp.include_router(router(self.app))
        self.cid = (await self.store.connect(100, -1001111111111, "Редакция")).id

    async def feed(self, text=None, callback=None, uid=100):
        user = {"id": uid, "is_bot": False, "first_name": "Demo"}
        msg = {
            "message_id": 101,
            "date": 1700000000,
            "chat": {"type": "private", "id": uid},
            "from": user,
            "text": text or "Меню",
        }
        event = (
            {"message": msg}
            if not callback
            else {
                "callback_query": {
                    "id": "55",
                    "chat_instance": "test",
                    "message": msg,
                    "from": user,
                    "data": callback,
                }
            }
        )
        count = len(self.sent)
        await self.dp.feed_update(
            self.bot, Update.model_validate({"update_id": 1000, **event})
        )
        self.assertEqual(len(self.sent), count + 1)
        return self.sent[-1]

    async def test_navigation(self):
        screen = await self.feed("/start", uid=567)
        self.assertIn("567", screen.text)
        self.assertIsNone(screen.reply_markup)
        home = await self.feed("/start")
        screen = await self.feed(
            callback=home.reply_markup.inline_keyboard[0][0].callback_data
        )
        self.assertIn("Редакция", screen.text)
        await self.feed(callback=f"field:{self.cid}:topic")
        screen = await self.feed("Физика")
        self.assertIn("Физика", screen.text)
        await self.feed(callback=f"set:{self.cid}:post_type:2")
        confirmation = await self.feed(callback=f"set:{self.cid}:auto:0")
        c = await self.store.channel(100, self.cid)
        self.assertFalse(c.auto)
        self.assertEqual(c.post_type, "сатира")
        await self.feed(
            callback=confirmation.reply_markup.inline_keyboard[0][0].callback_data
        )
        self.assertTrue((await self.store.channel(100, self.cid)).auto)
        screen = await self.feed(callback=f"new:{self.cid}")
        self.assertIn("В очереди", screen.reply_markup.inline_keyboard[0][0].text)

    async def test_editor_retry(self):
        await self.store.configure(100, self.cid, "topic", "Физика")
        c = await self.store.channel(100, self.cid)
        quote = "В обсерватории открылась новая выставка."
        item = Source(
            url="https://example.org",
            title="Физика",
            summary=quote,
            published=datetime.now(UTC),
        )
        draft = {
            "text": quote + " Заходите в гости.",
            "evidence": [{"source": 1, "quote": quote}],
        }
        fake = AsyncMock(
            side_effect=[
                draft,
                {"approved": False, "reason": "Штамп"},
                draft,
                {"approved": True, "reason": "Готово"},
            ]
        )
        fake.tokens = 101
        with (
            patch("autopost.newsroom.gateway", return_value=fake),
            patch("autopost.newsroom.search", return_value=[item]) as search,
        ):
            result, urls, usage, _ = await self.app.news.write(c, [])
        self.assertEqual(result.status, "ok")
        self.assertEqual(usage, 101)
        self.assertEqual(urls, [str(item.url)])
        self.assertEqual(fake.await_args_list[2].args[1]["revision"]["issues"], "Штамп")
        search.assert_awaited_once()

    async def test_publish_from_inline_button(self):
        await self.store.configure(100, self.cid, "topic", "Физика")
        await self.store.enqueue(100, self.cid)
        queued, _ = await self.store.claim({100})
        job = await self.store.transition(
            queued,
            "draft",
            text="Первый тестовый выпуск",
            urls=["https://example.org/a"],
        )
        preview = await self.feed(callback=f"job:{job.id}")
        self.assertIn("Первый тестовый выпуск", preview.text)
        self.assertEqual(
            preview.reply_markup.inline_keyboard[-1][0].url, "https://example.org/a"
        )
        check = await self.feed(
            callback=preview.reply_markup.inline_keyboard[0][0].callback_data
        )
        self.assertIn("Опубликовать", check.text)
        button = check.reply_markup.inline_keyboard[0][0].callback_data
        from types import SimpleNamespace

        with (
            patch.object(self.app, "rights", new=AsyncMock()) as rights,
            patch.object(
                self.bot,
                "send_message",
                new=AsyncMock(return_value=SimpleNamespace(message_id=7)),
            ) as send,
        ):
            published = await self.feed(callback=button)
            self.assertIn("Опубликован", published.text)
            again = await self.feed(callback=button)
            self.assertIn("устарела", again.text)
            send.assert_awaited_once()
            rights.assert_awaited_once_with(100, -1001111111111)
