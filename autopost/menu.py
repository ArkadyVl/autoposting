"""Private Telegram screens shared by polling and worker notifications."""

import os
from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.formatting import Text

from .contracts import POSITION_GENRES
from .core import TYPES
from .db import OPTIONS
from .memory import RATINGS, Memory
from .post import other_sources, preview
from .presets import BLOG_EXAMPLE, LIVE_BLOG, PRESETS, STANDARD
from .schedule import MIX, ZoneError, active_mix, zone

LABELS = {
    "topic": "🎯 Тематика канала",
    "audience": "👥 Аудитория",
    "language": "🌍 Язык",
    "style": "✍️ Стиль",
    "sample": "📖 Пример поста",
    "post_type": "📚 Тип поста",
    "mix_weights": "⚖️ Пропорции микса",
    "interval": "⏱ Интервал",
    "hours": "🗞 Свежесть",
    "max_chars": "📏 Длина",
    "image": "🖼 Обложка",
    "personal": "🧠 Профиль ИИ",
    "auto": "🚀 Публикация",
    "voice": "🎭 Характер",
    "position": "💬 Позиция",
    "author_preset": "🎛️ Готовые сеты",
    "notes": "📓 Из жизни",
    "profanity": "🌶 Лексика",
    "zone": "🌐 Часовой пояс",
    "days": "📅 Дни недели",
    "windows": "🕰 Окна публикаций",
}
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
    "микс": "🎚️",
    "пропустить": "⏭️",
}
IMAGES = {
    "none": "Без фото",
    "article": "Из статьи",
    "photo": "Моё фото",
    "ai": "ИИ • платно",
}
STATUS = {
    "queued": "⏳ В очереди",
    "writing": "✍️ Готовится",
    "draft": "📝 Черновик",
    "review": "🔎 Нужна проверка",
    "sending": "📤 Отправляется",
    "uncertain": "⚠️ Проверь доставку",
    "posted": "✅ Опубликован",
    "rejected": "❌ Отклонён",
    "failed": "⚠️ Ошибка",
    "skipped": "⏭️ Пропущен",
    "closed": "🔒 Закрыт",
}
RATING_ICONS = ("👍", "🥱", "🤖", "🎯", "😂", "📏", "❌", "💭", "💬")


def keyboard(*rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=name, callback_data=data) for name, data in row]
            for row in rows
            if row
        ]
    )


def back(cid):
    return [("🔙 К каналу", f"channel:{cid}")]


def fields(cid, *names):
    return [(LABELS[name], f"field:{cid}:{name}") for name in names]


def mix_lines(c):
    return "\n".join(
        f"{genre} {percent}%" for genre, percent in (c.mix_weights or MIX).items()
    )


def value_label(field, value):
    if field == "author_preset":
        return PRESETS[value]
    if field == "auto":
        return "Автоматически" if value else "С проверкой"
    if field == "personal":
        return "Личный" if value else "Сервис"
    if field == "image":
        return IMAGES[value]
    if field == "interval":
        if value == -1:
            return "По окнам"
        return f"Каждые {value} ч" if value else "Выключено"
    if field == "hours":
        return f"{value} ч"
    return str(value).capitalize()


def clock(name):
    # Display fallback only. Never change the zone used to schedule a post.
    try:
        return zone(name), name
    except ZoneError as err:
        return zone("UTC"), f"UTC ⚠️ Пояс {name} недоступен. {err}"


def date(stamp, tz):
    return datetime.fromtimestamp(stamp, tz).strftime("%d.%m %H:%M")


async def home(store, owner, page=0):
    page = max(0, page)
    channels, more = await store.channel_page(owner, page)
    if page and not channels:
        return await home(store, owner)
    rows = [
        [(f"{'🟢' if c.interval else '⏸️'} {c.title[:42]}", f"channel:{c.id}")]
        for c in channels
    ]
    nav = []
    if page:
        nav.append(("⬅️ Назад", f"home:{page - 1}"))
    if more:
        nav.append(("➡️ Далее", f"home:{page + 1}"))
    return (
        "📢 AutoPost  •  Мои каналы\n\n"
        + (
            "🟢 По расписанию    ⏸️ Вручную"
            if channels
            else "Добавь бота в канал администратором с правом публикации. Затем подключи канал."
        ),
        keyboard(
            *rows,
            nav,
            [("➕ Подключить канал", "add")],
            [("📊 Моя статистика", "stats")],
        ),
    )


