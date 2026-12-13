"""One private menu per bot and user, including when polling and worker run separately."""

import asyncio
import logging
import time
from collections import defaultdict
from contextlib import asynccontextmanager, suppress

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardButton
from aiogram.utils.formatting import Text
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from .db import Panel, now

log = logging.getLogger(__name__)
TRANSIENT = (TelegramNetworkError, TelegramServerError, TimeoutError)


async def discard(bot, uid, message_id):
    # Telegram may no longer allow deletion (for example after 48 hours).
    if message_id:
        with suppress(TelegramAPIError, TimeoutError):
            await bot.delete_message(uid, message_id, request_timeout=2)


class LocalPanels:
    """Single-process UI and worker share a lock and one panel per owner."""

    def __init__(self):
        self.locks = defaultdict(asyncio.Lock)
        self.panels = {}

    @asynccontextmanager
    async def __call__(self, store, uid, bot_id):
        key = (uid, bot_id)
        async with self.locks[key]:
            panel = self.panels.pop(key, None)
            if panel is None:
                async with store.session() as session:
                    panel = await session.get(Panel, key)
                if panel is None:
                    panel = Panel(owner=uid, bot=bot_id, busy_until=0)
            # Detached while Telegram is in flight. Failed operations leave
            # no cached state. SQLAlchemy skips writes for unchanged values.
            yield panel
            async with store.session.begin() as session:
                session.add(panel)
            self.panels[key] = panel


@asynccontextmanager
async def exclusive(store, uid, bot_id):
    # Short DB lease instead of holding a SQLite transaction across HTTP.
    key = (Panel.owner == uid, Panel.bot == bot_id)
    for _ in range(60):
        start = time.time_ns()
        lease = start + 90_000_000_000
        async with store.session.begin() as s:
            panel = await s.scalar(
                update(Panel)
                .where(*key, Panel.lease < start)
                .values(lease=lease)
                .returning(Panel)
            )
            if panel is None and not await s.get(Panel, (uid, bot_id)):
                try:
                    async with s.begin_nested():
                        panel = Panel(owner=uid, bot=bot_id, lease=lease)
                        s.add(panel)
                        await s.flush()
                except IntegrityError:
                    panel = None
        if panel:
            break
        await asyncio.sleep(0.1)
    else:
        raise TimeoutError("Экран занят")
    try:
        yield panel
    finally:
        async with store.session.begin() as s:
            await s.execute(
                update(Panel)
                .where(*key, Panel.lease == lease)
                .values(
                    message=panel.message,
                    photo=panel.photo,
                    busy_until=panel.busy_until,
                    pending=panel.pending,
                    lease=0,
                )
            )


async def edit_menu(bot, **kwargs):
    """Replay only the identical edit. False means the old message cannot be edited."""
    for attempt in range(2):
        try:
            await bot.edit_message_text(**kwargs, request_timeout=2)
            return True
        except TelegramBadRequest as err:
            reason = err.message.lower()
            if "message is not modified" in reason:
                # The first edit may have succeeded before we lost the response.
                return True
            if any(
                marker in reason
                for marker in (
                    "message to edit not found",
                    "message can't be edited",
                    "there is no text",
                    "message_id_invalid",
                )
            ):
                return False
            raise
        except TRANSIENT:
            if attempt:
                raise
            await asyncio.sleep(0.2)


async def deliver_menu(bot, uid, content, kb, media, editable):
    if media:
        msg = await bot.send_photo(
            uid, media[0], reply_markup=kb, **content.as_caption_kwargs()
        )
    else:
        kwargs = content.as_kwargs()
        kwargs.update(chat_id=uid, reply_markup=kb, disable_web_page_preview=True)
        if editable and await edit_menu(bot, message_id=editable, **kwargs):
            return editable
        msg = await bot.send_message(**kwargs)
    return msg.message_id


async def present(
    desk, uid, screen, *, source=None, waiting=False, notification=None, timing=None
):
    text, kb, *media = screen
    content = text if isinstance(text, Text) else Text(text)
    bot = desk.bot
    started = time.perf_counter()
    async with desk.panel(desk.store, uid, bot.id) as panel:
        if timing is not None:
            timing["panel"] = time.perf_counter() - started
        if notification and panel.busy_until > now():
            panel.pending = notification
            return
        if panel.pending and kb and not waiting and not notification:
            kb.inline_keyboard.append(
                [
                    InlineKeyboardButton(
                        text="🔔 Новый выпуск", callback_data=f"job:{panel.pending}"
                    )
                ]
            )
        panel.busy_until = now() + 3600 if waiting else 0
        old = panel.message or source
        if source and source != old:
            await discard(bot, uid, source)
        editable = old if not panel.photo and not notification else None
        try:
            message_id = await deliver_menu(bot, uid, content, kb, media, editable)
        except (*TRANSIENT, TelegramRetryAfter) as err:
            # A send may already have reached Telegram. Never repeat it or the action.
            if notification:
                panel.pending = notification
            log.warning(
                "Telegram не подтвердил обновление меню (%s). "
                "После восстановления связи проверь состояние через /start.",
                type(err).__name__,
            )
            return
        if kb and not waiting:
            panel.pending = None
        panel.message = message_id
        panel.photo = message_id if media else None
        if old != panel.message:
            await discard(bot, uid, old)
