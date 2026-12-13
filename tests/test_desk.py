import asyncio
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import SecretStr

from autopost.contracts import Result, Source
from autopost.db import Notice, Store
from autopost.desk import Desk
from autopost.llm import Gateway
from autopost.newsroom import Newsroom, gateway, parse_page


class DeskTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store("sqlite+aiosqlite:///" + tmp.name + "/test.db")
        self.addAsyncCleanup(self.store.engine.dispose)
        await self.store.init()
        self.bot = AsyncMock()
        self.bot.id = 42
        self.bot.get_chat.return_value = Obj(
            id=-1001234567890, type="channel", title="Тест"
        )
        self.bot.get_chat_member.side_effect = lambda chat, user: (
            Obj(status="administrator", can_post_messages=True)
            if user == 42
            else Obj(status="creator")
        )
        self.bot.send_message.return_value = Obj(message_id=15)
        self.news = AsyncMock()
        self.news.write.return_value = (
            Result(status="ok", text="Текст поста"),
            ["https://example.org"],
            303,
            "",
        )
        self.app = Desk(self.store, self.bot, self.news, {1, 2})
        c = await self.app.connect(1, "@name")
        self.cid = c.id
        await self.set_field("topic", "Космос")

    async def set_field(self, key, value):
        await self.store.configure(1, self.cid, key, value)

    async def scheduled(self):
        await self.set_field("auto", True)
        with patch("autopost.db.now", return_value=1):
            await self.set_field("interval", 1)

    async def manual(self):
        await self.store.enqueue(1, self.cid)
        j, _ = await self.app.work()
        return j

    async def test_access(self):
        with self.assertRaises(Notice):
            await self.store.configure(2, self.cid, "style", "changed")
        self.bot.get_chat_member.side_effect = lambda *a: Obj(
            status="administrator", can_post_messages=True
        )
        with self.assertRaises(Notice):
            await self.app.connect(2, "@name")
        await self.store.enqueue(1, self.cid)
        j, _ = await self.app.work()
        self.assertEqual(j.status, "failed")
        self.news.write.assert_not_called()

    async def test_manual(self):
        await self.set_field("auto", True)
        j = await self.manual()
        self.assertEqual(j.status, "draft")
        self.bot.send_message.assert_not_called()
        with self.assertRaises(Notice):
            await self.app.publish(2, j.id, j.version)
        with self.assertRaises(Notice):
            await self.store.enqueue(1, self.cid)
        edit = await self.app.change(1, j.id, j.version, "edit", "Новая версия")
        with self.assertRaises(Notice):
            await self.app.publish(1, j.id, j.version)
        out = await asyncio.gather(
            *(self.app.publish(1, j.id, edit.version) for _ in range(2)),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(x, Notice) for x in out), 1)
        self.bot.send_message.assert_awaited_once()
        last = (await self.store.history(self.cid, posted=True))[0]
        self.assertEqual((last.message_id, last.text), (15, "Новая версия"))

    async def test_scheduled(self):
        await self.scheduled()
        await asyncio.gather(self.app.work(), self.app.work())
        self.bot.send_message.assert_awaited_once()
        self.news.write.assert_awaited_once()
        await self.manual()
        self.assertEqual(self.news.write.await_args.args[1][0].status, "posted")

    async def test_pause(self):
        await self.scheduled()

        async def pause(*args):
            await self.set_field("interval", 0)
            return self.news.write.return_value

        self.news.write.side_effect = pause
        j, _ = await self.app.work()
        self.assertEqual(j.status, "draft")
        self.bot.send_message.assert_not_called()

    async def test_uncertain(self):
        self.bot.send_message.side_effect = TimeoutError()
        await self.scheduled()
        j, _ = await self.app.work()
        self.assertEqual(j.status, "uncertain")
        with self.assertRaises(Notice):
            await self.app.publish(1, j.id, j.version)
        await self.app.change(1, j.id, j.version, "confirmed")
        self.bot.send_message.assert_awaited_once()

    async def test_review(self):
        await self.scheduled()
        self.news.write.return_value = (
            Result(status="needs_review", text="Ошибка"),
            [],
            0,
            "",
        )
        j, _ = await self.app.work()
        self.assertEqual(j.status, "review")
        self.bot.send_message.assert_not_called()
        await self.app.change(1, j.id, j.version, "reject")
        await self.store.disconnect(1, self.cid)
        self.assertFalse(await self.store.channels(1))

    async def test_photo(self):
        await self.set_field("photo", "file")
        self.bot.send_photo.return_value = Obj(message_id=12)
        j = await self.manual()
        self.assertEqual(j.photo, "file")
        await self.app.publish(1, j.id, j.version)
        self.bot.send_photo.assert_awaited_once()

    def test_no_paid_fallback(self):
        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "fake"}, clear=True),
            self.assertRaises(RuntimeError),
        ):
            gateway(None, Obj(owner=1, personal=True))

    def test_page(self):
        body, photo = parse_page(
            '<meta property="og:image" content="https://example.org/image"><article><p>Телескоп впервые за десять лет изменил направление наблюдения.</p></article>'
        )
        self.assertIn("Телескоп", body)
        self.assertTrue(photo.startswith("https"))

    async def test_restore_after_restart(self):
        await self.store.enqueue(1, self.cid)
        await self.store.engine.dispose()
        await self.store.init()
        j, _ = await self.app.work()
        self.assertEqual(j.status, "draft")
        with patch("autopost.db.now", return_value=1):
            await self.store.transition(j, "sending")
        self.assertIsNone(await self.app.work())
        j, _ = await self.store.job(1, j.id)
        self.assertEqual(j.status, "uncertain")
        self.bot.send_message.assert_not_called()

    async def test_skip_releases_slot(self):
        self.news.write.return_value = (
            Result(status="no_content", reason="Нет новостей"),
            [],
            0,
            "",
        )
        self.assertEqual((await self.manual()).status, "skipped")
        self.assertEqual((await self.manual()).status, "skipped")

    async def test_unverified_retry_never_publishes_or_blocks_next_issue(self):
        await self.set_field("image", "ai")
        await self.scheduled()
        item = Source(
            title="Космос",
            summary="Обсерватория открыла новый зал.",
            url="https://example.org/a",
            published=datetime.now(UTC),
        )
        draft = {
            "text": "Обсерватория закрылась на неопределённый срок.",
            "evidence": [{"source": 1, "quote": "Обсерватория закрылась"}],
        }
        response = {
            "choices": [{"message": {"content": json.dumps(draft)}}],
            "usage": {"total_tokens": 70},
        }
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=response)
            )
        ) as client:
            model = Gateway(client, "groq", "test", SecretStr("fake"))
            self.app.news = Newsroom(client)
            with (
                patch("autopost.newsroom.gateway", return_value=model),
                patch("autopost.newsroom.search", return_value=[item]) as search,
                patch.object(self.app.news, "illustrate") as illustrate,
            ):
                job, _ = await self.app.work()
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.tokens, 140)
        self.assertIn("Цитата №1", job.reason)
        self.assertFalse(job.text or job.urls or job.active)
        self.bot.send_message.assert_not_called()
        self.bot.send_photo.assert_not_called()
        illustrate.assert_not_awaited()
        search.assert_awaited_once()
        await self.store.enqueue(1, self.cid)

    async def test_cover_missing_pauses_auto(self):
        await self.set_field("image", "article")
        await self.scheduled()
        j, _ = await self.app.work()
        self.assertEqual(j.status, "review")
        self.assertIn("Обложка", j.reason)
        self.bot.send_message.assert_not_called()
        self.bot.send_photo.assert_not_called()
