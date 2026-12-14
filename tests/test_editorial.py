import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from autopost.contracts import Request, Source
from autopost.core import TYPES, genre_guide
from autopost.feeds import rank
from autopost.memory import Memory, summarize
from autopost.newsroom import Newsroom
from autopost.presets import blog_rhythm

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
            author_preset="standard",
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

    def test_genre_guides_cover_all_types_without_filling_the_limit(self):
        for kind in TYPES:
            with self.subTest(kind=kind):
                req = Request(topic="Экономика", post_type=kind, max_chars=200)
                self.assertLess(genre_guide(req)["target_chars"], req.max_chars)
                self.assertTrue(genre_guide(req, review=True)["genre_check"])
        self.assertLess(TYPES["юмор"]["chars"], TYPES["разбор"]["chars"])

    async def test_humour_revision_keeps_evidence_and_requires_a_turn(self):
        self.c.post_type = "юмор"
        issue = "Пересказ. Обыграй формулировку банка в последней реплике."
        joke = {**DRAFT, "text": QUOTE + "\n\nА можно я тоже пересмотрю? 🙃"}
        result, urls, *_ = await self.write(
            [DRAFT, {"approved": False, "reason": issue}, joke, OK], [SOURCE]
        )
        self.assertEqual(
            (result.status, result.text, result.genre), ("ok", joke["text"], "юмор")
        )
        self.assertEqual(urls, [str(SOURCE.url)])
        self.search.assert_awaited_once()
        writer, review, retry, final = [a.args[1] for a in self.model.await_args_list]
        self.assertEqual(writer["target_chars"], TYPES["юмор"]["chars"])
        self.assertEqual(
            writer["rhythm"]["examples"], blog_rhythm("юмор", 900)["examples"]
        )
        self.assertNotIn("rhythm", review)
        self.assertNotIn("genre_check", writer)
        self.assertEqual(review["genre_check"], TYPES["юмор"]["check"])
        self.assertEqual(retry["revision"]["issues"], issue)
        self.assertEqual(retry["genre"], writer["genre"])
        self.assertEqual(final["draft"], joke)

    async def test_humour_example_cannot_be_published_as_a_draft(self):
        self.c.post_type = "юмор"
        copied = {**DRAFT, "text": blog_rhythm("юмор", 900)["examples"][0]}
        result, *_ = await self.write([copied, copied], [SOURCE])
        self.assertEqual(result.status, "needs_review")
        self.assertIn("образец", result.reason)
        self.assertEqual(
            [a.args[0] for a in self.model.await_args_list], ["write", "write"]
        )

    async def test_blog_short_news_still_needs_evidence_and_review(self):
        self.c.post_type = "новость"
        draft = {
            "text": "банк поменял условия кредитов",
            "evidence": [{"source": 1, "passage": 1}],
        }
        result, *_ = await self.write([draft, draft], [SOURCE])
        self.assertEqual(result.status, "error")
        standard = self.model.await_args_list[0].args[1]
        self.assertEqual(standard["target_chars"], TYPES["новость"]["chars"])
        self.assertNotIn("rhythm", standard)
        self.c.author_preset = "live_blog"
        bad = {**draft, "evidence": [{"source": 1, "passage": 98}]}
        result, urls, *_ = await self.write([bad, draft, OK], [SOURCE])
        self.assertEqual(
            (result.status, result.text, urls), ("ok", draft["text"], [str(SOURCE.url)])
        )
        first, retry, review = [call.args[1] for call in self.model.await_args_list]
        self.assertEqual(first["min_chars"], 12)
        self.assertNotIn("target_chars", first)
        self.assertNotIn("target_words", first)
        self.assertIn("Живой блог", first["request"]["style"])
        self.assertNotIn("Поставь один или два эмодзи", first["request"]["style"])
        self.assertEqual(first["rhythm"], retry["rhythm"])
        self.assertEqual(review["draft"]["evidence"][0]["quote"], QUOTE)
        self.assertNotIn("rhythm", review)
        self.assertEqual(review["author_preset"], "live_blog")

    async def test_blog_fallback_uses_own_voice_memory_and_column_rules(self):
        self.c.author_preset = "live_blog"
        self.c.post_type = "разбор"
        self.c.fallback = "мнение"
        self.c.sample = "Пример владельца"
        self.c.profanity = "без мата"
        line = "я бы лучше взял выходной"
        result, urls, *_ = await self.write([{"read_post": 32}, {"text": line}, OK])
        self.assertEqual((result.status, result.text, urls), ("ok", line, []))
        first, expanded, review = [call.args[1] for call in self.model.await_args_list]
        self.assertEqual(first["request"]["post_type"], "мнение")
        self.assertEqual(result.genre, "мнение")
        self.assertEqual(review["genre_check"], TYPES["мнение"]["check"])
        self.assertEqual(
            first["rhythm"]["examples"], blog_rhythm("мнение", 900)["examples"]
        )
        self.assertEqual(first["genre"], review["genre"])
        self.assertEqual(first["style_example"], self.c.sample)
        self.assertEqual(first["profanity"], self.c.profanity)
        self.assertEqual(expanded["full_post"]["text"], self.old.text)
        self.assertEqual(expanded["rhythm"], first["rhythm"])
        result, *_ = await self.write([{"text": "я бы взял 2 выходных"}] * 2)
        self.assertEqual(result.status, "needs_review")
        self.assertIn("цифры", result.reason)

    async def test_blog_rejects_an_example_or_incomplete_line(self):
        self.c.author_preset = "live_blog"
        example = blog_rhythm("мнение", 900)["examples"][0]
        for text in ("ну и ну", example.upper() + "!"):
            result, *_ = await self.write([{"text": text}, {"text": TEXT}, OK])
            self.assertEqual((result.status, result.text), ("ok", TEXT))
            self.assertEqual(
                [call.args[0] for call in self.model.await_args_list],
                ["column", "column", "column_check"],
            )

    async def test_blog_shortening_preserves_the_preset_and_review(self):
        self.c.author_preset = "live_blog"
        self.c.post_type = "разбор"
        line = "банк поменял условия кредитов"
        result, *_ = await self.write(
            [{**DRAFT, "text": "я" * 901}, {"text": line}, OK], [SOURCE]
        )
        self.assertEqual((result.status, result.text), ("ok", line))
        _, short, review = self.model.await_args_list
        self.assertEqual(short.args[1]["author_preset"], "live_blog")
        self.assertEqual(review.args[1]["draft"]["evidence"], DRAFT["evidence"])

    def test_blog_covers_all_genres_and_respects_the_cap(self):
        for genre in TYPES:
            with self.subTest(genre=genre):
                rhythm = blog_rhythm(genre, 200)
                self.assertLessEqual(rhythm["usually_under"], 200)
                self.assertTrue(rhythm["examples"])
        self.assertGreater(
            blog_rhythm("разбор", 900)["usually_under"],
            blog_rhythm("новость", 900)["usually_under"],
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

    async def test_passage_id_selects_exact_source_and_reaches_review(self):
        self.c.post_type = "новость"
        title = "Банк поменял условия кредитования"
        second = Source.model_validate(
            {**SOURCE.model_dump(), "url": "https://example.org/b", "title": title}
        )
        draft = {**DRAFT, "evidence": [{"source": 2, "passage": 1}]}
        result, urls, *_ = await self.write([draft, OK], [SOURCE, second])
        self.assertEqual(result.status, "ok")
        self.assertEqual(urls, [str(second.url)])
        author, review = self.model.await_args_list
        self.assertEqual(author.args[1]["sources"][2]["passages"][1], QUOTE)
        self.assertEqual(
            review.args[1]["draft"]["evidence"], [{"source": 2, "quote": QUOTE}]
        )
        self.assertEqual(list(review.args[1]["sources"]), [2])
        self.assertEqual(review.args[1]["sources"][2]["summary"], QUOTE)
        self.assertNotIn("passages", review.args[1]["sources"][2])

    async def test_bad_passage_never_reaches_reviewer(self):
        self.c.post_type = "новость"
        for item in (
            {"passage": 0},
            {"passage": 5},
            {"passage": True},
            {"passage": 1, "source": 2},
            {"passage": 1, "quote": "Выдуманный факт."},
        ):
            with self.subTest(item=item):
                bad = {**DRAFT, "evidence": [{"source": 1, **item}]}
                result, urls, *_ = await self.write([bad, bad], [SOURCE])
                self.assertEqual(result.status, "error")
                self.assertFalse(result.text or urls)
                self.assertEqual(
                    [a.args[0] for a in self.model.await_args_list], ["write", "write"]
                )

    async def test_shorten_only_body_then_verify_again(self):
        self.c.post_type = "новость"
        self.c.max_chars = 1200
        self.c.image = "article"
        long = {**DRAFT, "text": "я" * 951}
        result, urls, *_ = await self.write(
            [long, {"text": DRAFT["text"]}, OK], [SOURCE]
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(urls, [str(SOURCE.url)])
        self.search.assert_awaited_once()
        calls = self.model.await_args_list
        self.assertEqual([c.args[0] for c in calls], ["write", "shorten", "check"])
        payload = calls[1].args[1]
        self.assertNotIn("memory", payload)
        self.assertNotIn("sources", payload)
        self.assertEqual(payload["evidence"], [QUOTE])
        self.assertEqual(payload["max_chars"], 950)
        self.assertLessEqual(payload["target_chars"], calls[0].args[1]["target_chars"])
        self.assertEqual(payload["genre"], calls[0].args[1]["genre"])
        self.assertEqual(calls[-1].args[1]["draft"], DRAFT)

    async def test_shorten_cannot_bypass_review(self):
        self.c.post_type = "новость"
        long = {**DRAFT, "text": "я" * 901}
        result, *_ = await self.write(
            [long, {"text": TEXT}, {"approved": False, "reason": "Потеряна оговорка"}],
            [SOURCE],
        )
        self.assertEqual(result.status, "needs_review")
        self.assertIn("Потеряна оговорка", result.reason)
        self.assertEqual(self.model.await_count, 3)
        for retry in (
            {"text": "я" * 930},
            {"text": TEXT + " https://example.com"},
            TimeoutError(),
        ):
            result, urls, *_ = await self.write([long, retry], [SOURCE])
            self.assertEqual(result.status, "needs_review")
            self.assertTrue(result.text)
            self.assertNotIn("https:", result.text)
            self.assertEqual(urls, [str(SOURCE.url)])
            self.assertEqual(self.model.await_count, 2)

    async def test_shortened_column_still_obeys_no_numbers(self):
        result, *_ = await self.write([{"text": "я" * 901}, {"text": "80% " + TEXT}])
        self.assertEqual(result.status, "needs_review")
        self.assertIn("цифры", result.reason)
        self.assertEqual(self.model.await_count, 2)

    async def test_repeated_opening_triggers_targeted_rewrite(self):
        start = "Каждый раз у кассы я думаю о том, "
        self.old.text = start + "почему не взял пакет из дома."
        result, *_ = await self.write(
            [
                {"text": start + "что важнее для моих знакомых покупателей."},
                {"text": TEXT},
                OK,
            ]
        )
        self.assertEqual(result.status, "ok")
        self.assertIn(
            "Начало повторяет",
            self.model.await_args_list[1].args[1]["revision"]["issues"],
        )

    async def test_remove_filler_before_limit_and_before_review(self):
        self.c.post_type = "новость"
        self.c.max_chars = 200
        body = (
            QUOTE
            + " Важная для меня деталь — какие условия останутся у тех, кто уже подписал договор. Я бы сначала проверил свой экземпляр и только потом стал считать переплату."
        )
        for raw in (
            body.replace(" ", "  "),
            body + "\n\nА что думаете вы?",
            "Важно отметить, что " + body[0].lower() + body[1:],
        ):
            self.assertGreater(len(raw), 200)
            result, *_ = await self.write([{**DRAFT, "text": raw}, OK], [SOURCE])
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.text, body)
            self.assertEqual(self.model.await_count, 2)
            self.assertEqual(
                self.model.await_args_list[-1].args[1]["draft"]["text"], body
            )

    async def test_local_rejections_get_one_rewrite_on_same_sources(self):
        self.c.post_type = "новость"
        self.c.max_chars = 1200
        self.c.image = "article"
        for issue, changes in (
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
