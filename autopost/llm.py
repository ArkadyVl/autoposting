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
        self.provider = provider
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

    def generation_options(self, stage):
        if self.provider != "openrouter":
            return {"max_completion_tokens": 2500}
        if self.model == "deepseek/deepseek-v4.1-flash":
            # OpenRouter defaults to high reasoning for this model. Both stages
            # need compact JSON, and reasoning consumes the same output budget.
            return {
                "max_tokens": 4096 if stage == "write" else 2500,
                "reasoning": {"effort": "none"},
            }
        return {"max_tokens": 2500}

    async def __call__(self, stage, data):
        prompt = (PROMPTS / (stage + ".md")).read_text(encoding="utf8")
        body = {
            "model": self.model,
            **self.generation_options(stage),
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
            try:
                result = r.json()
            except ValueError as exc:
                raise RuntimeError("API вернул не JSON") from exc
            if not isinstance(result, dict) or result.get("error"):
                raise RuntimeError("Ошибка в ответе API")
            usage = result.get("usage")
            if isinstance(usage, dict) and isinstance(usage.get("total_tokens"), int):
                self.tokens += usage["total_tokens"]
            return parse_response(
                result, limit=body.get("max_tokens", body.get("max_completion_tokens"))
            )


def length_error(result, limit):
    usage = result.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    details = usage.get("completion_tokens_details")
    counters = {
        "лимит ответа": limit,
        "вход": usage.get("prompt_tokens"),
        "выход": usage.get("completion_tokens"),
        "из них рассуждения": details.get("reasoning_tokens")
        if isinstance(details, dict)
        else None,
    }
    values = [
        f"{label} {count}" for label, count in counters.items() if type(count) is int
    ]
    return "Ответ оборван по лимиту токенов (length)" + (
        ". " + ", ".join(values) if values else ""
    )


def parse_response(result, *, limit=None):
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise RuntimeError("Нет choices[0] в ответе API")
    choice = choices[0]
    if choice.get("finish_reason") == "length":
        raise RuntimeError(length_error(result, limit))
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("refusal"):
        raise RuntimeError("Нет сообщения или модель отказалась отвечать")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("Пустой или нетекстовый message.content")
    content = content.strip()
    lines = content.splitlines()
    if lines[0].lower() in ("```json", "```") and lines[-1] == "```":
        content = "\n".join(lines[1:-1])
    try:
        return json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Ошибка JSON модели, строка {exc.lineno}, столбец {exc.colno}"
        ) from exc
