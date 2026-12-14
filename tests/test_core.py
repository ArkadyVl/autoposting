import json
import unittest
from datetime import UTC, datetime, timedelta
from typing import get_args
from unittest.mock import AsyncMock

import httpx
from pydantic import SecretStr

from autopost.contracts import Kind, Request, Source
from autopost.core import TYPES, generate
from autopost.feeds import rank
from autopost.llm import Gateway

NOW = datetime(2026, 12, 13, tzinfo=UTC)
QUOTE = "Обсерватория открыла новый зал."
SOURCE = Source(
    title="Космос", summary=QUOTE, url="https://example.org/a", published=NOW
)
REQ = Request(topic="космос")
DRAFT = {
    "text": "Обсерватория открыла новый зал. Что там внутри?",
    "evidence": [{"source": 1, "quote": QUOTE}],
}
OK = {"approved": True, "reason": "Проверено"}


class Pipeline(unittest.IsolatedAsyncioTestCase):
    async def test_author_genres_require_position_before_search(self):
        finder, writer = AsyncMock(), AsyncMock()
        for genre in ("мнение", "контраргумент"):
            result = await generate(
                Request(topic="космос", post_type=genre, position="  "),
                None,
                writer,
                finder=finder,
            )
            self.assertEqual(result.status, "no_content")
        finder.assert_not_awaited()
        writer.assert_not_awaited()

    async def run_case(self, req=REQ, draft=DRAFT, review=OK):
        return await generate(
            req,
            None,
            AsyncMock(side_effect=[draft, review]),
            finder=AsyncMock(return_value=[SOURCE]),
            now=NOW,
        )

    async def test_success(self):
        self.assertEqual(set(TYPES), set(get_args(Kind)))
        result = await self.run_case()
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.sources[result.evidence[0].source - 1], SOURCE)

    async def test_analysis_ignores_metadata_without_using_it_as_content(self):
        draft = {**DRAFT, "title": "Служебное поле", "skip": False}
        result = await self.run_case(
            Request(topic="космос", post_type="разбор"), draft=draft
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, DRAFT["text"])
        self.assertEqual(result.evidence[0].model_dump(), DRAFT["evidence"][0])

    async def test_metadata_cannot_override_validation_or_control_signals(self):
        for conflict in (
            {"skip": True},
            {"read_post": 10},
            {"approved": False},
            {"refusal": "test"},
            {"status": "error"},
            {"error": "test"},
            {"evidence": [{"source": "1", "quote": QUOTE, "url": "test"}]},
            {"evidence": [{"source": 1, "summary": QUOTE}]},
            {"text": "Коротко"},
        ):
            with self.subTest(conflict=conflict):
                result = await self.run_case(
                    draft={**DRAFT, "title": "test", **conflict}
                )
                self.assertEqual(result.status, "error")
                self.assertFalse(result.text)
        result = await self.run_case(
            draft={
                **DRAFT,
                "title": "test",
                "evidence": [
                    {
                        "source": 1,
                        "quote": "Такого в статье не было",
                        "url": str(SOURCE.url),
                    }
                ],
            }
        )
        self.assertEqual(result.status, "needs_review")
        self.assertFalse(result.text)

    async def test_bad_evidence(self):
        for evidence in [
            {"source": 2, "quote": QUOTE},
            {"source": 1, "quote": "Это выдуманная фраза"},
        ]:
            self.assertEqual(
                (await self.run_case(draft={**DRAFT, "evidence": [evidence]})).status,
                "needs_review",
            )

    async def test_digest(self):
        self.assertEqual(
            (await self.run_case(Request(topic="космос", post_type="дайджест"))).status,
            "needs_review",
        )

    async def test_review(self):
        self.assertEqual(
            (
                await self.run_case(review={"approved": False, "reason": "Ошибка"})
            ).status,
            "needs_review",
        )
        self.assertEqual(
            (
                await self.run_case(review={"approved": "true", "reason": "Ошибка"})
            ).status,
            "error",
        )

    async def test_repeat(self):
        self.assertEqual(
            (
                await self.run_case(Request(topic="космос", history=[DRAFT["text"]]))
            ).status,
            "no_content",
        )

    async def test_empty(self):
        model = AsyncMock()
        result = await generate(REQ, None, model, finder=AsyncMock(return_value=[]))
        model.assert_not_called()
        self.assertEqual(result.status, "no_content")
        self.assertEqual(
            (await self.run_case(draft={"skip": True})).status, "no_content"
        )

    def test_dates(self):
        items = [
            SOURCE.model_copy(update={"published": NOW + timedelta(hours=h)})
            for h in (-37, 1)
        ]
        self.assertFalse(rank(items, REQ, NOW))
        self.assertFalse(
            rank([SOURCE], Request(topic="космос", used_urls=[str(SOURCE.url)]), NOW)
        )
        self.assertFalse(rank([SOURCE], Request(topic="погода"), NOW))
        self.assertEqual(rank([SOURCE, SOURCE], REQ, NOW), [SOURCE])

    async def test_transport(self):
        replies = iter([DRAFT, OK])

        def handle(r):
            if r.url.host != "api.groq.com":
                self.assertNotIn("Authorization", r.headers)
                return httpx.Response(
                    200,
                    text=f"<rss><channel><item><title>Космос</title><link>https://example.org/a</link><description>{QUOTE}</description><pubDate>Sun, 13 Dec 2026 00:00:00 GMT</pubDate></item></channel></rss>",
                )
            self.assertEqual(r.headers["authorization"], "Bearer fake")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(next(replies))}}],
                    "usage": {"total_tokens": 10},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
            gateway = Gateway(c, "groq", "test", SecretStr("fake"))
            self.assertEqual((await generate(REQ, c, gateway, now=NOW)).status, "ok")
            self.assertEqual(gateway.tokens, 20)

    async def test_failure(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(401, text="secret"))
        ) as c:
            model = Gateway(c, "groq", "test", SecretStr("fake"))
            result = await generate(
                REQ, c, model, finder=AsyncMock(return_value=[SOURCE])
            )
            self.assertEqual(result.status, "error")
            self.assertNotIn("secret", result.reason)
            self.assertEqual((await generate(REQ, c, model)).status, "error")

    async def test_validation_stage(self):
        result = await self.run_case(
            draft={**DRAFT, "evidence": [{"source": "1", "quote": QUOTE}]}
        )
        self.assertIn("Автор — evidence.0.source", result.reason)
        result = await self.run_case(review={"approved": "secret", "reason": "ok"})
        self.assertIn("Редактор — approved", result.reason)
        self.assertNotIn("secret", result.reason)

    def test_api_formats(self):
        from autopost.llm import parse_response

        def wrap(content, finish="stop"):
            return {
                "choices": [{"finish_reason": finish, "message": {"content": content}}]
            }

        self.assertEqual(
            parse_response(wrap('```json\n{"skip":true}\n```')), {"skip": True}
        )
        for payload, reason in [
            (wrap(None), "content"),
            (wrap("{", "length"), "length"),
            (wrap("oops"), "JSON"),
            ({}, "choices"),
        ]:
            with self.assertRaisesRegex(RuntimeError, reason):
                parse_response(payload)
