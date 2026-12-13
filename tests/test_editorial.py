import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from autopost.contracts import Request, Source
from autopost.feeds import rank
from autopost.memory import Memory, summarize
from autopost.newsroom import Newsroom

TEXT = "Я бы сначала посчитал, сколько стоит мой свободный вечер. Только потом стал бы обсуждать скидки."
OK = {"approved": True, "reason": "Проверено"}


class EditorialTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.c = SimpleNamespace(
            topic="Экономика",
            post_type="мнение",
            audience="студенты",
            language="русский",
            style="прямо",
            sample="",
            notes="Я копил на велосипед",
            voice="прагматик",
            profanity="крепко",
            fallback="пропустить",
            hours=24,
            max_chars=900,
            image="none",
        )
        self.old = SimpleNamespace(
            id=32,
            text="Летний отпуск. "
            + "длинная история " * 60
            + "Я считаю, что отдых важнее премии.",
            summary="",
            changed=1,
            status="posted",
            urls=[],
        )

    async def write(self, answers):
        self.model = AsyncMock(side_effect=answers)
        self.model.tokens = 100
        with (
            patch("autopost.newsroom.gateway", return_value=self.model),
            patch("autopost.newsroom.search", return_value=[]) as search,
        ):
            self.search = search
            return await Newsroom(None).write(
                self.c, [self.old], {"owner_feedback": {"скучно": 1}}
            )

    async def test_memory(self):
        result, urls, _, _ = await self.write([{"read_post": 32}, {"text": TEXT}, OK])
        self.assertEqual(result.status, "ok")
        self.assertFalse(urls)
        first = self.model.await_args_list[0].args[1]
        self.assertNotIn(self.old.text, str(first))
        self.assertIn("отдых важнее", first["memory"][0]["summary"])
        self.assertEqual(first["profanity"], "крепко")
        self.assertEqual(first["author_notes"], self.c.notes)
        self.assertEqual(first["preferences"]["owner_feedback"], {"скучно": 1})
        self.assertEqual(
            self.model.await_args_list[1].args[1]["full_post"]["text"], self.old.text
        )
        self.search.assert_not_awaited()

    def test_isolation(self):
        m = Memory([self.old])
        with self.assertRaises(ValueError):
            m.read(98)
        m.read(32)
        with self.assertRaises(ValueError):
            m.read(32)
        self.assertLessEqual(len(summarize(self.old.text)), 185)

    async def test_no_news(self):
        self.c.post_type = "новость"
        result, *_ = await self.write([])
        self.assertEqual(result.status, "no_content")
        self.model.assert_not_awaited()
        self.c.fallback = "контраргумент"
        result, *_ = await self.write([{"text": TEXT}, OK])
        self.assertEqual(result.status, "ok")
        self.assertIn("Резервная", result.reason)
        self.assertEqual(self.model.await_args_list[0].args[0], "column")

    async def test_banlist(self):
        result, *_ = await self.write(
            [{"text": "Но есть нюанс. " + TEXT}, {"text": TEXT}, OK]
        )
        self.assertEqual(result.text, TEXT)
        self.assertIn(
            "штампа", self.model.await_args_list[1].args[1]["revision"]["issues"]
        )

    async def test_invented_stats(self):
        result, *_ = await self.write([{"text": "95% поддержали решение. " + TEXT}] * 2)
        self.assertEqual(result.status, "needs_review")

    def test_rank(self):
        now = datetime.now(UTC)
        source = Source(
            title="Ипотека стала дешевле",
            summary="Банки и кредиты",
            published=now,
            url="https://example.com/a",
        )
        hits = {}
        self.assertEqual(
            rank([source], Request(topic="Современная экономика"), now, hits), [source]
        )
        self.assertEqual(hits["matched"], 1)
        self.assertFalse(
            rank(
                [source],
                Request(topic="Современная экономика", used_urls=[str(source.url)]),
                now,
                hits,
            )
        )
        self.assertEqual(hits["used"], 1)
