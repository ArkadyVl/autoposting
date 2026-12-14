"""Inline navigation. The FSM stores only the field awaiting input."""

import asyncio
import logging
import os
import re
import traceback
from contextlib import suppress
from time import perf_counter

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.formatting import Text
from sqlalchemy.exc import SQLAlchemyError

from . import menu
from .core import TYPES
from .db import CLEARABLE_FIELDS, OPTIONS, TEXT_FIELDS, Notice
from .memory import RATINGS
from .newsroom import gateway
from .post import preview
from .screen import discard, present
from .stats import report

log = logging.getLogger(__name__)


def menu_error(data, exc):
    """Log the handler and code location without SQL, credentials or user input."""
    action = data.partition(":")[0]
    if not re.fullmatch("[a-z]{1,16}", action):
        action = "unknown"
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    code = f"{action}/{type(exc).__name__}"
    log.warning("Menu error %s in %s:%d", code, frame.name, frame.lineno)
    if isinstance(exc, SQLAlchemyError):
        hint = "Не удалось обратиться к базе. Проверь подключение и журнал бота."
    elif isinstance(exc, TelegramAPIError):
        hint = "Telegram не подтвердил действие. Проверь доступ к каналу."
    elif isinstance(exc, (IndexError, KeyError)):
        hint = "Кнопка или настройка устарела. Открой меню заново через /start."
    else:
        hint = "Не удалось прочитать параметры меню. Открой его заново через /start."
    if action in ("send", "new"):
        hint += " Проверь историю перед повтором."
    return f"⚠️ {hint}\nКод ошибки — {code}", menu.keyboard([("🔙 Мои каналы", "home")])


async def prompt(state, action, cid=0, **data):
    await state.set_state("input")
    await state.set_data({"action": action, "cid": cid, **data})
    if action == "comment":
        text = "💬 Что изменить? До 300 знаков. Комментарий увидит модель при подготовке следующих постов канала."
    elif action == "add":
        text = "Добавь бота администратором с правом публикации. Пришли @имя, ID вида -100… или перешли пост из своего канала."
    elif action == "edit":
        text = "Пришли новую версию текста без сноски. Бот добавит ссылки сам."
    elif action == "photo":
        text = "Пришли изображение как фото. Оно будет использоваться в следующих выпусках."
    else:
        text = (
            f"{menu.LABELS[action]} • до {TEXT_FIELDS[action]} знаков\n\n"
            + data["current"]
        )
    tips = {
        "topic": "Ключевые слова для поиска. Например, экономика, налоги, ставки и банки.",
        "mix_weights": "Пришли целые проценты одним сообщением, в сумме 100%. Например\nюмор 40\nновость 35\nмнение 25\n\nПропущенные жанры получат 0%. Для сброса отправь «-». Чтобы применить пропорции, выбери тип «Микс» в канале или окне расписания.",
        "zone": "Пришли название из базы IANA, например Europe/Moscow или Asia/Yekaterinburg.",
        "windows": "Замени расписание одним сообщением. От 1 до 12 окон, минимум 10 минут. Жанр можно пропустить. Пример\n08:00-10:00 новость\n13:00-15:00 мнение\n19:00-21:00 микс",
        "voice": "Опиши характер и манеру речи автора. Пример — спокойный скептик, ценит конкретику и самоиронию.",
        "sample": "Пришли свой пост, который тебе нравится по звучанию. Модель получит его как пример стиля. Свои взгляды задай отдельно в «💬 Позиция».",
        "position": (
            "Что ты думаешь по теме канала? Запиши своими словами, с чем согласен, с чем споришь и почему.\n\n"
            "Например, «Для меня вклад хорош, если деньги можно забрать, не потеряв проценты. "
            "Рекламная ставка без условий меня не убеждает».\n\n"
            "Бот передаст текст модели и сможет использовать его в постах. "
            "Без позиции приостановятся только «Мнение» и «Контраргумент»."
        ),
        "notes": "Только реальные эпизоды, которые можно отправить модели и опубликовать. Не добавляй чужие личные данные.",
    }
    if action in tips:
        text += "\n\n" + tips[action]
    if action in CLEARABLE_FIELDS:
        text += "\nОтправь «-», чтобы очистить."
    return text + "\n\nДля отмены нажми кнопку ниже.", menu.keyboard(
        menu.back(cid) if cid else [("🔙 Отмена", "home")]
    )