async def channel(store, owner, cid):
    c, active_id, status = await store.overview(owner, cid)
    limit = min(950, c.max_chars) if c.image != "none" else c.max_chars
    text = (
        f"📢 {c.title}\n\n🎯 {c.topic or 'Задай тематику первого выпуска'}\n"
        f"{GENRE_ICON.get(c.post_type, '📚')} {c.post_type.capitalize()} · {c.language} · до {limit} зн.\n"
        f"🖼 {IMAGES[c.image]} · 🗞 {c.hours} ч\n\n"
        f"🚀 {value_label('auto', c.auto)}\n🕒 Расписание · {value_label('interval', c.interval)}"
    )
    if c.due:
        tz, label = clock(c.zone)
        text += f"\nСледующий запуск {date(c.due, tz)} · {label}"
    if c.author_preset != STANDARD:
        text += f"\n🎛️ {PRESETS[c.author_preset]}"
    if active_id:
        text += "\nПока выпуск открыт, следующие запуски пропускаются."
        top = (f"{STATUS[status]}  #{active_id}", f"job:{active_id}")
    elif c.topic and (
        (c.post_type in POSITION_GENRES and not c.position.strip())
        or (c.post_type == "микс" and not active_mix(c))
    ):
        text += "\nДля выбранного жанра нужна позиция автора."
        top = ("💬 Задать позицию", f"field:{cid}:position")
    elif c.topic:
        top = ("📝 Создать черновик", f"new:{cid}")
    else:
        top = ("🎯 Задать тематику", f"field:{cid}:topic")
    return text, keyboard(
        [top],
        fields(cid, "topic", "post_type"),
        [("🎭 Автор", f"author:{cid}"), ("⚙️ Контент", f"content:{cid}")],
        [("🕒 Расписание", f"schedule:{cid}"), *fields(cid, "auto")],
        [("📜 История", f"history:{cid}"), ("📊 Статистика", f"stats:{cid}")],
        [("🔙 Мои каналы", "home"), ("🗑 Отключить", f"remove:{cid}")],
    )


def section(c, action):
    cid = c.id
    if action == "author":
        text = (
            f"🎭 Автор  •  {c.title}\n🎛️ Сет — {PRESETS[c.author_preset]}\n\n"
            f"👥 {c.audience}\n✍️ {c.style}\n🎭 {c.voice or 'Характер не задан'}\n"
            f"🌶 Лексика — {c.profanity}\n📖 Пример — {'добавлен' if c.sample else 'нет'}\n"
            f"📓 Заметки — {'добавлены' if c.notes else 'нет'}\n"
            f"💬 Позиция — {c.position or 'не задана'}"
        )
        rows = [
            fields(cid, "author_preset", "position"),
            fields(cid, "voice", "style"),
            fields(cid, "audience", "profanity"),
            fields(cid, "sample", "notes"),
        ]
    elif action == "content":
        prefix = f"PERSONAL_{c.owner}_" if c.personal else ""
        provider = os.getenv(prefix + "PROVIDER", "—" if c.personal else "groq")
        model = os.getenv(
            prefix + "MODEL", "—" if c.personal else "openai/gpt-oss-120b"
        )
        text = (
            f"⚙️ Контент  •  {c.title}\n\n🌍 {c.language} · до {c.max_chars} зн.\n"
            f"🖼 {IMAGES[c.image]} · 🗞 {c.hours} ч\n"
            f"🧠 {value_label('personal', c.personal)} · {provider[:32]}\n{model[:100]}"
        )
        rows = [
            fields(cid, "language", "max_chars"),
            fields(cid, "hours", "image"),
            fields(cid, "personal"),
        ]
    else:
        tz, label = clock(c.zone)
        text = (
            f"🕒 Расписание  •  {c.title}\n\n{value_label('interval', c.interval)} · {label}\n"
            f"Окна ({c.days})\n{c.windows or 'Пока нет окон'}\n\n"
            "Окна и фиксированный интервал заменяют друг друга. Дни недели действуют только для окон."
        )
        if c.due:
            text += f"\nСледующий запуск {date(c.due, tz)}"
        rows = [
            fields(cid, "windows"),
            fields(cid, "zone", "days"),
            fields(cid, "interval"),
        ]
        if c.windows and c.interval != -1:
            rows.append([("▶️ Включить сохранённые окна", f"resume:{cid}")])
        if c.interval:
            rows.append([("⏸️ Остановить", f"set:{cid}:interval:0")])
    return text, keyboard(*rows, back(cid))


