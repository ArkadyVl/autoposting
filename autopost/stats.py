"""Owner-scoped feedback in Telegram. Aggregate counts only for the local CLI."""

import asyncio
import os
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import func, select

from .db import Channel, Job, Store
from .schedule import MIX, choose_genre


async def totals(store, owner=None, channel=None):
    query = select(
        Job.status, Job.rating, Job.genre, func.count(), func.sum(Job.tokens)
    ).join(Channel, Job.channel == Channel.id)
    if owner is not None:
        query = query.where(Channel.owner == owner)
    if channel is not None:
        query = query.where(Job.channel == channel)
    async with store.session() as s:
        rows = (
            await s.execute(query.group_by(Job.status, Job.rating, Job.genre))
        ).all()
    states, ratings, genres = Counter(), Counter(), Counter()
    tokens = 0
    for status, rating, genre, count, used in rows:
        states[status] += count
        if rating:
            ratings[rating] += count
        if status == "posted":
            genres[genre or "без жанра"] += count
        tokens += used
    return states, ratings, genres, tokens


async def report(store, owner=None, channel=None):
    targets = {}
    if channel is not None:
        settings = await store.channel(owner, channel)
        targets = settings.mix_weights or MIX
    states, ratings, genres, tokens = await totals(store, owner, channel)
    lines = [
        "📊 Статистика за всё время",
        f"Всего выпусков — {states.total()}",
        f"✅ Опубликовано — {states['posted']}",
        f"⏭️ Пропущено — {states['skipped']}",
        f"❌ Отклонено — {states['rejected']}",
        f"⚠️ Ошибок — {states['failed']}",
        f"🧠 Токены по отчётам API — {tokens}",
        "",
        f"💬 Оценки ({ratings.total()})",
    ]
    lines.extend(f"{reason.capitalize()} — {n}" for reason, n in ratings.most_common())
    if genres or targets:
        lines.append("\n📚 Жанры · постов · доля" + (" · цель" if targets else ""))
        for genre in dict.fromkeys([*targets, *genres]):
            count = genres[genre]
            share = 100 * count / states["posted"] if states["posted"] else 0
            goal = f" · {targets.get(genre, 0)}%" if targets else ""
            lines.append(f"{genre.capitalize()} · {count} · {share:.1f}%{goal}")
    if targets:
        next_genre = choose_genre("микс", genres, targets)
        lines.append(f"\n🎚️ Сейчас микс выбрал бы «{next_genre}».")
    return "\n".join(lines)


async def main():
    load_dotenv(Path.cwd() / ".env", encoding="utf-8-sig")
    store = Store(os.getenv("DATABASE_URL") or "sqlite+aiosqlite:///autopost.db")
    try:
        await store.init()
        print(await report(store))
    finally:
        await store.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
