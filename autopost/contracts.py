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


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Request(Contract):
    topic: str = Field(min_length=2, max_length=200)
    post_type: Kind = "новость"
    audience: str = "любознательные читатели"
    style: str = "живой авторский текст с точными бытовыми деталями"
    language: str = "русский"
    hours: int = Field(default=36, ge=1, le=168)
    max_chars: int = Field(default=1200, ge=200, le=4000)
    history: list[str] = Field(default_factory=list, max_length=10)
    used_urls: list[str] = Field(default_factory=list)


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


class Review(Contract):
    approved: bool = Field(strict=True)
    reason: str = Field(min_length=1)


class Result(Contract):
    status: Literal["ok", "needs_review", "no_content", "error"]
    reason: str = ""
    text: str = ""
    sources: list[Source] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
