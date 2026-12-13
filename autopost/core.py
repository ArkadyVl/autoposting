import asyncio
import json
import re
from datetime import UTC, datetime
from difflib import SequenceMatcher

import httpx
from pydantic import ValidationError

from .contracts import Draft, Request, Result, Review
from .feeds import search
from .llm import PROMPTS

TYPES = json.loads((PROMPTS / "types.json").read_text(encoding="utf8"))


async def generate(req: Request, client, model, *, finder=search, now=None) -> Result:
    stage = "RSS"
    now = now or datetime.now(UTC)
    try:
        async with asyncio.timeout(120):
            items = await finder(client, req, now)
            if not items:
                return Result(
                    status="no_content", reason="Свежих материалов по теме нет"
                )
            sources = {i: s.model_dump(mode="json") for i, s in enumerate(items, 1)}
            context = {
                "now": now.isoformat(),
                "request": req.model_dump(exclude={"used_urls"}),
                "genre": TYPES[req.post_type],
                "sources": sources,
            }
            stage = "Автор"
            raw = await model("write", context)
            if raw == {"skip": True}:
                return Result(status="no_content", reason="Автор пропустил тему")
            draft = Draft.model_validate(raw)
            text = draft.text
            if len(text) > req.max_chars or re.search(
                r"https?://|t\.me/|www\.", text, re.IGNORECASE
            ):
                return Result(
                    status="needs_review", reason="Лимит длины или посторонняя ссылка"
                )
            if any(
                SequenceMatcher(None, text.casefold(), p.casefold()).ratio() > 0.85
                for p in req.history
            ):
                return Result(status="no_content", reason="Повтор публикации")
            cited = {}
            for e in draft.evidence:
                s = sources.get(e.source)
                if not s or not any(e.quote in s[k] for k in ("title", "summary")):
                    return Result(
                        status="needs_review", reason="Источник или выдержка не найдены"
                    )
                cited[e.source] = s
            if req.post_type == "дайджест" and len(cited) < 2:
                return Result(
                    status="needs_review", reason="Для дайджеста мало источников"
                )
            stage = "Редактор"
            verdict = Review.model_validate(
                await model(
                    "check", {**context, "sources": cited, "draft": draft.model_dump()}
                )
            )
            return Result(
                status="ok" if verdict.approved else "needs_review",
                reason=verdict.reason,
                text=text,
                sources=items,
                evidence=draft.evidence,
            )
    except ValidationError as err:
        error = err.errors(include_input=False)[0]
        known = {"text", "evidence", "source", "quote", "approved", "reason"}
        path = (
            ".".join(
                str(k) if isinstance(k, int) or k in known else "?"
                for k in error["loc"]
            )
            or "ответ"
        )
        return Result(status="error", reason=f"{stage} — {path} ({error['type']})")
    except RuntimeError as err:
        return Result(status="error", reason=f"{stage} — {err}")
    except (TimeoutError, httpx.HTTPError):
        return Result(status="error", reason="Сетевая ошибка или таймаут")
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return Result(status="error", reason=f"{stage} — неверная структура данных")
