"""Inline navigation. The FSM stores only the field awaiting input."""

import os
import re
from contextlib import suppress

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.exc import SQLAlchemyError

from . import menu
from .db import OPTIONS, TEXT_FIELDS, Notice
from .newsroom import gateway


async def prompt(state, action, cid=0, **data):
    await state.set_state("input")
    await state.set_data({"action": action, "cid": cid, **data})
    if action == "add":
        text = "Добавь бота администратором с правом публикации. Пришли @имя, ID вида -100… или перешли пост из своего канала."
    elif action == "edit":
        text = "Пришли новую версию поста целиком. Ссылки на источники останутся."
    elif action == "photo":
        text = "Пришли изображение как фото. Оно будет использоваться в следующих выпусках."
    else:
        text = (
            f"{menu.LABELS[action]} • до {TEXT_FIELDS[action]} знаков\n\n"
            + data["current"]
        )
        if action == "sample":
            text += "\nОтправь «-», чтобы очистить пример."
    return text + "\n\nДля отмены нажми кнопку ниже.", menu.keyboard(
        menu.back(cid) if cid else [("Отмена", "home")]
    )


async def select_option(desk, state, uid, c, field, index, confirmed):
    value = OPTIONS[field][index]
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
            [("Подтверждаю", f"yes:{c.id}:{field}:{index}")], menu.back(c.id)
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
    key = int(parts[0])
    if action == "job":
        j, c = await store.job(uid, key)
        if j.photo:
            await desk.bot.send_photo(uid, j.photo)
        return menu.job_screen(j, c)
    if action in ("confirm", "send", "edit", "reject", "confirmed", "closed"):
        version = int(parts[1])
        j, c = await store.job(uid, key)
        if j.version != version:
            raise Notice("Кнопка устарела. Открой выпуск в меню.")
        if action == "confirm":
            return f"Опубликовать в «{c.title}»?\n\n{j.text}", menu.keyboard(
                [("Да, опубликовать", f"send:{key}:{version}")],
                [("‹ Вернуться", f"job:{key}")],
            )
        if action == "edit":
            return await prompt(state, "edit", c.id, jid=key, version=version)
        if action == "send":
            j = await desk.publish(uid, key, version)
        else:
            j = await desk.change(uid, key, version, action)
        return menu.job_screen(j, c)
    c = await store.channel(uid, key)
    if action == "field":
        field = parts[1]
        if field in TEXT_FIELDS:
            return await prompt(
                state, field, key, current=getattr(c, field) or "Введи новое значение."
            )
        return menu.choices(c, field)
    if action in ("set", "yes"):
        return await select_option(
            desk, state, uid, c, parts[1], int(parts[2]), action == "yes"
        )
    if action == "new":
        await store.enqueue(uid, key)
    elif action == "history":
        jobs = await store.history(key)
        return f"{c.title}  /  Последние выпуски", menu.keyboard(
            *[
                [
                    (
                        f"#{j.id} · {menu.STATUS[j.status]} · {menu.date(j.changed)}",
                        f"job:{j.id}",
                    )
                ]
                for j in jobs
            ],
            menu.back(key),
        )
    elif action == "remove":
        return (
            f"Отключить «{c.title}» и удалить его настройки и историю из базы? Посты в Telegram останутся.",
            menu.keyboard([("Да, отключить", f"drop:{key}")], menu.back(key)),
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
            uid, cid, action, "" if action == "sample" and text == "-" else text
        )
    await state.clear()
    return await menu.channel(desk.store, uid, cid)


def router(desk):
    r = Router()

    @r.message(F.chat.type == ChatType.PRIVATE)
    async def message(m: Message, state: FSMContext):
        try:
            text, kb = await receive(desk, state, m)
        except Notice as err:
            text, kb = str(err) + "\nПопробуй ещё раз или нажми /start.", None
        except (TelegramAPIError, SQLAlchemyError):
            text, kb = (
                "Не удалось выполнить действие. Проверь канал и права бота. /start",
                None,
            )
        await m.answer(text, reply_markup=kb, disable_web_page_preview=True)

    @r.callback_query(F.message.chat.type == ChatType.PRIVATE)
    async def callback(q: CallbackQuery, state: FSMContext):
        with suppress(TelegramAPIError):
            await q.answer()
        if not isinstance(q.message, Message) or not q.data:
            return
        try:
            text, kb = await route(desk, state, q.from_user.id, q.data)
            await q.message.edit_text(
                text, reply_markup=kb, disable_web_page_preview=True
            )
        except Notice as err:
            await q.message.answer(str(err) + "\n/start")
        except TelegramBadRequest as err:
            if "message is not modified" not in err.message:
                await q.message.answer("Проверь права и открой меню заново. /start")
        except (TelegramAPIError, SQLAlchemyError, ValueError, KeyError, IndexError):
            await q.message.answer("Не удалось обновить меню. Проверь историю. /start")

    return r
