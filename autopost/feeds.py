import asyncio
import html
import re
from datetime import timedelta
from email.utils import parsedate_to_datetime
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from .contracts import Source

FEEDS = (
    "https://habr.com/ru/rss/news/",
    "https://lenta.ru/rss/news",
    "https://feeds.bbci.co.uk/russian/rss.xml",
    "https://www.nasa.gov/feed/",
)


def clean(value):
    return " ".join(html.unescape(re.sub("<[^>]+>", " ", value or "")).split())


def parse(data):
    root = fromstring(data)
    if root.tag != "rss":
        raise ValueError("RSS expected")
    for item in root.findall("./channel/item")[:150]:
        try:
            yield Source(
                title=clean(item.findtext("title"))[:240],
                summary=clean(item.findtext("description"))[:1600],
                url=item.findtext("link"),
                published=parsedate_to_datetime(item.findtext("pubDate") or ""),
            )
        except (ValueError, TypeError, OverflowError):
            continue


async def fetch(client, url):
    try:
        async with asyncio.timeout(12), client.stream("GET", url) as r:
            r.raise_for_status()
            data = bytearray()
            async for chunk in r.aiter_bytes():
                data.extend(chunk)
                if len(data) > 4_000_000:
                    return None
            return list(parse(bytes(data)))
    except (
        TimeoutError,
        httpx.HTTPError,
        ValueError,
        ParseError,
        DefusedXmlException,
        LookupError,
    ):
        return None


def rank(items, req, now):
    terms = {w[:5] for w in re.findall(r"\w+", req.topic.casefold()) if len(w) > 1}
    matches = {}
    for s in items:
        if (
            not now - timedelta(hours=req.hours) <= s.published <= now
            or str(s.url) in req.used_urls
        ):
            continue
        words = set(re.findall(r"\w+", (s.title + " " + s.summary).casefold()))
        score = sum(any(w.startswith(t) for w in words) for t in terms)
        if score:
            matches[str(s.url)] = (score, s)
    return [
        s
        for _, s in sorted(
            matches.values(), key=lambda x: (x[0], x[1].published), reverse=True
        )[:5]
    ]


async def search(client, req, now):
    groups = await asyncio.gather(*(fetch(client, url) for url in FEEDS))
    if not any(g is not None for g in groups):
        raise RuntimeError("Все RSS недоступны")
    return rank([s for group in groups if group for s in group], req, now)
