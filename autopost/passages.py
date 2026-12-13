"""Exact citation lookup within the current issue's numbered sources."""

from urllib.parse import urlsplit

from .core import ReplyError


def chunks(text):
    """Retain contiguous source spans. Prefer sentence breaks over word breaks."""
    text = text.strip()
    while len(text) > 400:
        # Keep a usable last fragment even for a 401-character paragraph.
        end = min(400, len(text) - 15)
        stop = max(text.rfind(mark, 100, end + 1) for mark in (". ", "! ", "? ", "\n"))
        if stop < 0:
            stop = text.rfind(" ", 100, end + 1)
        cut = stop + 1 if 0 <= stop < end else end
        yield text[:cut].strip()
        text = text[cut:].lstrip()
    if text:
        yield text


def numbered_sources(sources):
    indexed = {}
    for number, item in sources.items():
        parts = dict.fromkeys(chunks(item["summary"]))
        if len(item["title"]) >= 15:
            parts[item["title"]] = None
        indexed[number] = {
            "title": item["title"],
            "published": item["published"],
            "domain": urlsplit(item["url"]).hostname,
            "passages": dict(enumerate((p for p in parts if len(p) >= 15), 1)),
        }
    return indexed


def resolve(reply, sources):
    """Expand references before Draft validation. Never guess a nearby passage."""
    if not isinstance(reply, dict) or not isinstance(reply.get("evidence"), list):
        return reply
    evidence = []
    for item in reply["evidence"]:
        if not isinstance(item, dict) or "passage" not in item:
            evidence.append(item)
            continue
        source, passage = item.get("source"), item["passage"]
        if type(source) is not int or type(passage) is not int:
            raise ReplyError("Автор — source и passage должны быть целыми числами.")
        snippet = sources.get(source, {}).get("passages", {}).get(passage)
        if not snippet:
            raise ReplyError(
                "Автор — нет такой пары source и passage. Выбери номера из одного материала."
            )
        if "quote" in item and item["quote"] != snippet:
            raise ReplyError(
                "Автор — цитата расходится с фрагментом. Верни только source и passage."
            )
        evidence.append({"source": source, "quote": snippet})
    return {**reply, "evidence": evidence}
