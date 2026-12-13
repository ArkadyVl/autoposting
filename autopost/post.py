"""Telegram post formatting shared by previews and delivery."""

import os
import re
from urllib.parse import urlencode, urlsplit

from aiogram.utils.formatting import Text, TextLink, as_list

from .presets import LIVE_BLOG, STANDARD

GENRE_ICON = {
    "новость": "📰",
    "юмор": "😂",
    "сатира": "🎭",
    "совет": "💡",
    "интересный факт": "🔍",
    "разбор": "🧐",
    "дайджест": "🗂️",
    "миф или правда": "⚖️",
    "прогноз": "🔮",
    "мнение": "💭",
    "контраргумент": "🔥",
    "микс": "🎲",
    "пропустить": "⏭️",
}

EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")


def articles(urls):
    """Use only the URLs saved from verified citations, in citation order."""
    for url in dict.fromkeys(urls):
        try:
            parts = urlsplit(url)
            if (
                parts.scheme in {"http", "https"}
                and parts.hostname
                and not parts.username
            ):
                yield url
        except ValueError:
            continue


def footer(chat, username, urls, message_id=None):
    public = f"https://t.me/{username}" if username else ""
    # Never obtain or publish a private invite on the owner's behalf.
    invite = os.getenv(f"CHANNEL_INVITE_{abs(chat)}", "").strip()
    subscribe = public or (
        invite if re.fullmatch(r"https://t\.me/(?:\+|joinchat/)[\w-]+", invite) else ""
    )
    parts = []
    if subscribe:
        parts.append(TextLink("Подписаться", url=subscribe))

    # Telegram assigns the post ID at send time. Before that, a public
    # channel can still be shared. Never put a private invite into share/url.
    target = public
    if message_id:
        base = public or f"https://t.me/c/{str(chat).removeprefix('-100')}"
        target = f"{base}/{message_id}"
    if target:
        share = "https://t.me/share/url?" + urlencode({"url": target})
        parts.append(TextLink("Поделиться", url=share))
    else:
        parts.append("Поделиться")
    source = next(articles(urls), None)
    if source:
        parts.append(TextLink("Источник", url=source))
    return as_list(*parts, sep=" | ")


def render_post(text, genre, urls, chat, username, message_id=None, *, preset=STANDARD):
    if not text.strip():
        return Text()
    if preset != LIVE_BLOG and not EMOJI.search(text):
        text = f"{GENRE_ICON.get(genre, '📝')} {text}"
    return Text(text, "\n\n", footer(chat, username, urls, message_id))


def preview(job, channel, *, text=None, username=None):
    return render_post(
        job.text if text is None else text,
        job.genre,
        job.urls,
        channel.chat,
        job.username if username is None else username,
        job.message_id,
        preset=job.author_preset,
    )


def other_sources(urls):
    extra = list(articles(urls))[1:]
    if not extra:
        return Text()
    return Text(
        "\n🔎 Другие источники · ",
        as_list(
            *(TextLink(str(n), url=url) for n, url in enumerate(extra, 2)), sep=" | "
        ),
    )
