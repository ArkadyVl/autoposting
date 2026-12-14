"""One bounded memory read per issue and a separate, explicitly opinion-only format."""

import re
from difflib import SequenceMatcher

from pydantic import Field, ValidationError

from .contracts import Contract, Draft, Result, Review
from .core import ReplyError, genre_guide, link_issue, oversized, validation_field
from .llm import PROMPTS
from .memory import Memory
from .passages import numbered_sources, resolve
from .presets import BLOG_MIN_CHARS, LIVE_BLOG, blog_rhythm
from .style import clean_copy, style_issue

COLUMNS = {"мнение", "контраргумент"}


class Body(Contract):
    text: str = Field(min_length=40)


class BlogBody(Body):
    text: str = Field(min_length=BLOG_MIN_CHARS)


class BlogDraft(Draft):
    """Same sourced draft contract, with a shorter Telegram body."""

    text: str = Field(min_length=BLOG_MIN_CHARS)


WRITING = {"write", "column"}
STAGE_NAMES = {
    "column": "Автор колонки",
    "column_check": "Редактор колонки",
    "write": "Автор",
    "check": "Редактор",
}


def format_issue(error):
    field = validation_field(error)
    if error["type"] == "extra_forbidden" and field == "?":
        return "в ответе есть лишнее поле"
    return {
        "extra_forbidden": f"лишнее поле {field}",
        "missing": f"нет поля {field}",
        "string_too_short": f"слишком короткое поле {field}",
        "string_too_long": f"слишком длинное поле {field}",
        "bool_type": f"поле {field} должно быть true или false без кавычек",
        "int_type": f"поле {field} должно быть целым числом без кавычек",
    }.get(error["type"], f"проверь поле {field} ({error['type']})")


class Editor:
    def __init__(self, model, c, history, preferences):
        self.model = model
        self.memory = Memory(history)
        self.revision = None
        self.previous = ""
        self.to_shorten = None
        self.blog = c.author_preset == LIVE_BLOG
        self.body = BlogBody if self.blog else Body
        self.draft = BlogDraft if self.blog else Draft
        self.minimum = BLOG_MIN_CHARS if self.blog else 40
        self.criteria = (PROMPTS / "rubric.md").read_text(encoding="utf8")
        self.context = {
            "author_preset": c.author_preset,
            "voice": c.voice,
            "author_notes": c.notes,
            "profanity": c.profanity,
            "avoid": (PROMPTS / "avoid.txt").read_text(encoding="utf8").splitlines(),
            "preferences": preferences or {},
            "style_example": c.sample,
        }

    def revise(self, issue, *, shorten=None):
        self.to_shorten = shorten
        self.revision = {"previous": self.previous[:4000], "issues": issue[:500]}

    async def __call__(self, stage, data):
        writing = stage in WRITING
        request = data["request"]
        target = data.get("target_chars", request["max_chars"])
        rhythm = blog_rhythm(
            request["post_type"], target, preset=self.context["author_preset"]
        )
        if writing and self.to_shorten is not None:
            return await self._shorten(
                request, data["genre"], rhythm.get("usually_under", target)
            )
        # Full history stays local for duplicate detection in core.generate.
        payload = {
            **data,
            **self.context,
            "request": {**request, "history": []},
            "memory": self.memory.index,
            "full_post": self.memory.opened,
        }
        if writing:
            self.previous = ""
            payload["min_chars"] = self.minimum
            if self.blog:
                payload.pop("target_chars")
            if rhythm:
                payload["rhythm"] = rhythm
            payload["revision"] = self.revision
            if stage == "write":
                payload["sources"] = numbered_sources(data["sources"])
        else:
            payload["criteria"] = self.criteria
            issue = style_issue(
                data["draft"]["text"],
                self.context["avoid"],
                self.memory.posts.values(),
                examples=rhythm.get("examples", ()),
            )
            if issue:
                return Review(approved=False, reason=issue)
        try:
            return await self._reply(stage, payload)
        except ReplyError as err:
            if self.revision is not None:
                raise
            # A malformed verdict needs a new verdict on the same draft,
            # not a new article. Share one correction with content revisions.
            self.revise(str(err))
            retry = self.revision if writing else {"issues": str(err)}
            return await self._reply(
                stage,
                {**payload, "full_post": self.memory.opened, "revision": retry},
            )

    async def _shorten(self, request, brief, target):
        # Reuse the already matched evidence. Only the body can change here.
        candidate = self.to_shorten
        answer = await self.model(
            "shorten",
            {
                "text": candidate.text,
                "language": request["language"],
                "post_type": request["post_type"],
                "genre": brief,
                "author_preset": self.context["author_preset"],
                "min_chars": self.minimum,
                "target_chars": min(target, request["max_chars"] * 2 // 3),
                "max_chars": request["max_chars"],
                "avoid": self.context["avoid"],
                "evidence": [e.quote for e in candidate.evidence],
            },
        )
        try:
            body = self.body.model_validate(answer)
            text = clean_copy(body.text, minimum=self.minimum)
            if candidate.evidence:
                return self.draft(text=text, evidence=candidate.evidence)
            return self.body(text=text)
        except ValidationError as err:
            raise ReplyError(
                "Сокращение — " + format_issue(err.errors(include_input=False)[0])
            ) from None

    async def _reply(self, stage, payload):
        name = STAGE_NAMES[stage]
        writing = stage in WRITING
        answer = await self.model(stage, payload)
        if writing and isinstance(answer, dict) and set(answer) == {"read_post"}:
            try:
                opened = self.memory.read(answer["read_post"])
            except ValueError:
                raise ReplyError(
                    f"{name} — недоступный или повторный read_post. Напиши текст без нового запроса."
                ) from None
            answer = await self.model(stage, {**payload, "full_post": opened})
        if writing and answer == {"skip": True}:
            return answer
        if writing and isinstance(answer, dict) and isinstance(answer.get("text"), str):
            self.previous = clean_copy(answer["text"], minimum=self.minimum)
            answer = {**answer, "text": self.previous}
        try:
            if stage == "write":
                return self.draft.from_reply(resolve(answer, payload["sources"]))
            return (self.body if writing else Review).model_validate(answer)
        except ValidationError as err:
            issue = format_issue(err.errors(include_input=False)[0])
            raise ReplyError(f"{name} — {issue}. Верни JSON строго по схеме.") from None

    async def column(self, req):
        request = req.model_dump(exclude={"used_urls", "history"})
        draft = await self("column", {"request": request, **genre_guide(req)})
        if draft == {"skip": True}:
            return Result(status="no_content", reason="Нет новой мысли для колонки")
        text = draft.text
        if issue := link_issue(text):
            return Result(status="needs_review", reason=issue)
        if re.search(r"\d", text):
            return Result(
                status="needs_review",
                reason="В колонке есть цифры. Убери неподтверждённые данные.",
                text=text if len(text) <= req.max_chars else "",
            )
        if any(
            SequenceMatcher(None, text.casefold(), j.text.casefold()).ratio() > 0.85
            for j in self.memory.posts.values()
        ):
            return Result(status="no_content", reason="Повтор колонки")
        if len(text) > req.max_chars:
            return oversized(text, req.max_chars)
        review = await self(
            "column_check",
            {
                "request": request,
                **genre_guide(req, review=True),
                "draft": draft.model_dump(),
            },
        )
        return Result(
            status="ok" if review.approved else "needs_review",
            text=text,
            reason=review.reason,
        )
