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
    "https://rssexport.rbc.ru/rbcnews/news/30/full.rss",
    "https://www.vedomosti.ru/rss/news",
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://nplus1.ru/rss",
    "https://3dnews.ru/news/rss/",
    "https://www.sciencedaily.com/rss/top.xml",
)


BUSINESS_FEEDS = (
    "https://www.vedomosti.ru/rss/rubric/economics",
    "https://www.finam.ru/analysis/conews/rsspoint/",
    "https://www.cbr.ru/rss/RssPress",
    "https://www.mk.ru/rss/economics/index.xml",
    "https://www.theguardian.com/business/economics/rss",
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


# Only broaden a matching topic. News about AI should not match «аист».
RELATED = {
    "эконом финан бизнес": "инфляц центробанк рубл доллар валют банко кредит ипотек бюджет налог инвести нефть зарплат бирж inflation economy economic banking finance цб ввп ключевая ключевой",
    "искусствен интеллект ии нейросет": "ии llm chatgpt openai anthropic нейросет deepseek генератив artificial intelligence",
    "космос астроном космич": "звезд планет орбит nasa spacex space telescope",
    "авто автомобил": "машин электромобил автопр автопром автосалон транспорт",
}


def terms(text):
    return {
        w for w in re.findall(r"\w+", text.casefold().replace("ё", "е")) if len(w) > 1
    }


def matches(word, term):
    if term == "эконом":
        return word.startswith(("экономик", "экономич", "экономис"))
    return word == term if len(term) < 4 else word.startswith(term)


def rank(items, req, now, diagnostics=None):
    original = {w[:6] for w in terms(req.topic)} - {
        "для",
        "или",
        "как",
        "что",
        "про",
        "новост",
        "самые",
        "также",
        "соврем",
    }
    related = set()
    for triggers, keywords in RELATED.items():
        if any(
            matches(word, trigger)
            for word in terms(req.topic)
            for trigger in triggers.split()
        ):
            related.update(keywords.split())
    matches_by_url = {}
    fresh = used = 0
    seen = set()
    for s in items:
        if str(s.url) in seen:
            continue
        seen.add(str(s.url))
        if not now - timedelta(hours=req.hours) <= s.published <= now:
            continue
        fresh += 1
        title = terms(s.title)
        words = title | terms(s.summary)
        score = sum(
            (3 if any(matches(w, t) for w in title) else 1)
            * (3 if t in original else 1)
            for t in original | related
            if any(matches(w, t) for w in words)
        )
        if not score:
            continue
        if str(s.url) in req.used_urls:
            used += 1
            continue
        matches_by_url[str(s.url)] = (score, s)
    if diagnostics is not None:
        diagnostics.update(fresh=fresh, used=used, matched=len(matches_by_url))
    return [
        s
        for _, s in sorted(
            matches_by_url.values(), key=lambda x: (x[0], x[1].published), reverse=True
        )[:5]
    ]


async def search(client, req, now, diagnostics=None):
    business = any(
        word.startswith(
            (
                "эконом",
                "финан",
                "бизнес",
                "инфляц",
                "банк",
                "инвест",
                "бирж",
                "кредит",
                "фондов",
                "ипотек",
                "налог",
                "акц",
                "валют",
                "econom",
                "financ",
            )
        )
        for word in terms(req.topic)
    )
    urls = FEEDS + BUSINESS_FEEDS if business else FEEDS
    groups = await asyncio.gather(*(fetch(client, url) for url in urls))
    if not any(g is not None for g in groups):
        raise RuntimeError("Все RSS недоступны")
    if diagnostics is not None:
        diagnostics.update(feeds=sum(bool(g) for g in groups), total=len(groups))
    return rank([s for group in groups if group for s in group], req, now, diagnostics)
