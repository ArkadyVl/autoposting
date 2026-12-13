"""Private Telegram screens shared by polling and worker notifications."""

import os
from datetime import UTC, datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .db import OPTIONS
from .desk import links

LABELS = {
    "topic": "Тема",
    "audience": "Аудитория",
    "language": "Язык",
    "style": "Стиль",
    "sample": "Пример текста",
    "post_type": "Тип поста",
    "interval": "Расписание",
    "hours": "Свежесть",
    "max_chars": "Длина",
    "image": "Обложка",
    "personal": "Профиль ИИ",
    "auto": "Публикация",
}
IMAGES = {
    "none": "Без фото",
    "article": "Из статьи",
    "photo": "Моё фото",
    "ai": "ИИ • платно",
}
STATUS = {
    "queued": "В очереди",
    "writing": "Готовится",
    "draft": "Черновик",
    "review": "Нужна проверка",
    "sending": "Отправляется",
    "uncertain": "Проверь доставку",
    "posted": "Опубликован",
    "rejected": "Отклонён",
    "failed": "Ошибка",
    "skipped": "Пропущен",
    "closed": "Закрыт",
}


def keyboard(*rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=name, callback_data=data) for name, data in row]
            for row in rows
            if row
        ]
    )


def back(cid):
    return [("‹ К каналу", f"channel:{cid}")]


def value_label(field, value):
    if field == "auto":
        return "Автоматически" if value else "С проверкой"
    if field == "personal":
        return "Личный" if value else "Сервис"
    if field == "image":
        return IMAGES[value]
    if field == "interval":
        return f"Каждые {value} ч" if value else "Выключено"
    if field == "hours":
        return f"{value} ч"
    return str(value).capitalize()


def date(stamp):
    return datetime.fromtimestamp(stamp, UTC).strftime("%d.%m %H:%M UTC")


async def home(store, owner, page=0):
    channels = await store.channels(owner)
    page = min(max(0, page), max(0, (len(channels) - 1) // 8))
    rows = [
        [(f"{'●' if c.interval else '○'}  {c.title[:42]}", f"channel:{c.id}")]
        for c in channels[page * 8 : page * 8 + 8]
    ]
    nav = []
    if page:
        nav.append(("‹", f"home:{page - 1}"))
    if (page + 1) * 8 < len(channels):
        nav.append(("›", f"home:{page + 1}"))
    return (
        "AutoPost  /  Мои каналы\n\n"
        + (
            "●  Расписание активно"
            if channels
            else "Добавь бота в канал администратором с правом публикации. Затем подключи канал."
        ),
        keyboard(*rows, nav, [("＋ Подключить канал", "add")]),
    )


async def channel(store, owner, cid):
    c = await store.channel(owner, cid)
    history = await store.history(c.id)
    active = next((j for j in history if j.active), None)
    prefix = f"PERSONAL_{owner}_" if c.personal else ""
    provider = os.getenv(prefix + "PROVIDER", "—" if c.personal else "groq")
    model = os.getenv(prefix + "MODEL", "—" if c.personal else "openai/gpt-oss-120b")
    limit = min(950, c.max_chars) if c.image != "none" else c.max_chars
    text = f"{c.title}\n\n{c.topic or 'Задай тему первого выпуска'}\n{c.post_type.capitalize()} · {c.language} · до {limit} зн.\n\nАудитория — {c.audience}\nСтиль — {c.style}\nПример — {'добавлен' if c.sample else 'нет'}\nМатериалы за {c.hours} ч\nОбложка — {IMAGES[c.image]}\nИИ — {value_label('personal', c.personal)} · {provider[:32]}\n{model[:100]}\n\n{value_label('auto', c.auto)} · {value_label('interval', c.interval)}"
    if c.due:
        text += "\nСледующий запуск " + date(c.due)
    if active:
        text += "\nПока выпуск открыт, новые запуски пропускаются."
        top = (f"#{active.id}  •  {STATUS[active.status]}", f"job:{active.id}")
    elif c.topic:
        top = ("✦ Создать черновик", f"new:{cid}")
    else:
        top = ("Задать тему", f"field:{cid}:topic")
    rows = [
        [(LABELS[f], f"field:{cid}:{f}") for f in pair]
        for pair in (
            ("topic", "post_type"),
            ("audience", "style"),
            ("language", "sample"),
            ("hours", "max_chars"),
            ("image", "personal"),
            ("interval", "auto"),
        )
    ]
    return text, keyboard(
        [top],
        *rows,
        [("История", f"history:{cid}"), ("Отключить", f"remove:{cid}")],
        [("‹ Мои каналы", "home")],
    )


def choices(c, field):
    options = OPTIONS[field]
    buttons = [
        (
            ("✓ " if getattr(c, field) == v else "") + value_label(field, v),
            f"set:{c.id}:{field}:{i}",
        )
        for i, v in enumerate(options)
    ]
    notes = {
        "image": "Только с правами на изображение. Фото из статьи берётся из og:image. Для ИИ нужен отдельный ключ. Подпись до 950 знаков.",
        "auto": "Ручной запуск всегда создаёт черновик. Автопубликация действует только по расписанию.",
        "interval": "Первый запуск через выбранный интервал. Для паузы выбери «Выключено».",
        "personal": "Личный профиль настраивается на сервере. Никогда не присылай ключи боту.",
    }
    return LABELS[field] + "\n\n" + notes.get(field, "Выбери вариант."), keyboard(
        *(buttons[i : i + 2] for i in range(0, len(buttons), 2)), back(c.id)
    )


def job_screen(j, c):
    token = f"{j.id}:{j.version}"
    rows = []
    if j.status in ("draft", "review"):
        rows = [
            [("Опубликовать…", "confirm:" + token), ("Изменить", "edit:" + token)],
            [("Отклонить", "reject:" + token)],
        ]
    elif j.status == "uncertain":
        rows = [
            [("Уже опубликован", "confirmed:" + token)],
            [("Нет в канале • закрыть", "closed:" + token)],
        ]
    elif j.active:
        rows = [[("Обновить", f"job:{j.id}")]]
    info = f"{c.title}  /  #{j.id}  •  {STATUS[j.status]}\n{date(j.changed)} · {j.tokens} токенов"
    if j.reason:
        info += "\n\n" + j.reason[:500]
    if j.active and j.revision != c.revision:
        info += "\nНастройки изменились после создания выпуска."
    if j.text:
        # Keep the complete draft visible, even after a long manual edit.
        if len(info) + len(j.text) > 4090:
            info = f"#{j.id} • {STATUS[j.status]}"
        info += "\n\n" + j.text
    markup = keyboard(*rows, back(c.id))
    sources = links(j.urls)
    if sources:
        markup.inline_keyboard.extend(sources.inline_keyboard)
    return info, markup


async def notify(desk, j, c):
    text, markup = job_screen(j, c)
    if j.photo and j.active and c.image == "photo":
        await desk.bot.send_photo(c.owner, j.photo)
    await desk.bot.send_message(
        c.owner, text, reply_markup=markup, disable_web_page_preview=True
    )
