import asyncio
import json
import re
from datetime import UTC, datetime
from difflib import SequenceMatcher

import httpx
from pydantic import ValidationError

from .contracts import POSITION_REQUIRED, Draft, Request, Result, Review
from .feeds import search
from .llm import PROMPTS

TYPES = json.loads((PROMPTS / "types.json").read_text(encoding="utf8"))


def genre_guide(req, *, review=False):
    """Keep the editor's test separate from the author's writing brief."""
    spec = TYPES[req.post_type]
    if review:
        return {"genre": spec["brief"], "genre_check": spec["check"]}
    return {
        "genre": spec["brief"],
        "target_chars": min(spec["chars"], req.max_chars * 9 // 10),
    }


class ReplyError(RuntimeError):
    """A model answer failed validation at a known stage."""


def validation_field(error):
    # Never echo arbitrary model-controlled keys or values in diagnostics.
    known = {"text", "evidence", "source", "quote", "approved", "reason"}
    return (
        ".".join(
            str(k) if isinstance(k, int) or k in known else "?" for k in error["loc"]
        )
        or "ответ"
    )


def link_issue(text):
    if re.search(r"https?://|t\.me/|www\.", text, re.IGNORECASE):
        return "Ссылка в тексте. Убери все ссылки из поста."
    return ""


def oversized(text, limit, **references):
    # Only retain drafts after checking URLs, duplicates and citations.
    return Result(
        status="needs_review",
        reason=f"Текст слишком длинный. Сократи с {len(text)} до {limit} знаков. Редактор текст не проверял.",
        text=text,
        **references,
    )


def original_quote(quote, source):
    # RSS and scraped paragraphs can differ in whitespace. Store and review
    # the actual source substring. Never change words or the source number.
    for field in ("title", "summary"):
        if quote in source[field]:
            return quote
    pattern = r"\s+".join(map(re.escape, quote.split()))
    for field in ("title", "summary"):
        match = re.search(pattern, source[field])
        if match and 15 <= len(match[0]) <= 400:
            return match[0]
    return None


async def generate(req: Request, client, model, *, finder=search, now=None) -> Result:
    if req.needs_position:
        return Result(status="no_content", reason=POSITION_REQUIRED)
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
                "sources": sources,
            }
            stage = "Автор"
            raw = await model("write", {**context, **genre_guide(req)})
            if raw == {"skip": True}:
                return Result(status="no_content", reason="Автор пропустил тему")
            draft = Draft.from_reply(raw)
            text = draft.text
            if issue := link_issue(text):
                return Result(status="needs_review", reason=issue)
            if any(
                SequenceMatcher(None, text.casefold(), p.casefold()).ratio() > 0.85
                for p in req.history
            ):
                return Result(status="no_content", reason="Повтор публикации")
            cited = {}
            for number, e in enumerate(draft.evidence, 1):
                s = sources.get(e.source)
                if not s:
                    return Result(
                        status="needs_review",
                        reason=f"Нет источника №{e.source}. Для цитаты №{number} выбери материал из списка 1–{len(items)}.",
                    )
                quote = original_quote(e.quote, s)
                if not quote:
                    return Result(
                        status="needs_review",
                        reason=f"Цитата №{number} не найдена в источнике №{e.source}. Выбери фрагмент из того же источника либо убери неподтверждённое утверждение.",
                    )
                e.quote = quote
                cited[e.source] = s
            if req.post_type == "дайджест" and len(cited) < 2:
                return Result(
                    status="needs_review",
                    reason="Для дайджеста нужны цитаты минимум из двух разных источников.",
                )
            if len(text) > req.max_chars:
                return oversized(
                    text, req.max_chars, sources=items, evidence=draft.evidence
                )
            stage = "Редактор"
            verdict = Review.model_validate(
                await model(
                    "check",
                    {
                        **context,
                        **genre_guide(req, review=True),
                        "sources": cited,
                        "draft": draft.model_dump(),
                    },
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
        path = validation_field(error)
        return Result(status="error", reason=f"{stage} — {path} ({error['type']})")
    except ReplyError as err:
        return Result(status="error", reason=str(err))
    except RuntimeError as err:
        return Result(status="error", reason=f"{stage} — {err}")
    except (TimeoutError, httpx.HTTPError):
        return Result(status="error", reason="Сетевая ошибка или таймаут")
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return Result(status="error", reason=f"{stage} — неверная структура данных")