async def select_option(desk, state, uid, c, field, index, confirmed):
    value = OPTIONS[field][index]
    if field == "author_preset":
        if c.author_preset != value:
            await desk.store.configure(uid, c.id, field, value)
            c.author_preset = value
        return menu.section(c, "author")
    if field == "image" and value == "photo":
        return await prompt(state, "photo", c.id)
    if field == "personal":
        c.personal = value
        try:
            gateway(None, c)
        except RuntimeError:
            raise Notice(
                "Профиль не настроен. Проверь переменные на сервере."
            ) from None
    if field == "image" and value == "ai" and not os.getenv("IMAGE_API_KEY"):
        raise Notice("Генерация изображений отключена на сервере.")
    if not confirmed and (
        (field == "auto" and value) or (field == "image" and value in ("ai", "article"))
    ):
        warnings = {
            "auto": "Бот будет публиковать одобренные моделью материалы по расписанию без твоей проверки.",
            "ai": "Каждая генерация обложки оплачивается отдельно через OpenAI.",
            "article": "Фото из статьи может быть защищено авторским правом. Выбирай этот режим только при наличии прав.",
        }
        return warnings.get(
            str(value), warnings["auto"]
        ) + f"\n\nКанал • {c.title}", menu.keyboard(
            [("✅ Подтверждаю", f"yes:{c.id}:{field}:{index}")], menu.back(c.id)
        )
    await desk.store.configure(uid, c.id, field, value)
    return await menu.channel(desk.store, uid, c.id)


async def route(desk, state, uid, data):
    if uid not in desk.allowed:
        raise Notice("Нет доступа.")
    await state.clear()
    store = desk.store
    action, *parts = data.split(":")
    if action == "home":
        return await menu.home(store, uid, int(parts[0]) if parts else 0)
    if action == "add":
        return await prompt(state, "add")
    if action == "stats":
        cid = int(parts[0]) if parts else None
        return await report(store, uid, cid), menu.keyboard(
            menu.fields(cid, "mix_weights", "position") if cid else [],
            menu.back(cid) if cid else [("🔙 Мои каналы", "home")],
        )
    if action in JOB_ACTIONS:
        return await job_action(desk, state, uid, action, parts)
    return await channel_action(desk, state, uid, action, parts)


JOB_ACTIONS = {
    "read",
    "genre",
    "job",
    "cover",
    "dislike",
    "vote",
    "confirm",
    "send",
    "edit",
    "reject",
    "confirmed",
    "closed",
}


async def job_action(desk, state, uid, action, parts):
    store = desk.store
    key = int(parts[0])
    j, c = await store.job(uid, key)
    if action == "read":
        if j.status != "posted":
            raise Notice("Публикация недоступна.")
        return j.text, menu.keyboard(
            [("🔙 К памяти", f"memory:{c.id}:{int(parts[1])}")]
        )
    if action in ("job", "cover", "dislike", "vote"):
        if action == "cover" and j.photo:
            post = preview(j, c)
            return (
                post if 0 < len(post) <= 1024 else f"🖼 {c.title} · #{j.id}",
                menu.keyboard([("🔙 К выпуску", f"job:{key}")]),
                j.photo,
            )
        if action == "dislike":
            return menu.rating_screen(j)
        if action == "vote":
            rating = RATINGS[int(parts[1])]
            if rating == "другое":
                return await prompt(state, "comment", c.id, jid=key)
            await store.rate(uid, key, rating)
            j, c = await store.job(uid, key)
        return menu.job_screen(j, c)

    version = int(parts[1])
    if j.version != version:
        raise Notice("Кнопка устарела. Открой выпуск в меню.")
    if action == "genre":
        if j.status != "posted":
            raise Notice("Уточнить жанр можно после публикации.")
        if len(parts) == 2:
            return menu.genre_screen(j)
        genre = tuple(TYPES)[int(parts[2])]
        return menu.job_screen(await store.relabel(uid, key, version, genre), c)
    if action == "confirm":
        question = Text(f"Опубликовать в «{c.title}»?\n\n", preview(j, c))
        if len(question) > 4096:
            raise Notice("Сократи текст перед публикацией.")
        return question, menu.keyboard(
            [("✅ Да, опубликовать", f"send:{key}:{version}")],
            [("🔙 Вернуться", f"job:{key}")],
        )
    if action == "edit":
        return await prompt(state, "edit", c.id, jid=key, version=version)
    if action == "send":
        j = await desk.publish(uid, key, version)
    else:
        j = await desk.change(uid, key, version, action)
    return menu.job_screen(j, c)


async def channel_action(desk, state, uid, action, parts):
    store = desk.store
    key = int(parts[0])
    if action == "channel":
        return await menu.channel(store, uid, key)
    if action == "new":
        await store.enqueue(uid, key)
        return await menu.channel(store, uid, key)
    c = await store.channel(uid, key)
    if action == "memory":
        return menu.memory_screen(
            c, await store.history(c.id, posted=True), int(parts[1])
        )
    if action in ("schedule", "author", "content"):
        return menu.section(c, action)
    if action == "resume":
        await store.configure(uid, key, "windows", c.windows)
        return await menu.channel(store, uid, key)
    if action == "field":
        field = parts[1]
        if field in TEXT_FIELDS:
            current = menu.mix_lines(c) if field == "mix_weights" else getattr(c, field)
            return await prompt(
                state, field, key, current=current or "Введи новое значение."
            )
        return menu.choices(c, field)
    if action in ("set", "yes"):
        return await select_option(
            desk, state, uid, c, parts[1], int(parts[2]), action == "yes"
        )
    if action == "history":
        page = max(0, int(parts[1])) if len(parts) > 1 else 0
        jobs, more = await store.issue_list(uid, key, page)
        return menu.history_screen(c, jobs, page, more)
    elif action == "remove":
        return (
            f"Отключить «{c.title}» и удалить его настройки и историю из базы? Посты в Telegram останутся.",
            menu.keyboard([("🗑 Да, отключить", f"drop:{key}")], menu.back(key)),
        )
    elif action == "drop":
        await store.disconnect(uid, key)
        return await menu.home(store, uid)
    return await menu.channel(store, uid, key)


