import asyncio
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import SecretStr

from autopost.contracts import Result, Source
from autopost.db import Notice, Store
from autopost.desk import Desk
from autopost.llm import Gateway
from autopost.newsroom import Newsroom, gateway, parse_page
from autopost.post import preview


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
            id=-1001234567890, type="channel", title="Тест", username="testchannel"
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

    async def test_mix_can_publish_a_sourced_opinion(self):
        position = "Хочу видеть данные обсерватории в открытом доступе."
        await self.set_field("post_type", "микс")
        await self.set_field("mix_weights", "новость 40, мнение 60")
        await self.set_field("position", position)
        source = Source(
            title="Космос",
            summary="Обсерватория выложила в открытый доступ архив снимков.",
            url="https://example.org/archive",
            published=datetime.now(UTC),
        )
        model = AsyncMock(
            side_effect=[
                {
                    "text": "Обсерватория открыла архив снимков. Вот бы так со всеми данными!",
                    "evidence": [{"source": 1, "passage": 1}],
                },
                {"approved": True, "reason": "Архив открыт, оценка отражает позицию."},
            ]
        )
        model.tokens = 120
        self.app.news = Newsroom(None)
        with (
            patch("autopost.newsroom.gateway", return_value=model),
            patch("autopost.newsroom.search", return_value=[source]),
        ):
            j = await self.manual()
        self.assertEqual((j.genre, j.status, j.tokens), ("мнение", "draft", 120))
        writer, reviewer = model.await_args_list
        for call in (writer, reviewer):
            self.assertEqual(call.args[1]["request"]["position"], position)
        self.assertEqual(
            reviewer.args[1]["draft"]["evidence"][0]["quote"], source.summary
        )
        await self.app.publish(1, j.id, j.version)
        sent = self.bot.send_message.await_args.kwargs
        self.assertEqual(sent["entities"][-1].url, str(source.url))
        self.assertEqual((await self.store.enqueue(1, self.cid)).genre, "новость")

    async def test_scheduled(self):
        await self.scheduled()
        await asyncio.gather(self.app.work(), self.app.work())
        self.bot.send_message.assert_awaited_once()
        self.news.write.assert_awaited_once()
        sent = self.bot.send_message.await_args.kwargs
        self.assertNotIn("reply_markup", sent)
        self.assertTrue(sent["disable_web_page_preview"])
        self.assertEqual(
            sent["text"], "Текст поста\n\nПодписаться | Поделиться | Источник"
        )
        edited = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edited["message_id"], 15)
        self.assertEqual(edited["text"], sent["text"])
        self.assertNotIn("reply_markup", edited)
        subscribe, share, source = edited["entities"]
        self.assertEqual(subscribe.url, "https://t.me/testchannel")
        self.assertEqual(source.url, "https://example.org")
        self.assertEqual(
            parse_qs(urlsplit(share.url).query)["url"], ["https://t.me/testchannel/15"]
        )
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
        self.assertFalse((await self.store.channel_page(1, 0))[0])

    async def test_photo(self):
        await self.set_field("photo", "file")
        self.bot.send_photo.return_value = Obj(message_id=12)
        j = await self.manual()
        self.assertEqual(j.photo, "file")
        await self.app.publish(1, j.id, j.version)
        self.bot.send_photo.assert_awaited_once()
        sent = self.bot.send_photo.await_args.kwargs
        self.assertNotIn("reply_markup", sent)
        self.assertTrue(sent["caption"].endswith("Подписаться | Поделиться | Источник"))
        edited = self.bot.edit_message_caption.await_args.kwargs
        self.assertEqual(edited["caption"], sent["caption"])
        self.assertEqual(edited["message_id"], 12)
        self.assertEqual(
            parse_qs(urlsplit(edited["caption_entities"][1].url).query)["url"],
            ["https://t.me/testchannel/12"],
        )

    async def test_blog_photo_keeps_preset_across_switch_and_edit(self):
        await self.set_field("author_preset", "live_blog")
        await self.set_field("photo", "file")
        job = await self.manual()
        self.assertEqual(job.author_preset, "live_blog")
        await self.set_field("author_preset", "standard")
        job, channel = await self.store.job(1, job.id)
        suffix = "\n\nПодписаться | Поделиться | Источник"
        self.assertEqual(preview(job, channel).render()[0], job.text + suffix)
        body = "я" * (1024 - len(suffix))
        edited = await self.app.change(1, job.id, job.version, "edit", body)
        self.bot.send_photo.return_value = Obj(message_id=16)
        await self.app.publish(1, edited.id, edited.version)
        for fn in (self.bot.send_photo, self.bot.edit_message_caption):
            self.assertEqual(fn.await_args.kwargs["caption"], body + suffix)
        self.assertEqual((await self.manual()).author_preset, "standard")

    async def test_share_failure_keeps_confirmed_delivery(self):
        j = await self.manual()
        self.bot.edit_message_text.side_effect = TimeoutError()
        with self.assertLogs("autopost.desk", level="WARNING"):
            posted = await self.app.publish(1, j.id, j.version)
        self.assertEqual((posted.status, posted.message_id), ("posted", 15))
        with self.assertRaises(Notice):
            await self.app.publish(1, j.id, j.version)
        self.bot.send_message.assert_awaited_once()
        share = self.bot.send_message.await_args.kwargs["entities"][1]
        self.assertEqual(
            parse_qs(urlsplit(share.url).query)["url"], ["https://t.me/testchannel"]
        )

    async def test_photo_edit_counts_footer_and_utf16_and_does_not_duplicate(self):
        await self.set_field("photo", "file")
        j = await self.manual()
        suffix = "\n\nПодписаться | Поделиться | Источник"
        body = "📊" + "я" * (1024 - len(suffix) - 2)
        with self.assertRaises(Notice):
            await self.app.change(1, j.id, j.version, "edit", body + "!")
        edited = await self.app.change(1, j.id, j.version, "edit", body + suffix)
        self.assertEqual(edited.text, body)
        self.bot.send_photo.return_value = Obj(message_id=16)
        await self.app.publish(1, edited.id, edited.version)
        self.assertEqual(
            self.bot.send_photo.await_args.kwargs["caption"], body + suffix
        )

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

    async def test_scheduled_blog_no_extra_generation_or_forced_emoji(self):
        await self.set_field("author_preset", "live_blog")
        await self.scheduled()
        line = "обсерваторию снова открыли"
        source = Source(
            title="Космос",
            summary="Обсерватория возобновила работу.",
            url="https://example.org/a",
            published=datetime.now(UTC),
        )
        model = AsyncMock(
            side_effect=[
                {"text": line, "evidence": [{"source": 1, "passage": 1}]},
                {"approved": True, "reason": "Проверено."},
            ]
        )
        model.tokens = 100
        self.app.news = Newsroom(None)
        with (
            patch("autopost.newsroom.gateway", return_value=model),
            patch("autopost.newsroom.search", return_value=[source]),
        ):
            job, _ = await self.app.work()
        self.assertEqual((job.status, job.author_preset), ("posted", "live_blog"))
        self.assertEqual(
            [call.args[0] for call in model.await_args_list], ["write", "check"]
        )
        for fn in (self.bot.send_message, self.bot.edit_message_text):
            sent = fn.await_args.kwargs
            self.assertEqual(
                sent["text"], line + "\n\nПодписаться | Поделиться | Источник"
            )
            self.assertEqual(sent["entities"][-1].url, str(source.url))

    async def test_scheduled_shortening_with_numbered_evidence(self):
        await self.set_field("max_chars", 500)
        await self.scheduled()
        story = "Обсерватория открыла новый зал. Вход свободный до конца мая."
        source = Source(
            title="Космос",
            summary=story,
            url="https://example.org/a",
            published=datetime.now(UTC),
        )
        answers = iter(
            [
                {"text": story * 10, "evidence": [{"source": 1, "passage": 1}]},
                {"text": story},
                {"approved": True, "reason": "Условия сохранены."},
            ]
        )
        requests = []

        def respond(request):
            messages = json.loads(request.content)["messages"]
            requests.append(json.loads(messages[1]["content"]))
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(next(answers))}}],
                    "usage": {"total_tokens": 70},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model = Gateway(client, "openrouter", "test", SecretStr("fake"))
            self.app.news = Newsroom(client)
            with (
                patch("autopost.newsroom.gateway", return_value=model),
                patch("autopost.newsroom.search", return_value=[source]) as search,
                self.assertLogs("autopost.newsroom", level="INFO") as logs,
            ):
                job, _ = await self.app.work()
        self.assertIn("repair=shorten", logs.output[0])
        self.assertNotIn(story, logs.output[0])
        self.assertEqual(requests[0]["sources"]["1"]["passages"]["1"], story)
        self.assertEqual(requests[1]["max_chars"], 500)
        self.assertEqual(
            requests[2]["draft"]["evidence"], [{"source": 1, "quote": story}]
        )
        self.assertEqual((job.status, job.text, job.tokens), ("posted", story, 210))
        self.assertEqual(job.urls, [str(source.url)])
        self.bot.send_message.assert_awaited_once()
        search.assert_awaited_once()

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
