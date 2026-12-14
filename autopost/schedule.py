"""Local editorial windows, persisted as UTC timestamps by the queue."""

import itertools
import random
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import POSITION_GENRES
from .core import TYPES

MIX = {
    "мнение": 45,
    "контраргумент": 15,
    "новость": 20,
    "разбор": 10,
    "юмор": 5,
    "сатира": 5,
}
GENRES = (*TYPES, "микс")


def parse_mix(text):
    """Unlisted genres have a zero target. An empty mapping restores the defaults."""
    if text.strip() == "-":
        return {}
    weights = {}
    for line in re.split(r"[,;\n]+", text.strip().lower()):
        match = re.fullmatch(r"(.+?)(?:\s*[:=—]\s*|\s+)(\d{1,3})\s*%?", line.strip())
        if not match or match[1] not in TYPES:
            raise ValueError("Укажи тип и целый процент, например «юмор 30».")
        genre, percent = match[1], int(match[2])
        if genre in weights:
            raise ValueError(f"Жанр «{genre}» указан дважды.")
        weights[genre] = percent
    if sum(weights.values()) != 100:
        raise ValueError(f"Сумма должна быть 100%. Сейчас {sum(weights.values())}%.")
    return {genre: weight for genre, weight in weights.items() if weight}


def active_mix(channel):
    """Keep configured weights intact when a channel has no editorial position."""
    weights = channel.mix_weights or MIX
    if channel.position.strip():
        return weights
    return {g: w for g, w in weights.items() if g not in POSITION_GENRES}


def choose_genre(mode, published, targets=None):
    if mode != "микс":
        return mode
    weights = MIX if targets is None else targets
    counts = Counter(published)
    total = counts.total()
    # Unavailable genres drop out proportionally, without rounding target shares.
    scale = sum(weights.values())
    # On a tie (including the first post), prefer higher weight, then genre order.
    return max(
        (genre for genre in TYPES if weights.get(genre, 0) > 0),
        default=None,
        key=lambda genre: (
            weights[genre] * total - scale * counts[genre],
            weights[genre],
        ),
    )


class ZoneError(ValueError):
    """A configured time zone cannot be used for scheduling."""


def zone(name):
    if name == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        try:
            ZoneInfo("UTC")
        except ZoneInfoNotFoundError:
            raise ZoneError(
                "На сервере нет базы часовых поясов. Установи tzdata и перезапусти бота."
            ) from None
        raise ZoneError("Неизвестный часовой пояс. Пример — Europe/Moscow.") from None


@dataclass(frozen=True)
class Window:
    start: int
    end: int
    genre: str


def parse_windows(value):
    rows = []
    for line in value.strip().splitlines():
        match = re.fullmatch(
            r"(\d\d?):([0-5]\d)\s*[-–—]\s*(\d\d?):([0-5]\d)(?:\s+(.+))?",
            line.strip().lower(),
        )
        if not match:
            raise ValueError("Каждое окно с новой строки. Пример — 08:00-10:00 мнение")
        h, m, k, n = map(int, match.groups()[:4])
        start, end = h * 60 + m, k * 60 + n
        genre = match[5] or ""
        if genre and genre not in GENRES:
            raise ValueError("Неизвестный жанр. Доступны " + ", ".join(GENRES))
        if not start < end <= 1440 or end - start < 10:
            raise ValueError(
                "Минимум 10 минут в пределах суток. Последняя граница — 24:00."
            )
        rows.append(Window(start, end, genre))
    rows.sort(key=lambda w: w.start)
    if not 1 <= len(rows) <= 12 or any(
        a.end > b.start for a, b in itertools.pairwise(rows)
    ):
        raise ValueError("Задай от 1 до 12 непересекающихся окон.")
    return rows


def bounds(day, window, tz):
    midnight = datetime.combine(day, time.min, tz)
    return tuple(
        int((midnight + timedelta(minutes=i)).timestamp())
        for i in (window.start, window.end)
    )


def next_slot(windows, timezone, days, after):
    tz = zone(timezone)
    rows = parse_windows(windows)
    today = datetime.fromtimestamp(after, tz).date()
    for offset in range(15):
        day = today + timedelta(days=offset)
        if (
            days == "будни"
            and day.weekday() > 4
            or days == "выходные"
            and day.weekday() < 5
        ):
            continue
        for row in rows:
            start, end = bounds(day, row, tz)
            # Round-trip local time to exclude nonexistent minutes at DST changes.
            candidates = []
            for stamp in range(max(start, (after // 60 + 1) * 60), end, 60):
                dt = datetime.fromtimestamp(stamp, tz)
                if dt.date() == day and row.start <= dt.hour * 60 + dt.minute < row.end:
                    candidates.append(stamp)
            if candidates:
                return random.choice(candidates)
    raise ValueError("Нет доступных окон в этом часовом поясе.")


def window_at(c, stamp):
    tz = zone(c.zone)
    dt = datetime.fromtimestamp(stamp, tz)
    for row in parse_windows(c.windows):
        if row.start <= dt.hour * 60 + dt.minute < row.end:
            return row.genre or c.post_type, bounds(dt.date(), row, tz)[1]
    raise ValueError("Запуск вне окна")
