import json
import unittest

import httpx
from pydantic import SecretStr

from autopost.llm import Gateway, parse_response


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_openrouter_request_and_truncation(self):
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "length", "message": {"content": "private"}}
                    ],
                    "usage": {
                        "prompt_tokens": 797,
                        "completion_tokens": 4096,
                        "completion_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 4893,
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            gateway = Gateway(
                client, "openrouter", "deepseek/deepseek-v4.1-flash", SecretStr("fake")
            )
            with self.assertRaises(RuntimeError) as error:
                await gateway("write", {})
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["max_tokens"], 4096)
            self.assertNotIn("max_completion_tokens", requests[0])
            self.assertEqual(requests[0]["reasoning"], {"effort": "none"})
            self.assertEqual(gateway.generation_options("check")["max_tokens"], 2500)
            self.assertEqual(gateway.tokens, 4893)
            for value in ("length", "вход 797", "выход 4096", "рассуждения 0"):
                self.assertIn(value, str(error.exception))
            self.assertNotIn("private", str(error.exception))

    def test_other_models(self):
        for provider in ("groq", "openai", "openrouter"):
            gateway = Gateway(None, provider, "other", SecretStr("fake"))
            field = (
                "max_tokens" if provider == "openrouter" else "max_completion_tokens"
            )
            self.assertEqual(gateway.generation_options("write"), {field: 2500})

    def test_partial_usage(self):
        with self.assertRaises(RuntimeError) as error:
            parse_response(
                {
                    "choices": [{"finish_reason": "length"}],
                    "usage": {"total_tokens": 3297},
                }
            )
        self.assertIn("length", str(error.exception))
        self.assertNotIn("рассуждения", str(error.exception))
