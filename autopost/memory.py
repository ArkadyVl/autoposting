"""Compact, extractive memory. Full texts never leave the channel by default."""

import re
from collections import Counter
from datetime import UTC, datetime

RATINGS = (
    "понравилось",
    "скучно",
    "шаблонно",
    "не по теме",
    "много шуток",
    "слишком длинно",
    "ошибка в фактах",
    "мало мнения",
    "другое",
)


def _sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?…])\s+|\n+", text) if s.strip()]


def _vocabulary(text):
    return set(re.findall(r"[^\W\d_]+", text.casefold().replace("ё", "е")))


def summarize(text):
    sentences = _sentences(text)
    if not sentences:
        return ""
    if len(" ".join(sentences)) <= 185:
        return " ".join(sentences)

    def score(line):
        return (
            bool(
                re.search(r"\d|считаю|по-моему|думаю|предпочитаю", line, re.IGNORECASE)
            ),
            min(len(line), 100),
        )

    lead = sentences[0]
    detail = max(sentences[1:], key=score, default=lead[-65:])
    point = re.search(r"считаю|по-моему|думаю|предпочитаю|\d", detail, re.IGNORECASE)
    start = max(0, point.start() - 15) if point else 0
    return lead[:105] + " … " + detail[start : start + 75]


class Memory:
    def __init__(self, history):
        self.posts = {j.id: j for j in history if j.status == "posted"}
        self.index = [
            {
                "id": j.id,
                "date": datetime.fromtimestamp(j.changed, UTC).date().isoformat(),
                "summary": j.summary or summarize(j.text),
            }
            for j in self.posts.values()
        ]
        self.opened = None

    def edited_sample(self, genre):
        """Find a sentence the owner rewrote, even if it missed the summary."""
        for post in self.posts.values():
            if (
                post.genre != genre
                or not post.original
                or post.rating not in ("", "понравилось")
            ):
                continue
            original = _vocabulary(post.original)
            for sentence in _sentences(post.text):
                # Ignore fixes to punctuation, numbers and individual typos.
                if len(sentence) <= 185 and len(_vocabulary(sentence) - original) >= 3:
                    return sentence
        return ""

    def read(self, requested):
        # A model can only expand a reference from this channel's published index.
        if self.opened or type(requested) is not int or requested not in self.posts:
            raise ValueError("Недоступная ссылка на память")
        self.opened = {"id": requested, "text": self.posts[requested].text}
        return self.opened


def preferences(votes, examples):
    counts = Counter(votes)
    return {
        "owner_feedback": dict(counts),
        "channel_examples": [
            {
                "rating": j.rating,
                "excerpt": summarize(j.text),
                "note": j.comment,
                "before_edit": summarize(j.original),
            }
            for j in examples
        ],
    }
