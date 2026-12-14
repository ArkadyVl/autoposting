"""Conservative surface edits before fact checking. Never trim facts to fit."""

import json
import re
from functools import lru_cache

from .llm import PROMPTS

FILLERS = json.loads((PROMPTS / "cleanup.json").read_text(encoding="utf8"))


def clean_copy(text, *, minimum=40):
    body = re.sub(r"[ \t]+", " ", text.strip())
    body = re.sub(r" *\r?\n *", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    for prefix in FILLERS["intro"]:
        if body.startswith(prefix):
            rest = body[len(prefix) :]
            if len(rest) >= minimum:
                body = rest[:1].upper() + rest[1:] if re.match("[а-яё]", rest) else rest
            break
    for ending in FILLERS["closing"]:
        if body.endswith(ending):
            rest = body[: -len(ending)]
            if (
                rest.endswith((" ", "\n"))
                and rest.rstrip().endswith((".", "!", "?", "…"))
                and len(rest.rstrip()) >= minimum
            ):
                body = rest.rstrip()
            break
    return body


def words(text):
    return re.findall(r"\w+", text.casefold().replace("ё", "е"))


@lru_cache(maxsize=4)
def expressions(phrases):
    return [
        (phrase, " " + " ".join(words(phrase)) + " ")
        for phrase in phrases
        if words(phrase)
    ]


def style_issue(text, phrases, history, *, examples=()):
    if examples:
        body = " " + " ".join(words(text)) + " "
        for example in examples:
            phrase = " ".join(words(example))
            if phrase and f" {phrase} " in body:
                return "В пост попал образец стиля. Сформулируй мысль своими словами."
    # Quoted speech can legitimately contain a cliché. Do not edit it.
    tokens = words(re.sub(r'«[^«»]*»|"[^"\n]*"', " ", text))
    normalized = " " + " ".join(tokens) + " "
    for phrase, needle in expressions(tuple(phrases)):
        if needle in normalized:
            return f"Перепиши без штампа «{phrase}». Дай конкретную деталь вместо вводной фразы."
    if len(tokens) >= 8:
        for post in history:
            previous = words(post.text)
            if tokens[:8] == previous[:8]:
                return "Начало повторяет прошлую публикацию. Начни с другой детали."
            if tokens[-8:] == previous[-8:]:
                return "Финал повторяет прошлую публикацию. Убери повтор или закончи другой мыслью."
    return ""