async def receive(desk, state, m):
    uid = m.from_user.id
    if uid not in desk.allowed:
        return (
            f"Твой Telegram ID — {uid}. Для доступа добавь его в ALLOWED_USER_IDS на сервере и перезапусти бота.",
            None,
        )
    text = (m.text or "").strip()
    data = await state.get_data()
    if not data or text.startswith("/"):
        await state.clear()
        return await menu.home(desk.store, uid)
    action = data["action"]
    cid = data["cid"]
    if action == "add":
        forwarded = getattr(m.forward_origin, "chat", None)
        if forwarded:
            handle = forwarded.id
        elif re.fullmatch(r"-100\d{5,16}", text):
            handle = int(text)
        elif re.fullmatch(r"@[A-Za-z0-9_]{4,32}", text):
            handle = text
        else:
            raise Notice("Пришли @имя, ID или пересланный пост из канала.")
        c = await desk.connect(uid, handle)
        cid = c.id
    elif action == "comment":
        if not text:
            raise Notice("Нужен текст комментария.")
        await desk.store.rate(uid, data["jid"], "другое", text)
        await state.clear()
        return menu.job_screen(*await desk.store.job(uid, data["jid"]))
    elif action == "edit":
        j = await desk.change(uid, data["jid"], data["version"], "edit", text)
        await state.clear()
        return menu.job_screen(j, await desk.store.channel(uid, cid))
    else:
        if action == "photo":
            if not m.photo:
                raise Notice("Ожидаю фотографию.")
            text = m.photo[-1].file_id
        if not text:
            raise Notice("Нужно текстовое сообщение.")
        await desk.store.configure(
            uid,
            cid,
            action,
            "" if action in CLEARABLE_FIELDS and text == "-" else text,
        )
    await state.clear()
    if action == "mix_weights":
        return menu.choices(await desk.store.channel(uid, cid), "post_type")
    return await menu.channel(desk.store, uid, cid)


async def acknowledge(q, timing):
    start = perf_counter()
    with suppress(TelegramAPIError, TimeoutError):
        async with asyncio.timeout(2):
            await q.answer()
    timing["ack"] = perf_counter() - start


def router(desk):
    r = Router()

    @r.message(F.chat.type == ChatType.PRIVATE)
    async def message(m: Message, state: FSMContext):
        uid = m.from_user.id
        editing = bool(await state.get_state())
        try:
            screen = await receive(desk, state, m)
        except Notice as err:
            screen = (
                f"⚠️ {err}\nПопробуй ещё раз.",
                menu.keyboard([("🔙 Отмена", "home")]),
            )
        except (TelegramAPIError, SQLAlchemyError):
            screen = (
                "⚠️ Не удалось выполнить действие. Проверь канал и права бота.",
                menu.keyboard([("🔙 Мои каналы", "home")]),
            )
        finally:
            if editing or (m.text or "").startswith("/"):
                await discard(desk.bot, uid, m.message_id)
        if uid not in desk.allowed:
            await m.answer(screen[0])
            return
        await present(desk, uid, screen, waiting=bool(await state.get_state()))

    @r.callback_query(F.message.chat.type == ChatType.PRIVATE)
    async def callback(q: CallbackQuery, state: FSMContext):
        # Telegram can acknowledge the tap while the panel is being rendered.
        started = perf_counter()
        timing = {}
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(acknowledge(q, timing))
            await handle_callback(q, state, timing)
        elapsed = (perf_counter() - started) * 1000
        if elapsed >= 500 or os.getenv("PROFILE_UI") == "1":
            action = (q.data or "").partition(":")[0]
            stages = " ".join(
                f"{key}={seconds * 1000:.1f}ms" for key, seconds in timing.items()
            )
            log.info(
                "UI action=%s %s total=%.1fms",
                action if re.fullmatch("[a-z]{1,16}", action) else "unknown",
                stages,
                elapsed,
            )

    async def handle_callback(q, state, timing):
        if (
            not isinstance(q.message, Message)
            or not q.data
            or q.from_user.id not in desk.allowed
        ):
            return
        uid = q.from_user.id
        started = perf_counter()
        try:
            screen = await route(desk, state, uid, q.data)
        except Notice as err:
            screen = (f"⚠️ {err}", menu.keyboard([("🔙 Мои каналы", "home")]))
        except (
            TelegramAPIError,
            SQLAlchemyError,
            ValueError,
            KeyError,
            IndexError,
        ) as err:
            screen = menu_error(q.data, err)
        timing["route"] = perf_counter() - started
        display = perf_counter()
        await present(
            desk,
            uid,
            screen,
            source=q.message.message_id,
            timing=timing,
            waiting=bool(await state.get_state()),
        )

        timing["display"] = perf_counter() - display - timing["panel"]

    return r