def option_rows(field, options, current, action):
    buttons = []
    for i, v in enumerate(options):
        icon = "✅" if current == v else GENRE_ICON.get(v, LABELS[field].split()[0])
        buttons.append((f"{icon} {value_label(field, v)}", f"{action}:{i}"))
    return [buttons[i : i + 2] for i in range(0, len(buttons), 2)]


def genre_screen(j):
    rows = option_rows("post_type", TYPES, j.genre, f"genre:{j.id}:{j.version}")
    return (
        f"📚 Какой жанр у выпуска #{j.id}?\n\nИзменятся статистика и выбор микса. Текст в канале останется прежним.",
        keyboard(*rows, [("🔙 К выпуску", f"job:{j.id}")]),
    )


def choices(c, field):
    rows = option_rows(field, OPTIONS[field], getattr(c, field), f"set:{c.id}:{field}")
    if field == "author_preset":
        text = (
            f"🎛️ Готовые сеты  •  {c.title}\n\n"
            "📝 Обычный — длина и подача зависят от жанра. Эмодзи по смыслу.\n\n"
            "💬 Живой блог — разговор с читателем. К новости бывает достаточно одной реплики, "
            "в разборе можно углубиться в детали. Эмодзи по ситуации.\n\n"
            f"Пример из «Живого блога»\n{BLOG_EXAMPLE}\n\n"
            "Сет действует на новые выпуски этого канала. Твои настройки автора сохранятся."
        )
        return text, keyboard(*rows, [("🔙 К автору", f"author:{c.id}")])
    notes = {
        "image": "Используй только изображения с разрешением. Подпись до 950 знаков.",
        "auto": "Ручной запуск всегда создаёт черновик. Автопубликация действует только по расписанию.",
        "interval": "Первый запуск через выбранный интервал. Заменяет окна.",
        "personal": "Личный профиль настраивается на сервере. Никогда не присылай ключи боту.",
        "post_type": (
            "Все жанры опираются на свежие источники. Жанр в окне расписания имеет приоритет.\n\n"
            "💭 Мнение и 🔥 Контраргумент требуют позиции автора. "
            + (
                "Позиция задана."
                if c.position
                else "Пока её нет, микс делит их доли между остальными жанрами пропорционально."
            )
            + "\n\n🎚️ Микс выбирает жанр с наибольшим отставанием от цели. Сохранённые доли\n"
            + mix_lines(c)
        ),
        "profanity": "«Иногда» допускает мат по ситуации. «Крепко» просит одно уместное выражение без цензуры. Для деликатных тем остаётся сдержанный тон.",
        "days": "Выбери дни для окон. Фиксированный интервал не изменится.",
    }
    return LABELS[field] + "\n\n" + notes.get(field, "Выбери вариант."), keyboard(
        *rows,
        fields(c.id, "mix_weights", "position") if field == "post_type" else [],
        back(c.id),
    )


def page_buttons(action, page, more):
    buttons = []
    if page:
        buttons.append(("⬅️ Новее", f"{action}:{page - 1}"))
    if more:
        buttons.append(("➡️ Раньше", f"{action}:{page + 1}"))
    return buttons


