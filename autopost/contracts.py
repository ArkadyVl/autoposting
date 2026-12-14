from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

Kind = Literal[
    "новость",
    "юмор",
    "сатира",
    "совет",
    "интересный факт",
    "разбор",
    "дайджест",
    "миф или правда",
    "прогноз",
    "мнение",
    "контраргумент",
]

POSITION_GENRES = frozenset({"мнение", "контраргумент"})
POSITION_REQUIRED = "Для авторского жанра задай свою позицию в «🎭 Автор → 💬 Позиция»."


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Request(Contract):
    topic: str = Field(min_length=2, max_length=200)
    post_type: Kind = "новость"
    audience: str = "любознательные читатели"
    style: str = "прямо и по делу"
    position: str = Field(default="", max_length=1000)
    language: str = "русский"
    hours: int = Field(default=36, ge=1, le=168)
    max_chars: int = Field(default=1200, ge=200, le=4000)
    history: list[str] = Field(default_factory=list, max_length=10)
    used_urls: list[str] = Field(default_factory=list)

    @property
    def needs_position(self):
        return self.post_type in POSITION_GENRES and not self.position


class Source(Contract):
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    url: HttpUrl
    published: AwareDatetime


class Evidence(Contract):
    source: int = Field(ge=1, strict=True)
    quote: str = Field(min_length=15, max_length=400)


class Draft(Contract):
    text: str = Field(min_length=40)
    evidence: list[Evidence] = Field(min_length=1)

    @classmethod
    def from_reply(cls, reply):
        """Extract a sourced draft without treating model metadata as content."""
        if not isinstance(reply, dict):
            return cls.model_validate(reply)
        # A conflicting command, refusal or verdict is not a usable draft.
        # Leave it to strict validation instead of dropping the signal.
        if reply.get("skip", False) is not False or reply.keys() & {
            "read_post",
            "approved",
            "refusal",
            "error",
            "status",
        }:
            return cls.model_validate(reply)

        fields = {k: reply[k] for k in cls.model_fields if k in reply}
        if isinstance(fields.get("evidence"), list):
            fields["evidence"] = [
                {k: item[k] for k in Evidence.model_fields if k in item}
                if isinstance(item, dict)
                else item
                for item in fields["evidence"]
            ]
        return cls.model_validate(fields)


class Review(Contract):
    approved: bool = Field(strict=True)
    reason: str = Field(min_length=1)


class Result(Contract):
    status: Literal["ok", "needs_review", "no_content", "error"]
    genre: Kind | None = Field(default=None, exclude=True)
    reason: str = ""
    text: str = ""
    sources: list[Source] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
