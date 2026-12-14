"""Telegram author presets. The channel's own voice and examples stay editable."""

import json

from .llm import PROMPTS

STANDARD = "standard"
LIVE_BLOG = "live_blog"
PRESETS = {STANDARD: "Обычный", LIVE_BLOG: "Живой блог"}
BLOG_MIN_CHARS = 12


def _read(name):
    return (PROMPTS / name).read_text(encoding="utf8").strip()


_COMMON = _read("telegram.md")
_STYLES = {STANDARD: _read("standard.md"), LIVE_BLOG: _read("live_blog.md")}
_RHYTHMS = json.loads(_read("live_blog.json"))
BLOG_EXAMPLE = _RHYTHMS["мнение"]["examples"][0]


def author_style(preset, style):
    return "\n".join((style, _STYLES[preset], _COMMON))


def blog_rhythm(genre, limit, *, preset=LIVE_BLOG):
    """The standard writer borrows comic timing, keeping its own length target."""
    if preset == STANDARD:
        return {"examples": _RHYTHMS[genre]["examples"]} if genre == "юмор" else {}
    key = {
        "интересный факт": "новость",
        "сатира": "юмор",
        "совет": "разбор",
        "миф или правда": "разбор",
        "дайджест": "разбор",
        "прогноз": "разбор",
    }.get(genre, genre)
    rhythm = _RHYTHMS[key]
    return {**rhythm, "usually_under": min(rhythm["usually_under"], limit)}