def memory_screen(c, history, page):
    index = Memory(history).index
    page = max(0, min(page, max(0, (len(index) - 1) // 6)))
    window = index[page * 6 : page * 6 + 6]
    lines = [
        f"🧠 Память • {c.title}",
        "Эти выжимки доступны автору. Нажми номер, чтобы открыть полный текст.",
    ]
    if not window:
        lines.append("Здесь появятся посты, опубликованные через бота.")
    lines.extend(
        f"📌 #{item['id']}  ·  {item['date']}\n{item['summary']}" for item in window
    )
    entries = [(f"📖 #{item['id']}", f"read:{item['id']}:{page}") for item in window]
    nav = page_buttons(f"memory:{c.id}", page, (page + 1) * 6 < len(index))
    return "\n\n".join(lines), keyboard(entries[:3], entries[3:], nav, back(c.id))


def history_label(job):
    if job.status == "posted" and job.genre:
        return f"✅ {job.genre.capitalize()}"
    if job.status not in {"failed", "skipped"} or not job.reason:
        return STATUS[job.status]
    icon = STATUS[job.status].split()[0]
    reason = job.reason.removeprefix("Резервная колонка. ")
    # Old jobs stored ambiguous messages. Don't infer which check failed.
    for prefix, label in (
        ("Лимит длины или посторонняя", "Длина или ссылка"),
        ("Источник или выдержка", "Источник или цитата"),
        ("Колонка — неверный формат", "Формат колонки"),
        ("Автор колонки —", "Ответ автора колонки"),
        ("Редактор колонки —", "Проверка колонки"),
        ("Текст слишком длинный", "Превышена длина"),
        ("Цитата №", "Цитата не найдена"),
        ("Нет источника №", "Неверный источник"),
        ("Для дайджеста", "Мало источников"),
        ("Свежих материалов", "Нет свежих новостей"),
    ):
        if reason.startswith(prefix):
            return f"{icon} {label}"
    summary = " ".join(reason.partition(". ")[0].split()).rstrip(".")
    if len(summary) > 24:
        summary = summary[:23].rsplit(" ", 1)[0] + "…"
    return f"{icon} {summary}"


def history_screen(c, jobs, page, more):
    tz, timezone = clock(c.zone)
    rows = []
    for j in jobs:
        label = history_label(j)
        rows.append([(f"{label} · #{j.id} · {date(j.changed, tz)}", f"job:{j.id}")])
    return f"📜 {c.title}\nИстория · стр. {page + 1} · {timezone}", keyboard(
        [("🧠 Память канала", f"memory:{c.id}:0")],
        *rows,
        page_buttons(f"history:{c.id}", page, more),
        back(c.id),
    )


def rating_screen(j):
    buttons = [
        (f"{RATING_ICONS[i]} {r.capitalize()}", f"vote:{j.id}:{i}")
        for i, r in enumerate(RATINGS)
        if i
    ]
    return "👎 Что изменить в следующих постах?", keyboard(
        *(buttons[i : i + 2] for i in range(0, len(buttons), 2)),
        [("🔙 К выпуску", f"job:{j.id}")],
    )


def job_screen(j, c):
    tz, timezone = clock(c.zone)
    token = f"{j.id}:{j.version}"
    rows = []
    if j.status in ("draft", "review"):
        rows = [
            [("✅ Опубликовать", "confirm:" + token), ("✏️ Изменить", "edit:" + token)],
            [("❌ Отклонить", "reject:" + token)],
        ]
    elif j.status == "uncertain":
        rows = [
            [("✅ Уже опубликован", "confirmed:" + token)],
            [("🗑 Нет в канале • закрыть", "closed:" + token)],
        ]
    elif j.status == "posted":
        rows = [[("📚 Уточнить жанр", "genre:" + token)]]
    elif j.active:
        rows = [[("🔄 Обновить", f"job:{j.id}")]]
    if j.photo:
        rows.append([("🖼 Обложка", f"cover:{j.id}")])
    if j.text and j.status in ("draft", "review", "posted", "rejected"):
        rows.append(
            [("👍 Нравится", f"vote:{j.id}:0"), ("👎 Не нравится", f"dislike:{j.id}")]
        )
    info = f"{STATUS[j.status]}  #{j.id}  •  {c.title}\n{date(j.changed, tz)} {timezone} · {j.tokens} токенов"
    if j.genre:
        info += "\n📚 " + j.genre.capitalize()
    if j.author_preset == LIVE_BLOG:
        info += " · " + PRESETS[j.author_preset]
    if j.rating:
        info += "\n💬 Твоя оценка — " + j.rating
    if j.reason:
        info += "\n\n" + j.reason[:500]
    if j.active and j.revision != c.revision:
        info += "\nНастройки изменились после создания выпуска."
    markup = keyboard(*rows, back(c.id))
    if not j.text:
        return info, markup
    post = preview(j, c)
    card = Text(info, other_sources(j.urls), "\n\n", post)
    if len(card) > 4096:
        card = Text(f"#{j.id} • {STATUS[j.status]}\n\n", post)
    if len(card) > 4096:
        return (
            "Текст слишком длинный для предпросмотра. Сократи его перед отправкой.",
            markup,
        )
    return card, markup


async def notify(desk, j, c):
    from .screen import present

    await present(desk, c.owner, job_screen(j, c), notification=j.id)
