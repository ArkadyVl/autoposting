"""Optional Telegram editorial layer. The CLI keeps its original pipeline."""

import asyncio
import base64
import logging
import os
from urllib.parse import urlsplit

import httpx
from aiogram.types import BufferedInputFile
from bs4 import BeautifulSoup
from pydantic import SecretStr

from .contracts import Request, Result
from .core import generate
from .db import Notice
from .editorial import COLUMNS, Editor
from .feeds import search
from .llm import PROMPTS, Gateway
from .presets import author_style

logger = logging.getLogger(__name__)

SITES = {
    "habr.com",
    "www.rbc.ru",
    "www.finam.ru",
    "www.cbr.ru",
    "www.mk.ru",
    "www.theguardian.com",
    "www.vedomosti.ru",
    "3dnews.ru",
    "nplus1.ru",
    "www.sciencedaily.com",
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

    async def write(self, c, history, preferences=None):
        try:
            model = gateway(self.client, c)
        except RuntimeError as err:
            raise Notice(str(err)) from None
        req = Request(
            topic=c.topic,
            post_type=c.post_type,
            audience=c.audience,
            language=c.language,
            style=author_style(c.author_preset, c.style),
            hours=c.hours,
            max_chars=min(c.max_chars, 950) if c.image != "none" else c.max_chars,
            history=[j.text for j in history[:10]],
            used_urls=[u for j in history for u in j.urls],
        )
        photos = {}
        diagnostics = {}
        sources = None

        async def finder(client, request, now):
            nonlocal sources
            if sources is None:
                items = await search(client, request, now, diagnostics)
                rows = await asyncio.gather(
                    *(read_article(client, s) for s in items[:3])
                )
                photos.update({str(s.url): photo for s, photo in rows})
                sources = [s for s, _ in rows] + items[3:]
            return sources

        editor = Editor(model, c, history, preferences)

        async def run(request):
            if request.post_type not in COLUMNS:
                return await generate(request, self.client, editor, finder=finder)
            try:
                async with asyncio.timeout(120):
                    return await editor.column(request)
            except RuntimeError as err:
                return Result(status="error", reason=str(err))
            except (TimeoutError, httpx.HTTPError):
                return Result(
                    status="error", reason="Колонка — ошибка подключения к модели"
                )
            except (ValueError, TypeError, KeyError):
                return Result(status="error", reason="Колонка — неверный формат ответа")

        result = await run(req)
        fallback_reason = ""
        if result.status == "no_content" and req.post_type not in COLUMNS:
            if diagnostics:
                result.reason += (
                    f". Лент с данными {diagnostics['feeds']}/{diagnostics['total']}, "
                    f"свежих материалов {diagnostics['fresh']}, подходящих новых {diagnostics['matched']}, "
                    f"уже использовано {diagnostics['used']}."
                )
            if c.fallback in COLUMNS:
                fallback_reason = result.reason
                req = req.model_copy(update={"post_type": c.fallback})
                result = await run(req)
        if result.status == "needs_review" and editor.revision is None:
            editor.revise(
                result.reason,
                shorten=result if len(result.text) > req.max_chars else None,
            )
            revised = await run(req)
            if revised.text or not result.text:
                result = revised
            elif revised.status == "error":
                result.reason += " " + revised.reason
        # Never block the channel on a draft too large for the edit screen.
        if result.status == "needs_review" and (
            len(result.text) > 3000 or len(result.text.encode("utf-16-le")) // 2 > 4000
        ):
            result = Result(status="error", reason=result.reason)

        if editor.revision is not None and result.status in ("error", "needs_review"):
            result.reason = f"{result.reason} Автоправка не помогла."
        if fallback_reason:
            result.reason = f"Резервная колонка. {result.reason} {fallback_reason}"
        urls = list(
            dict.fromkeys(
                str(result.sources[e.source - 1].url) for e in result.evidence
            )
        )
        # No source material, response bodies, prompts or user identifiers.
        repair = "none"
        if editor.revision is not None:
            repair = "shorten" if editor.to_shorten is not None else "revise"
        logger.info(
            "Generation genre=%s status=%s repair=%s chars=%d limit=%d tokens=%d",
            req.post_type,
            result.status,
            repair,
            len(result.text),
            req.max_chars,
            model.tokens,
        )
        result.genre = req.post_type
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
