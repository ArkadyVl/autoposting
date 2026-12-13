import asyncio
import json
import os
from pathlib import Path

from pydantic import SecretStr

PROMPTS = Path(__file__).with_name("prompts")
URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
}


class Gateway:
    def __init__(self, client, provider, model, key: SecretStr):
        if provider not in URLS or not model or not key.get_secret_value().strip():
            raise RuntimeError("Проверьте PROVIDER, MODEL и ключ выбранного провайдера")
        self.url = URLS[provider] + "/chat/completions"
        self.client, self.model, self.key = client, model, key
        self.tokens = 0

    @classmethod
    def from_env(cls, client):
        p = os.getenv("PROVIDER", "groq")
        return cls(
            client,
            p,
            os.getenv("MODEL", "openai/gpt-oss-120b"),
            SecretStr(os.getenv(p.upper() + "_API_KEY", "")),
        )

    async def __call__(self, stage, data):
        prompt = (PROMPTS / (stage + ".md")).read_text(encoding="utf8")
        body = {
            "model": self.model,
            "max_completion_tokens": 2500,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
            ],
        }
        for attempt in range(2):
            r = await self.client.post(
                self.url,
                json=body,
                headers={"Authorization": "Bearer " + self.key.get_secret_value()},
                follow_redirects=False,
            )
            if r.status_code == 429 and not attempt:
                delay = r.headers.get("retry-after", "2")
                if delay.isdigit() and int(delay) <= 8:
                    await asyncio.sleep(int(delay))
                    continue
            if r.status_code != 200:
                raise RuntimeError(f"API модели вернул HTTP {r.status_code}")
            result = r.json()
            self.tokens += result.get("usage", {}).get("total_tokens", 0)
            return json.loads(result["choices"][0]["message"]["content"])
