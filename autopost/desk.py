"""Shared application events. No polling, scheduling loop or UI state here."""

import asyncio
import logging

from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .db import Notice, now
from .editorial import COLUMNS
from .screen import discard

logger = logging.getLogger(__name__)


def links(urls):
    if not urls:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔗 Источник" if len(urls) == 1 else f"🔗 Источник {n}", url=u
                )
            ]
            for n, u in enumerate(urls[:5], 1)
        ]
    )


def fits(text, photo):
    return 0 < len(text.encode("utf-16-le")) // 2 <= (1024 if photo else 4096)


class Desk:
    def __init__(self, store, bot, news, allowed):
        self.store, self.bot, self.news, self.allowed = store, bot, news, allowed

    async def rights(self, owner, chat):
        if owner not in self.allowed:
            raise Notice("Нет доступа.")
        me = await self.bot.get_chat_member(chat, self.bot.id)
        if me.status != ChatMemberStatus.ADMINISTRATOR or not me.can_post_messages:
            raise Notice("Сделай бота администратором с правом публикации.")
        user = await self.bot.get_chat_member(chat, owner)
        if user.status != ChatMemberStatus.CREATOR:
            raise Notice("Управление доступно только владельцу канала.")

    async def connect(self, owner, handle):
        chat = await self.bot.get_chat(handle)
        if chat.type != ChatType.CHANNEL:
            raise Notice("Нужен Telegram-канал.")
        await self.rights(owner, chat.id)
        return await self.store.connect(owner, chat.id, chat.title)

    async def work(self):
        pair = await self.store.claim(self.allowed)
        if not pair:
            return None
        job, c = pair
        try:
            if job.revision != c.revision:
                raise Notice(
                    "Настройки изменились до начала работы. Создай выпуск заново."
                )
            if job.until and job.until <= now():
                return await self.store.transition(
                    job, "skipped", reason="Окно уже завершилось."
                ), c
            await self.rights(c.owner, c.chat)
            c.post_type = job.genre or c.post_type
            preferences = await self.store.feedback(c.owner, c.id)
            history = await self.store.history(c.id, posted=True)
            async with asyncio.timeout(300):
                result, urls, tokens, article_photo = await self.news.write(
                    c, history, preferences
                )
            if not result.text:
                status = "skipped" if result.status == "no_content" else "failed"
                return await self.store.transition(
                    job, status, reason=result.reason[:500], tokens=tokens
                ), c
            genre = c.post_type
            if not urls and genre not in COLUMNS and c.fallback in COLUMNS:
                genre = c.fallback
            status = "draft" if result.status == "ok" else "review"
            reason = result.reason[:500]
            photo = ""
            if c.image != "none":
                try:
                    photo = c.photo
                    if c.image in ("article", "ai"):
                        media = (
                            article_photo
                            if c.image == "article"
                            else await self.news.illustrate(result.text)
                        )
                        if not media:
                            raise Notice("Нет фото")
                        msg = await self.bot.send_photo(
                            c.owner, media, disable_notification=True
                        )
                        photo = msg.photo[-1].file_id
                        await discard(self.bot, c.owner, msg.message_id)
                    if not photo or not fits(result.text, photo):
                        raise Notice("Нет подходящей обложки")
                except Exception as exc:  # noqa: BLE001 - isolate external calls without logging secrets
                    logger.warning(
                        "Cover unavailable for job %s (%s)", job.id, type(exc).__name__
                    )
                    photo = ""
                    status = "review"
                    reason = (
                        "Обложка недоступна. Проверь текст перед отправкой без фото. "
                        + reason
                    )
            job = await self.store.transition(
                job,
                status,
                text=result.text,
                genre=genre,
                urls=urls,
                reason=reason,
                tokens=tokens,
                photo=photo,
            )
        except Exception as exc:  # noqa: BLE001 - isolate external calls without logging secrets
            logger.warning(
                "Generation failed for job %s (%s)", job.id, type(exc).__name__
            )
            reason = (
                str(exc)
                if isinstance(exc, Notice)
                else "Ошибка генерации или доступа к Telegram. Проверь права и подключение."
            )
            return await self.store.transition(job, "failed", reason=reason), c
        if status == "draft" and job.slot is not None and c.auto:
            try:
                job = await self.publish(c.owner, job.id, job.version, auto=True)
            except Exception as exc:  # noqa: BLE001 - isolate external calls without logging secrets
                logger.warning(
                    "Auto-send paused for job %s (%s)", job.id, type(exc).__name__
                )
                job, c = await self.store.job(c.owner, job.id)
        return job, c

    async def current(self, owner, jid, version, allowed):
        j, c = await self.store.job(owner, jid)
        if j.version != version or j.status not in allowed:
            raise Notice("Кнопка устарела. Открой выпуск заново.")
        return j, c

    async def change(self, owner, jid, version, action, text=""):
        if action in ("closed", "confirmed"):
            j, _ = await self.current(owner, jid, version, {"uncertain"})
            return await self.store.transition(
                j,
                "posted" if action == "confirmed" else "closed",
                reason="Сверено вручную.",
            )
        j, _ = await self.current(owner, jid, version, {"draft", "review"})
        if action == "reject":
            return await self.store.transition(j, "rejected")
        if (
            action == "edit"
            and len(text.strip()) <= 3000
            and fits(text.strip(), j.photo)
        ):
            return await self.store.transition(
                j,
                "review",
                original=j.original or j.text,
                text=text.strip(),
                reason="Ручная правка. Проверь текст и источники.",
            )
        raise Notice(
            "Пришли до 3000 знаков, с фото до 1024. Эмодзи могут занимать два знака."
        )

    async def publish(self, owner, jid, version, *, auto=False):
        j, c = await self.current(
            owner, jid, version, {"draft"} if auto else {"draft", "review"}
        )
        if not fits(j.text, j.photo):
            raise Notice("Сократи текст перед публикацией.")
        await self.rights(owner, c.chat)
        sending = await self.store.transition(j, "sending", auto=auto)
        try:
            if j.photo:
                msg = await self.bot.send_photo(
                    c.chat, j.photo, caption=j.text, reply_markup=links(j.urls)
                )
            else:
                msg = await self.bot.send_message(
                    c.chat,
                    j.text,
                    reply_markup=links(j.urls),
                    disable_web_page_preview=True,
                )
        except Exception as exc:  # noqa: BLE001 - isolate external calls without logging secrets
            logger.warning(
                "Unconfirmed delivery for job %s (%s)", jid, type(exc).__name__
            )
            return await self.store.transition(
                sending,
                "uncertain",
                reason="Нет подтверждения Telegram. Проверь канал вручную.",
            )
        return await self.store.transition(sending, "posted", message_id=msg.message_id)
