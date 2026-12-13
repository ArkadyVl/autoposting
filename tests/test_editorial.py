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
QUOTE = "Банк пересмотрел условия выдачи кредитов."
SOURCE = Source(
    title="Экономика",
    summary=QUOTE,
    published=datetime.now(UTC),
    url="https://example.org/a",
)
DRAFT = {
    "text": QUOTE + " Что изменится для заёмщиков?",
    "evidence": [{"source": 1, "quote": QUOTE}],
}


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

    async def write(self, answers, items=None):
        self.model = AsyncMock(side_effect=answers)
        self.model.tokens = 100
        with (
            patch("autopost.newsroom.gateway", return_value=self.model),
            patch("autopost.newsroom.search", return_value=items or []) as search,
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

    async def test_local_rejections_get_one_rewrite_on_same_sources(self):
        self.c.post_type = "новость"
        self.c.max_chars = 1200
        self.c.image = "article"
        for issue, changes in (
            ("950", {"text": "я" * 951}),
            ("Ссылка", {"text": TEXT + " https://example.org/b"}),
            (
                "Цитата №1",
                {"evidence": [{"source": 1, "quote": "Банк закрыл все отделения."}]},
            ),
            ("Нет источника №2", {"evidence": [{"source": 2, "quote": QUOTE}]}),
            ("evidence.0.source", {"evidence": [{"source": "1", "quote": QUOTE}]}),
        ):
            with self.subTest(issue=issue):
                bad = {**DRAFT, **changes}
                result, urls, *_ = await self.write([bad, DRAFT, OK], [SOURCE])
                self.assertEqual(result.status, "ok")
                self.assertEqual(urls, [str(SOURCE.url)])
                self.search.assert_awaited_once()
                calls = self.model.await_args_list
                self.assertEqual(
                    [a.args[0] for a in calls], ["write", "write", "check"]
                )
                retry = calls[1].args[1]
                self.assertEqual(retry["sources"], calls[0].args[1]["sources"])
                self.assertLess(retry["target_chars"], 950)
                self.assertEqual(retry["revision"]["previous"], bad["text"])
                self.assertIn(issue, retry["revision"]["issues"])
                self.assertEqual(calls[-1].args[1]["draft"], DRAFT)

    async def test_whitespace_changes_retain_original_evidence_without_rewrite(self):
        self.c.post_type = "новость"
        original = QUOTE.replace(" ", "\u00a0", 1).replace(" ", "\n  ", 1)
        item = SOURCE.model_copy(update={"summary": original})
        result, *_ = await self.write([DRAFT, OK], [item])
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.evidence[0].quote, original)
        check = self.model.await_args_list[1].args[1]
        self.assertEqual(check["draft"]["evidence"][0]["quote"], original)

    async def test_analysis_drops_extra_fields_before_review_without_a_retry(self):
        self.c.post_type = "разбор"
        answer = {
            **DRAFT,
            "title": "Служебный заголовок",
            "metadata": {"secret": "private"},
            "evidence": [{**DRAFT["evidence"][0], "url": "https://untrusted.invalid/"}],
        }
        result, urls, *_ = await self.write([answer, OK], [SOURCE])
        self.assertEqual(result.status, "ok")
        self.assertEqual(urls, [str(SOURCE.url)])
        self.assertEqual(result.text, DRAFT["text"])
        calls = self.model.await_args_list
        self.assertEqual([call.args[0] for call in calls], ["write", "check"])
        self.assertEqual(calls[1].args[1]["draft"], DRAFT)
        self.assertNotIn("private", str(calls[1].args[1]))
        self.assertNotIn("untrusted.invalid", str(result))

    async def test_metadata_does_not_spend_the_correction_on_a_bad_quote(self):
        self.c.post_type = "разбор"
        bad = {
            **DRAFT,
            "title": "test",
            "evidence": [{"source": 1, "quote": "Банк закрыл все отделения."}],
        }
        result, *_ = await self.write([bad, {**DRAFT, "title": "test"}, OK], [SOURCE])
        self.assertEqual(result.status, "ok")
        calls = self.model.await_args_list
        self.assertEqual([call.args[0] for call in calls], ["write", "write", "check"])
        self.assertIn("Цитата №1", calls[1].args[1]["revision"]["issues"])
        self.assertEqual(calls[2].args[1]["draft"], DRAFT)

    async def test_column_writer_and_reviewer_have_separate_instructions(self):
        result, *_ = await self.write(
            [{"text": TEXT, "reason": "лишнее"}, {"text": TEXT}, OK]
        )
        self.assertEqual(result.status, "ok")
        first, retry, review = self.model.await_args_list
        self.assertNotIn("criteria", first.args[1])
        self.assertIn("reason", retry.args[1]["revision"]["issues"])
        self.assertIn("criteria", review.args[1])
        self.assertNotIn("revision", review.args[1])

    async def test_only_repeat_bad_verdict(self):
        result, *_ = await self.write([{"text": TEXT}, {"approved": "true"}, OK])
        self.assertEqual(result.status, "ok")
        calls = self.model.await_args_list
        self.assertEqual(
            [c.args[0] for c in calls], ["column", "column_check", "column_check"]
        )
        self.assertEqual(calls[1].args[1]["draft"], calls[2].args[1]["draft"])
        self.assertIn("approved", calls[2].args[1]["revision"]["issues"])

    async def test_column_memory_request_stays_inside_channel(self):
        result, *_ = await self.write([{"read_post": 999}, {"text": TEXT}, OK])
        self.assertEqual(result.status, "ok")
        retry = self.model.await_args_list[1].args[1]
        self.assertIn("read_post", retry["revision"]["issues"])
        self.assertIsNone(retry["full_post"])
        self.assertNotIn(self.old.text, str(retry))

    async def test_correction_is_not_a_loop(self):
        self.c.post_type = "новость"
        result, urls, *_ = await self.write(
            [{**DRAFT, "text": TEXT + " www.example.org"}, {"text": TEXT}], [SOURCE]
        )
        self.assertEqual(result.status, "error")
        self.assertIn("нет поля evidence", result.reason)
        self.assertEqual(result.reason.count("Автор"), 1)
        self.assertFalse(result.text or urls)
        self.assertEqual(self.model.await_count, 2)

    async def test_diagnostics_and_single_shared_retry(self):
        result, *_ = await self.write(
            [{"text": "мало"}, {"text": TEXT}, {"approved": "secret", "reason": "ok"}]
        )
        self.assertEqual(result.status, "error")
        self.assertEqual(self.model.await_count, 3)
        self.assertIn("Редактор колонки", result.reason)
        self.assertIn("approved", result.reason)
        self.assertNotIn("secret", result.reason)
        result, *_ = await self.write([{"text": TEXT, "secret": "secret"}] * 2)
        self.assertEqual(result.status, "error")
        self.assertIn("Автор колонки", result.reason)
        self.assertNotIn("secret", result.reason)
        self.assertNotIn("secret", str(self.model.await_args_list[1].args[1]))

    async def test_no_retry_for_service_failures_or_skip(self):
        for answer in (
            RuntimeError("API модели вернул HTTP 401"),
            TimeoutError(),
            {"skip": True},
        ):
            result, *_ = await self.write([answer])
            self.assertIn(result.status, {"error", "no_content"})
            self.model.assert_awaited_once()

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
