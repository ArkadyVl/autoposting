"""Simulate Telegram updates through the actual aiogram Dispatcher."""

import asyncio
import os
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageText,
    SendMessage,
    SendPhoto,
)
from aiogram.types import Update
from sqlalchemy import event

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
        self.channel_edits = []
        self.deleted = []
        self.last_id = 100

        async def fake(bot, method, **kwargs):
            if isinstance(method, EditMessageText) and method.chat_id < 0:
                self.channel_edits.append(method)
                return True
            if isinstance(method, DeleteMessage):
                self.deleted.append(method.message_id)
            if isinstance(method, (SendMessage, SendPhoto)):
                self.last_id += 1
            if isinstance(method, (SendMessage, EditMessageText, SendPhoto)):
                self.sent.append(method)

                return SimpleNamespace(message_id=self.last_id)
            return True

        self.bot.session = AsyncMock(side_effect=fake)
        self.app = Desk(self.store, self.bot, Newsroom(None), {100}, combined=True)
        self.dp = Dispatcher()
        self.dp.include_router(router(self.app))
        self.cid = (await self.store.connect(100, -1001111111111, "Редакция")).id

    async def feed(self, text=None, callback=None, uid=100, *, views=1):
        user = {"id": uid, "is_bot": False, "first_name": "Demo"}
        msg = {
            "message_id": self.last_id if callback else 900 + len(self.sent),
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
        self.assertEqual(len(self.sent), count + views)
        return self.sent[-1] if views else None

    async def test_warm_navigation_reads_only_current_overview(self):
        await self.feed("/start")
        await self.store.configure(100, self.cid, "topic", "Свежие настройки")
        await self.store.enqueue(100, self.cid)
        statements = []

        @event.listens_for(self.store.engine.sync_engine, "before_cursor_execute")
        def collect(conn, cursor, statement, params, context, many):
            statements.append(statement)

        with (
            patch.dict(os.environ, PROFILE_UI="1"),
            self.assertLogs("autopost.ui", level="INFO") as logs,
        ):
            view = await self.feed(callback=f"channel:{self.cid}")
        self.assertIn("Свежие настройки", view.text)
        self.assertIn("В очереди", view.reply_markup.inline_keyboard[0][0].text)
        self.assertEqual(len(statements), 1)
        self.assertNotIn("jobs.text", statements[0])
        for stage in ("ack=", "route=", "panel=", "display=", "total="):
            self.assertIn(stage, logs.output[0])
        self.assertNotIn("Свежие настройки", logs.output[0])

    async def test_delayed_ack_does_not_block_edit(self):
        await self.feed("/start")
        original = self.bot.session.side_effect
        edit_started = asyncio.Event()

        async def delayed(bot, method, **kwargs):
            if isinstance(method, AnswerCallbackQuery):
                await asyncio.wait_for(edit_started.wait(), 1)
                self.assertTrue(edit_started.is_set())
            elif isinstance(method, EditMessageText):
                edit_started.set()
            return await original(bot, method, **kwargs)

        self.bot.session.side_effect = delayed
        async with asyncio.timeout(1):
            await self.feed(callback=f"channel:{self.cid}")

    async def test_panels_survive_restart_and_separate_process_mode(self):
        from autopost.screen import LocalPanels, exclusive, present

        await self.feed("/start")
        await self.feed(callback=f"field:{self.cid}:topic")
        self.app.panel = exclusive
        await present(self.app, 100, ("Готово", None), notification=22)
        self.app.panel = LocalPanels()
        result = await self.feed("Финансы")
        self.assertIsInstance(result, EditMessageText)
        self.assertEqual(
            result.reply_markup.inline_keyboard[-1][0].callback_data, "job:22"
        )

    async def test_concurrent_panels_serialize_per_owner(self):
        from autopost.screen import present

        await asyncio.gather(
            *(present(self.app, 100, (str(i), None)) for i in range(5))
        )
        self.assertEqual(sum(isinstance(m, SendMessage) for m in self.sent), 1)
        self.assertEqual(sum(isinstance(m, EditMessageText) for m in self.sent), 4)

    async def test_home_pages_are_owner_scoped(self):
        for i in range(9):
            await self.store.connect(100, -1002000000000 - i, f"Канал {i}")
        await self.store.connect(101, -1003000000000, "Чужой")
        page = await self.feed(callback="home:1")
        labels = [b.text for row in page.reply_markup.inline_keyboard for b in row]
        self.assertTrue(any("Канал 8" in label for label in labels))
        self.assertFalse(any("Чужой" in label for label in labels))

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

    async def test_mix_settings_and_published_genre_correction(self):
        def find(screen, title):
            return next(
                b.callback_data
                for row in screen.reply_markup.inline_keyboard
                for b in row
                if title in b.text
            )

        await self.store.configure(100, self.cid, "topic", "Космос")
        await self.feed("/start")
        types = await self.feed(callback=f"field:{self.cid}:post_type")
        view = await self.feed(callback=find(types, "Пропорции микса"))
        self.assertIn("мнение 45%", view.text)
        invalid = await self.feed("юмор 99")
        self.assertIn("100%", invalid.text)
        types = await self.feed("юмор 70%\nновость 30%")
        self.assertIn("юмор 70%", types.text)
        await self.feed(callback=find(types, "Микс"))
        j = await self.store.enqueue(100, self.cid)
        self.assertEqual(j.genre, "юмор")
        await self.store.transition(j, "posted", text="Новое открытие")
        history = await self.feed(callback=f"history:{self.cid}")
        card = await self.feed(callback=find(history, "Юмор"))
        genres = await self.feed(callback=find(card, "Уточнить жанр"))
        await self.feed(callback=find(genres, "Новость"))
        stats = await self.feed(callback=f"stats:{self.cid}")
        self.assertIn("Новость · 1 · 100.0% · 30%", stats.text)
        self.assertIn("«юмор»", stats.text)
        self.assertFalse(self.channel_edits)
        await self.feed(callback=find(stats, "Пропорции микса"))
        await self.feed("-")
        self.assertEqual((await self.store.channel(100, self.cid)).mix_weights, {})

    async def test_position_is_separate_from_voice_and_can_be_cleared(self):
        other = await self.store.connect(100, -1002222222222, "Другой канал")
        await self.store.configure(100, self.cid, "topic", "Банки")
        await self.store.configure(100, self.cid, "voice", "Скептик")
        await self.store.configure(100, self.cid, "post_type", "мнение")
        await self.feed("/start")
        view = await self.feed(callback=f"channel:{self.cid}")
        button = view.reply_markup.inline_keyboard[0][0]
        self.assertIn("Задать позицию", button.text)
        prompt = await self.feed(callback=button.callback_data)
        self.assertIn("Что ты думаешь", prompt.text)
        stance = "Я сравниваю кредиты по переплате."
        ready = await self.feed(stance)
        self.assertIn("Создать черновик", ready.reply_markup.inline_keyboard[0][0].text)
        self.assertEqual((await self.store.channel(100, other.id)).position, "")
        author = await self.feed(callback=f"author:{self.cid}")
        self.assertIn(stance, author.text)
        await self.feed(callback=f"field:{self.cid}:position")
        await self.feed("-")
        channel = await self.store.channel(100, self.cid)
        self.assertEqual(
            (channel.position, channel.voice, channel.post_type),
            ("", "Скептик", "мнение"),
        )

    async def test_author_preset_is_reversible_and_channel_scoped(self):
        other = await self.store.connect(100, -1002222222222, "Другой канал")
        settings = {
            "voice": "скептик",
            "style": "спокойно",
            "sample": "Пример моей интонации",
            "notes": "Мои заметки",
            "profanity": "без мата",
            "post_type": "разбор",
        }
        for field, value in settings.items():
            await self.store.configure(100, self.cid, field, value)
        await self.feed("/start")
        author = await self.feed(callback=f"author:{self.cid}")
        self.assertIn("Сет — Обычный", author.text)
        button = author.reply_markup.inline_keyboard[0][0]
        self.assertIn("Готовые сеты", button.text)
        screen = await self.feed(callback=button.callback_data)
        choices, back = screen.reply_markup.inline_keyboard
        self.assertIn("✅ Обычный", choices[0].text)
        self.assertIn("Живой блог", choices[1].text)
        self.assertEqual(back[0].callback_data, f"author:{self.cid}")
        screen = await self.feed(callback=choices[1].callback_data)
        self.assertIsInstance(screen, EditMessageText)
        self.assertIn("Сет — Живой блог", screen.text)
        current = await self.store.channel(100, self.cid)
        self.assertEqual(current.author_preset, "live_blog")
        self.assertEqual(
            (await self.store.channel(100, other.id)).author_preset, "standard"
        )
        screen = await self.feed(callback=button.callback_data)
        self.assertIn("✅ Живой блог", screen.reply_markup.inline_keyboard[0][1].text)
        await self.feed(callback=choices[1].callback_data)
        self.assertEqual(
            (await self.store.channel(100, self.cid)).revision, current.revision
        )
        screen = await self.feed(callback=choices[0].callback_data)
        self.assertIn("Сет — Обычный", screen.text)
        current = await self.store.channel(100, self.cid)
        self.assertEqual(current.author_preset, "standard")
        self.assertEqual({key: getattr(current, key) for key in settings}, settings)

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

    async def test_history_explains_prior_rejections(self):
        await self.store.configure(100, self.cid, "topic", "Экономика")
        for status, reason in [
            ("skipped", "Источник или выдержка не найдены"),
            ("failed", "Колонка — неверный формат ответа"),
            ("skipped", "Лимит длины или посторонняя ссылка"),
            ("failed", "Текст слишком длинный. Сократи с 971 до 950 знаков."),
        ]:
            await self.store.enqueue(100, self.cid)
            queued, _ = await self.store.claim({100})
            await self.store.transition(queued, status, reason=reason)
        history = await self.feed(callback=f"history:{self.cid}")
        buttons = [row[0] for row in history.reply_markup.inline_keyboard[1:-1]]
        for button, label in zip(
            buttons,
            [
                "Превышена длина",
                "Длина или ссылка",
                "Формат колонки",
                "Источник или цитата",
            ],
            strict=True,
        ):
            self.assertIn(label, button.text)
        details = await self.feed(callback=buttons[0].callback_data)
        self.assertIn("971", details.text)
        self.assertIn("950", details.text)

    async def test_publish_from_inline_button(self):
        await self.store.configure(100, self.cid, "topic", "Физика")
        await self.store.enqueue(100, self.cid)
        queued, _ = await self.store.claim({100})
        job = await self.store.transition(
            queued,
            "draft",
            text="Первый тестовый выпуск",
            username="redaction",
            urls=["https://example.org/a", "https://example.org/b"],
        )
        preview = await self.feed(callback=f"job:{job.id}")
        self.assertIn("Первый тестовый выпуск", preview.text)
        self.assertFalse(
            any(b.url for row in preview.reply_markup.inline_keyboard for b in row)
        )
        self.assertIn("https://example.org/b", [e.url for e in preview.entities])
        self.assertEqual(preview.entities[-1].url, "https://example.org/a")
        self.assertTrue(preview.text.endswith("Подписаться | Поделиться | Источник"))
        check = await self.feed(
            callback=preview.reply_markup.inline_keyboard[0][0].callback_data
        )
        self.assertIn("Опубликовать", check.text)
        self.assertEqual(check.entities[-1].url, "https://example.org/a")
        self.assertNotIn("https://example.org/b", [e.url for e in check.entities])
        button = check.reply_markup.inline_keyboard[0][0].callback_data

        with (
            patch.object(self.app, "rights", new=AsyncMock()) as rights,
            patch.object(self.app, "username", new=AsyncMock(return_value="redaction")),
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
            kwargs = send.await_args.kwargs
            self.assertNotIn("reply_markup", kwargs)
            self.assertTrue(check.text.endswith(kwargs["text"]))
            self.assertEqual(len(self.channel_edits), 1)
            self.assertEqual(self.channel_edits[0].message_id, 7)
            self.assertEqual(self.channel_edits[0].text, kwargs["text"])
            self.assertEqual(
                self.channel_edits[0].entities[-1].url, "https://example.org/a"
            )
            rights.assert_awaited_once_with(100, -1001111111111)

    async def test_single_panel_and_deferred_notification(self):
        from autopost.screen import present

        await self.feed("/start")
        await self.feed(callback=f"field:{self.cid}:topic")
        await present(self.app, 100, ("Готово", None), notification=44)
        self.assertEqual(len(self.sent), 2)
        invalid = await self.feed("А")
        self.assertIn("длину", invalid.text)
        self.assertIn(902, self.deleted)
        result = await self.feed("Экономика")
        self.assertIn(903, self.deleted)
        self.assertTrue(
            all(
                isinstance(m, EditMessageText) and m.message_id == 101
                for m in self.sent[1:]
            )
        )
        self.assertNotIn("Введи новое значение", result.text)
        self.assertEqual(
            result.reply_markup.inline_keyboard[-1][0].callback_data, "job:44"
        )
        await present(self.app, 100, ("Выпуск", None), notification=45)
        self.assertIn(101, self.deleted)
        self.assertEqual(self.last_id, 102)

    async def test_cover_cleanup_and_feedback(self):
        await self.feed("/start")
        await self.store.configure(100, self.cid, "topic", "Физика")
        j = await self.store.enqueue(100, self.cid)
        j = await self.store.transition(
            j,
            "draft",
            text="Текст",
            photo="file-id",
            username="redaction",
            urls=["https://example.org/a"],
        )
        await self.feed(callback=f"cover:{j.id}")
        self.assertIsInstance(self.sent[-1], SendPhoto)
        self.assertTrue(
            self.sent[-1].caption.endswith("Подписаться | Поделиться | Источник")
        )
        self.assertEqual(
            self.sent[-1].caption_entities[-1].url, "https://example.org/a"
        )
        self.assertIn(101, self.deleted)
        await self.feed(callback=f"job:{j.id}")
        self.assertIn(102, self.deleted)
        await self.feed(callback=f"dislike:{j.id}")
        await self.feed(callback=f"vote:{j.id}:8")
        view = await self.feed("Хочу больше примеров из быта")
        self.assertIn("другое", view.text)
        self.assertIn(905, self.deleted)
        stats = await self.feed(callback=f"stats:{self.cid}")
        self.assertIn("Другое — 1", stats.text)

    async def test_window_editor(self):
        await self.feed("/start")
        await self.store.configure(100, self.cid, "topic", "Физика")
        await self.feed(callback=f"field:{self.cid}:zone")
        await self.feed("Europe/Moscow")
        await self.feed(callback=f"field:{self.cid}:windows")
        await self.feed("08:00-10:00 мнение\n19:00-20:30 микс")
        view = await self.feed(callback=f"schedule:{self.cid}")
        self.assertIn("Europe/Moscow", view.text)
        self.assertIn("19:00-20:30 микс", view.text)
        self.assertIn("По окнам", view.text)

    async def test_lost_edit_reply_retries_only_the_same_menu(self):
        await self.store.configure(100, self.cid, "topic", "Роботы")
        await self.feed("/start")
        method = EditMessageText(text="x")
        with (
            patch.object(self.store, "enqueue", wraps=self.store.enqueue) as enqueue,
            patch.object(
                self.bot,
                "edit_message_text",
                side_effect=[
                    TelegramNetworkError(method, "ClientOSError"),
                    TelegramBadRequest(method, "Bad Request: message is not modified"),
                ],
            ) as edit,
        ):
            await self.feed(callback=f"new:{self.cid}", views=0)
        enqueue.assert_awaited_once()
        self.assertEqual(edit.await_count, 2)
        self.assertEqual(*edit.await_args_list)
        self.assertEqual(edit.await_args.kwargs["message_id"], 101)
        self.assertEqual(self.last_id, 101)
        self.assertNotIn(101, self.deleted)
        screen = await self.feed(callback=f"channel:{self.cid}")
        self.assertIn("В очереди", screen.reply_markup.inline_keyboard[0][0].text)

    async def test_disconnected_menu_preserves_panel_and_pending_notification(self):
        from autopost.screen import exclusive, present

        await self.feed("/start")
        self.app.panel = exclusive
        await self.feed(callback=f"field:{self.cid}:topic")
        await present(self.app, 100, ("Выпуск", None), notification=44)
        with (
            patch.object(
                self.bot,
                "edit_message_text",
                side_effect=TelegramNetworkError(EditMessageText(text="x"), "private"),
            ) as edit,
            self.assertLogs("autopost.screen", level="WARNING") as logs,
        ):
            await self.feed(callback=f"channel:{self.cid}", views=0)
        self.assertEqual(edit.await_count, 2)
        self.assertNotIn("private", str(logs.output))
        screen = await self.feed("/start")
        self.assertIsInstance(screen, EditMessageText)
        self.assertEqual(screen.message_id, 101)
        self.assertEqual(
            screen.reply_markup.inline_keyboard[-1][0].callback_data, "job:44"
        )

    async def test_ambiguous_notification_send_is_not_replayed(self):
        from autopost.screen import present

        await self.feed("/start")
        with (
            patch.object(self.bot, "send_message", side_effect=TimeoutError()) as send,
            self.assertLogs("autopost.screen", level="WARNING"),
        ):
            await present(self.app, 100, ("Выпуск", None), notification=15)
        send.assert_awaited_once()
        self.assertNotIn(101, self.deleted)
        screen = await self.feed("/start")
        self.assertEqual(screen.message_id, 101)
        self.assertEqual(
            screen.reply_markup.inline_keyboard[-1][0].callback_data, "job:15"
        )

    async def test_menu_does_not_retry_rate_limited_edit(self):
        await self.feed("/start")
        with (
            patch.object(
                self.bot,
                "edit_message_text",
                side_effect=TelegramRetryAfter(
                    EditMessageText(text="x"), "wait", retry_after=12
                ),
            ) as edit,
            self.assertLogs("autopost.screen", level="WARNING"),
        ):
            await self.feed(callback="home", views=0)
        edit.assert_awaited_once()

    async def test_menu_missing(self):
        await self.feed("/start")
        with patch.object(
            self.bot,
            "edit_message_text",
            side_effect=TelegramBadRequest(
                method=EditMessageText(text="x"), message="message to edit not found"
            ),
        ):
            await self.feed(callback="home")
        self.assertEqual(self.last_id, 102)
        self.assertIn(101, self.deleted)

    async def test_memory_browser(self):
        from autopost.db import Job

        async with self.store.session.begin() as s:
            for i in range(60):
                s.add(
                    Job(
                        channel=self.cid,
                        status="posted",
                        revision=1,
                        text=f"Статья {i}. " + "слово " * 80,
                        changed=1600000000 + i * 30 * 86400,
                    )
                )
            s.add(
                Job(
                    channel=self.cid,
                    status="rejected",
                    revision=1,
                    text="Не публиковать",
                )
            )
        archive = await self.store.history(self.cid, posted=True)
        self.assertEqual(len(archive), 36)
        history = await self.feed(callback=f"history:{self.cid}")
        older = await self.feed(
            callback=history.reply_markup.inline_keyboard[-2][0].callback_data
        )
        self.assertIn("стр. 2", older.text)
        self.assertNotEqual(
            older.reply_markup.inline_keyboard[1][0].callback_data,
            history.reply_markup.inline_keyboard[1][0].callback_data,
        )
        history = await self.feed(
            callback=older.reply_markup.inline_keyboard[-2][0].callback_data
        )
        self.assertIn("стр. 1", history.text)
        memory = await self.feed(
            callback=history.reply_markup.inline_keyboard[0][0].callback_data
        )
        self.assertIn("Статья 59", memory.text)
        self.assertNotIn("Не публиковать", memory.text)
        full = await self.feed(
            callback=memory.reply_markup.inline_keyboard[0][0].callback_data
        )
        self.assertEqual(full.text, archive[0].text)

    async def test_open_scheduled_channel_without_tzdata(self):
        await self.store.configure(100, self.cid, "topic", "Физика")
        await self.store.configure(100, self.cid, "interval", 6)
        with patch("autopost.schedule.ZoneInfo", side_effect=ZoneInfoNotFoundError):
            home = await self.feed("/start")
            view = await self.feed(
                callback=home.reply_markup.inline_keyboard[0][0].callback_data
            )
            self.assertIn("Редакция", view.text)
            self.assertIn("Следующий запуск", view.text)
            self.assertIn("UTC", view.text)
            self.assertNotIn("⚠️", view.text)
            await self.feed(callback=f"new:{self.cid}")
            job = (await self.store.history(self.cid))[0]
            for callback in (
                f"schedule:{self.cid}",
                f"history:{self.cid}",
                f"job:{job.id}",
            ):
                screen = await self.feed(callback=callback)
                self.assertIn("UTC", screen.text)

    async def test_display_fallback_does_not_move_schedule(self):
        await self.store.configure(100, self.cid, "topic", "Физика")
        await self.store.configure(100, self.cid, "zone", "Europe/Moscow")
        await self.store.configure(100, self.cid, "windows", "08:00-10:00")
        before = await self.store.channel(100, self.cid)
        with patch("autopost.schedule.ZoneInfo", side_effect=ZoneInfoNotFoundError):
            view = await self.feed(callback=f"channel:{self.cid}")
            self.assertIn("UTC", view.text)
            self.assertIn("tzdata", view.text)
            with patch("autopost.db.now", return_value=before.due):
                self.assertIsNone(await self.store.claim({100}))
        after = await self.store.channel(100, self.cid)
        self.assertEqual((after.zone, after.due), (before.zone, before.due))

    async def test_safe_callback_error(self):
        with (
            patch("autopost.menu.channel", side_effect=KeyError("private")),
            self.assertLogs("autopost.ui") as logs,
        ):
            view = await self.feed(callback=f"channel:{self.cid}")
        self.assertIn("channel/KeyError", view.text)
        self.assertNotIn("private", view.text + str(logs.output))
