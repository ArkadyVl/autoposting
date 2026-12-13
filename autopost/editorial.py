"""One bounded memory read per issue and a separate, explicitly opinion-only format."""

import re
from difflib import SequenceMatcher

from pydantic import Field

from .contracts import Contract, Result, Review
from .core import TYPES
from .llm import PROMPTS
from .memory import Memory, avoid_phrases

COLUMNS = {"мнение", "контраргумент"}


class Column(Contract):
    text: str = Field(min_length=40)


class Editor:
    def __init__(self, model, c, history, preferences):
        self.model = model
        self.memory = Memory(history)
        self.revision = None
        self.context = {
            "voice": c.voice,
            "author_notes": c.notes,
            "profanity": c.profanity,
            "avoid": (PROMPTS / "avoid.txt").read_text(encoding="utf8").splitlines(),
            "preferences": preferences or {},
            "style_example": c.sample,
            "criteria": (PROMPTS / "rubric.md").read_text(encoding="utf8"),
        }

    async def __call__(self, stage, data):
        writing = stage in ("write", "column")
        # Full history stays local for duplicate detection in core.generate.
        payload = {
            **data,
            **self.context,
            "request": {**data["request"], "history": []},
            "memory": self.memory.index,
            "full_post": self.memory.opened,
        }
        if writing:
            payload["revision"] = self.revision
        else:
            phrase = avoid_phrases(data["draft"]["text"], self.context["avoid"])
            if phrase:
                return {"approved": False, "reason": f"Перепиши без штампа «{phrase}»."}
        answer = await self.model(stage, payload)
        if writing and isinstance(answer, dict) and set(answer) == {"read_post"}:
            payload = {**payload, "full_post": self.memory.read(answer["read_post"])}
            answer = await self.model(stage, payload)
        return answer

    async def column(self, req):
        context = {
            "request": req.model_dump(exclude={"used_urls", "history"}),
            "genre": TYPES[req.post_type],
        }
        raw = await self("column", context)
        if raw == {"skip": True}:
            return Result(status="no_content", reason="Нет новой мысли для колонки")
        draft = Column.model_validate(raw)
        text = draft.text
        if len(text) > req.max_chars or re.search(
            r"https?://|t\.me/|www\.|\d", text, re.IGNORECASE
        ):
            return Result(
                status="needs_review",
                reason="В колонке есть цифры, ссылка или превышен лимит",
                text=text[:3000],
            )
        if any(
            SequenceMatcher(None, text.casefold(), j.text.casefold()).ratio() > 0.85
            for j in self.memory.posts.values()
        ):
            return Result(status="no_content", reason="Повтор колонки")
        review = Review.model_validate(
            await self("column_check", {**context, "draft": draft.model_dump()})
        )
        return Result(
            status="ok" if review.approved else "needs_review",
            text=text,
            reason=review.reason,
        )
