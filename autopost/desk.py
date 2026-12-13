"""Shared application events. No polling, scheduling loop or UI state here."""

import asyncio
import logging

from aiogram.enums import ChatMemberStatus, ChatType

from .db import Notice, now
from .editorial import COLUMNS
from .post import footer, preview, render_post
from .screen import LocalPanels, discard, exclusive

logger = logging.getLogger(__name__)


class Desk:
    def __init__(self, store, bot, news, allowed, *, combined=False):
        self.panel = LocalPanels() if combined else exclusive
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

    async def username(self, chat):
        info = await self.bot.get_chat(chat)
        return getattr(info, "username", None) or ""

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
            username = await self.username(c.chat)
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
            post = render_post(
                result.text, genre, urls, c.chat, username, preset=job.author_preset
            )
            if c.image != "none":
                try:
                    if len(post) > 1024:
                        raise Notice("Подпись не помещается")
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
                    if not photo:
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
                username=username,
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
        j, c = await self.current(owner, jid, version, {"draft", "review"})
        if action == "reject":
            return await self.store.transition(j, "rejected")
        suffix, _ = footer(c.chat, j.username, j.urls).render()
        text = text.strip().removesuffix("\n\n" + suffix).strip()
        post = preview(j, c, text=text)
        if (
            action == "edit"
            and text
            and len(text) <= 3000
            and len(post) <= (1024 if j.photo else 4096)
        ):
            return await self.store.transition(
                j,
                "review",
                original=j.original or j.text,
                text=text,
                reason="Ручная правка. Проверь текст и источники.",
            )
        raise Notice(
            "Пришли до 3000 знаков. С фото в 1024 знака должны поместиться текст и сноска. Эмодзи могут занимать два знака."
        )

    async def publish(self, owner, jid, version, *, auto=False):
        j, c = await self.current(
            owner, jid, version, {"draft"} if auto else {"draft", "review"}
        )
        await self.rights(owner, c.chat)
        # A manual draft can outlive a channel rename or privacy change.
        username = j.username if auto else await self.username(c.chat)
        post = preview(j, c, username=username)
        if not 0 < len(post) <= (1024 if j.photo else 4096):
            raise Notice("Сократи текст перед публикацией. Оставь место для сноски.")
        sending = await self.store.transition(
            j, "sending", auto=auto, username=username
        )
        try:
            if j.photo:
                msg = await self.bot.send_photo(
                    c.chat, j.photo, **post.as_caption_kwargs()
                )
            else:
                msg = await self.bot.send_message(
                    c.chat,
                    disable_web_page_preview=True,
                    **post.as_kwargs(),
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
        # Persist delivery first. A failed link edit must never trigger a resend.
        posted = await self.store.transition(
            sending, "posted", message_id=msg.message_id
        )
        try:
            final = preview(posted, c)
            if posted.photo:
                await self.bot.edit_message_caption(
                    chat_id=c.chat,
                    message_id=posted.message_id,
                    **final.as_caption_kwargs(),
                )
            else:
                await self.bot.edit_message_text(
                    chat_id=c.chat,
                    message_id=posted.message_id,
                    disable_web_page_preview=True,
                    **final.as_kwargs(),
                )
        except Exception as exc:  # noqa: BLE001 - delivery already confirmed
            logger.warning(
                "Share link update failed for job %s (%s)", jid, type(exc).__name__
            )
        return posted
