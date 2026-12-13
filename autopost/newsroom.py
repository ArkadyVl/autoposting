"""Optional Telegram editorial layer. The CLI keeps its original pipeline."""

import asyncio
import base64
import os
from urllib.parse import urlsplit

import httpx
from aiogram.types import BufferedInputFile
from bs4 import BeautifulSoup
from pydantic import SecretStr

from .contracts import Request
from .core import generate
from .db import Notice
from .feeds import search
from .llm import PROMPTS, Gateway

SITES = {
    "habr.com",
    "lenta.ru",
    "www.bbc.com",
    "www.bbc.co.uk",
    "www.nasa.gov",
    "science.nasa.gov",
    "apod.nasa.gov",
}


def parse_page(html):
    soup = BeautifulSoup(html, "html.parser")
    image = soup.select_one('meta[property="og:image"]')
    photo = image.get("content", "") if image else ""
    if not photo.startswith("https://") or len(photo) > 1500:
        photo = ""
    for tag in soup.select("nav,aside,footer,script,style,form"):
        tag.decompose()
    article = soup.select_one(".article-formatted-body, .topic-body, article, main")
    paragraphs = (
        []
        if not article
        else [p.get_text(" ", strip=True) for p in article.select("p")]
    )
    return " ".join(p for p in paragraphs if len(p) > 40)[:2400], photo


async def read_article(client, source):
    url = str(source.url)
    # Never follow a feed item to arbitrary hosts, including through redirects.
    if urlsplit(url).netloc not in SITES or source.url.scheme != "https":
        return source, ""
    try:
        async with (
            asyncio.timeout(7),
            client.stream("GET", url, follow_redirects=False) as r,
        ):
            if r.status_code != 200 or "text/html" not in r.headers.get(
                "content-type", ""
            ):
                return source, ""
            raw = bytearray()
            async for chunk in r.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > 2_000_000:
                    return source, ""
        body, photo = await asyncio.to_thread(parse_page, raw.decode("utf8", "replace"))
        if body:
            source = source.model_copy(update={"summary": source.summary + "\n" + body})
        return source, photo
    except (TimeoutError, httpx.HTTPError, ValueError):
        return source, ""


def gateway(client, c):
    if not c.personal:
        return Gateway.from_env(client)
    prefix = f"PERSONAL_{c.owner}_"
    return Gateway(
        client,
        os.getenv(prefix + "PROVIDER", ""),
        os.getenv(prefix + "MODEL", ""),
        SecretStr(os.getenv(prefix + "API_KEY", "")),
    )


class Newsroom:
    def __init__(self, client):
        self.client = client

    async def write(self, c, history):
        try:
            model = gateway(self.client, c)
        except RuntimeError as err:
            raise Notice(str(err)) from None
        req = Request(
            topic=c.topic,
            post_type=c.post_type,
            audience=c.audience,
            language=c.language,
            style=c.style + "\n" + (PROMPTS / "telegram.md").read_text(encoding="utf8"),
            hours=c.hours,
            max_chars=min(c.max_chars, 950) if c.image != "none" else c.max_chars,
            history=[j.text for j in history],
            used_urls=[u for j in history for u in j.urls],
        )
        photos = {}

        async def finder(client, request, now):
            items = await search(client, request, now)
            rows = await asyncio.gather(*(read_article(client, s) for s in items[:3]))
            photos.update({str(s.url): photo for s, photo in rows})
            return [s for s, _ in rows] + items[3:]

        feedback = None

        async def editor(stage, data):
            if stage == "write":
                data = {**data, "style_example": c.sample, "revision": feedback}
            else:
                data = {
                    **data,
                    "criteria": (PROMPTS / "rubric.md").read_text(encoding="utf8"),
                }
            return await model(stage, data)

        result = await generate(req, self.client, editor, finder=finder)
        if result.status == "needs_review" and result.text:
            feedback = {"previous": result.text, "issues": result.reason[:500]}

            async def same_sources(*args):
                return result.sources

            revised = await generate(req, self.client, editor, finder=same_sources)
            if revised.status == "ok" or revised.text:
                result = revised
        urls = list(
            dict.fromkeys(
                str(result.sources[e.source - 1].url) for e in result.evidence
            )
        )
        return result, urls, model.tokens, photos.get(urls[0], "") if urls else ""

    async def illustrate(self, text):
        key = os.getenv("IMAGE_API_KEY")
        if not key:
            raise Notice("Генерация изображений отключена.")
        r = await self.client.post(
            "https://api.openai.com/v1/images/generations",
            headers={"Authorization": "Bearer " + key},
            timeout=100,
            json={
                "model": "gpt-image-1",
                "size": "1024x1024",
                "quality": "low",
                "n": 1,
                "prompt": (PROMPTS / "image.md").read_text(encoding="utf8")
                + "\n"
                + text,
            },
        )
        r.raise_for_status()
        return BufferedInputFile(
            base64.b64decode(r.json()["data"][0]["b64_json"], validate=True),
            filename="post.png",
        )
