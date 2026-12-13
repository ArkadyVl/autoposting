"""One row per connected channel and one per editorial attempt."""

import time

from sqlalchemy import (
    JSON,
    BigInteger,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .contracts import Request
from .core import TYPES


def now():
    return int(time.time())


class Base(DeclarativeBase):
    pass


class Channel(Base):
    __tablename__ = "channels"
    __table_args__ = ({"sqlite_autoincrement": True},)
    id: Mapped[int] = mapped_column(primary_key=True)
    owner: Mapped[int] = mapped_column(BigInteger, index=True)
    chat: Mapped[int] = mapped_column(BigInteger, unique=True)
    title: Mapped[str]
    topic: Mapped[str] = mapped_column(default="")
    post_type: Mapped[str] = mapped_column(default="новость")
    audience: Mapped[str] = mapped_column(
        default=Request.model_fields["audience"].default
    )
    style: Mapped[str] = mapped_column(default=Request.model_fields["style"].default)
    language: Mapped[str] = mapped_column(default="русский")
    sample: Mapped[str] = mapped_column(Text, default="")
    hours: Mapped[int] = mapped_column(default=36)
    max_chars: Mapped[int] = mapped_column(default=1200)
    image: Mapped[str] = mapped_column(default="none")
    photo: Mapped[str] = mapped_column(default="")
    personal: Mapped[bool] = mapped_column(default=False)
    auto: Mapped[bool] = mapped_column(default=False)
    interval: Mapped[int] = mapped_column(default=0)
    due: Mapped[int | None] = mapped_column(BigInteger, index=True)
    revision: Mapped[int] = mapped_column(default=1)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("channel", "slot"),
        {"sqlite_autoincrement": True},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[int] = mapped_column(ForeignKey("channels.id"), index=True)
    # Unique while open. NULL for terminal jobs allows unlimited history.
    active: Mapped[int | None] = mapped_column(unique=True)
    slot: Mapped[int | None] = mapped_column(BigInteger)
    revision: Mapped[int]
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    changed: Mapped[int] = mapped_column(BigInteger, default=now)
    version: Mapped[int] = mapped_column(default=1)
    text: Mapped[str] = mapped_column(Text, default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    urls: Mapped[list[str]] = mapped_column(JSON, default=list)
    tokens: Mapped[int] = mapped_column(default=0)
    photo: Mapped[str] = mapped_column(default="")
    message_id: Mapped[int | None] = mapped_column(BigInteger)


class Notice(Exception):
    """Short text suitable for the user."""


TEXT_FIELDS = {
    "topic": 200,
    "audience": 250,
    "style": 600,
    "sample": 1200,
    "language": 40,
}
OPTIONS = {
    "interval": (0, 1, 2, 3, 4, 6, 8, 12, 24, 48),
    "post_type": tuple(TYPES),
    "hours": (12, 24, 36, 48, 72, 168),
    "max_chars": (500, 900, 1200, 1800, 3000),
    "image": ("none", "article", "photo", "ai"),
    "personal": (True, False),
    "auto": (True, False),
}
FINAL = {"posted", "rejected", "failed", "skipped", "closed"}


class Store:
    def __init__(self, url):
        self.engine = create_async_engine(url, pool_pre_ping=True, hide_parameters=True)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)

    async def init(self):
        async with self.engine.begin() as conn:
            if self.engine.dialect.name == "postgresql":
                from sqlalchemy import text

                await conn.execute(text("SELECT pg_advisory_xact_lock(501109)"))
            elif self.engine.dialect.name == "sqlite":
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
            await conn.run_sync(Base.metadata.create_all)

    async def connect(self, owner, chat, title):
        try:
            async with self.session.begin() as s:
                c = Channel(owner=owner, chat=chat, title=title)
                s.add(c)
            return c
        except IntegrityError:
            async with self.session() as s:
                c = await s.scalar(
                    select(Channel).where(Channel.chat == chat, Channel.owner == owner)
                )
                if not c:
                    raise Notice("Канал уже подключён другим пользователем.") from None
                return c

    async def channels(self, owner):
        async with self.session() as s:
            return list(
                await s.scalars(
                    select(Channel).where(Channel.owner == owner).order_by(Channel.id)
                )
            )

    async def channel(self, owner, cid):
        async with self.session() as s:
            c = await s.scalar(
                select(Channel).where(Channel.owner == owner, Channel.id == cid)
            )
            if not c:
                raise Notice("Канал недоступен.")
            return c

    async def configure(self, owner, cid, field, value):
        c = await self.channel(owner, cid)
        if field in TEXT_FIELDS:
            value = value.strip()
            if len(value) > TEXT_FIELDS[field] or (
                field != "sample" and len(value) < (2 if field == "topic" else 1)
            ):
                raise Notice("Проверь длину поля.")
        elif field == "photo" and value:
            pass
        elif field not in OPTIONS or value not in OPTIONS[field]:
            raise Notice("Неизвестный параметр.")
        changes = {field: value}
        if field == "interval":
            if value and not c.topic:
                raise Notice("Сначала задай тему.")
            changes["due"] = now() + value * 3600 if value else None
        if field == "photo":
            changes["image"] = "photo"
        if field == "image" and value == "photo" and not c.photo:
            raise Notice("Сначала загрузи фото.")
        async with self.session.begin() as s:
            count = await s.execute(
                update(Channel)
                .where(
                    Channel.id == cid,
                    Channel.owner == owner,
                    Channel.revision == c.revision,
                )
                .values(**changes, revision=c.revision + 1)
            )
            if not count.rowcount:
                raise Notice("Настройки изменились. Открой канал заново.")

    async def disconnect(self, owner, cid):
        from sqlalchemy import delete

        async with self.session.begin() as s:
            locked = await s.execute(
                update(Channel)
                .where(Channel.id == cid, Channel.owner == owner)
                .values(due=None)
            )
            if not locked.rowcount:
                raise Notice("Канал недоступен.")
            if await s.scalar(select(Job.id).where(Job.active == cid)):
                raise Notice("Сначала заверши текущий выпуск.")
            await s.execute(delete(Job).where(Job.channel == cid))
            await s.execute(delete(Channel).where(Channel.id == cid))

    async def history(self, cid, posted=False):
        query = select(Job).where(Job.channel == cid)
        if posted:
            query = query.where(Job.status == "posted")
        async with self.session() as s:
            return list(await s.scalars(query.order_by(Job.id.desc()).limit(10)))

    async def job(self, owner, jid):
        async with self.session() as s:
            row = (
                await s.execute(
                    select(Job, Channel)
                    .join(Channel, Job.channel == Channel.id)
                    .where(Job.id == jid, Channel.owner == owner)
                )
            ).first()
            if not row:
                raise Notice("Выпуск недоступен.")
            return row

    async def enqueue(self, owner, cid, slot=None):
        try:
            async with self.session.begin() as s:
                query = update(Channel).where(Channel.id == cid, Channel.owner == owner)
                if slot is not None:
                    query = query.where(Channel.due == slot, Channel.due <= now())
                c = await s.scalar(
                    query.values(revision=Channel.revision).returning(Channel)
                )
                if not c or not c.topic:
                    raise Notice("Укажи тему или обнови меню.")
                if slot is not None:
                    c.due = now() + 3600 * c.interval
                if await s.scalar(select(Job.id).where(Job.active == cid)):
                    if slot is not None:
                        return None
                    raise Notice("Уже есть активный выпуск. Открой его в меню канала.")
                j = Job(channel=cid, active=cid, slot=slot, revision=c.revision)
                s.add(j)
            return j
        except IntegrityError:
            raise Notice("Выпуск уже создан.") from None

    async def claim(self, allowed):
        async with self.session.begin() as s:
            stamp = now()
            for old, new in (("writing", "failed"), ("sending", "uncertain")):
                await s.execute(
                    update(Job)
                    .where(Job.status == old, Job.changed < stamp - 600)
                    .values(
                        status=new,
                        active=None if new == "failed" else Job.channel,
                        reason="Работа прервана. Проверь канал.",
                        version=Job.version + 1,
                        changed=stamp,
                    )
                )
            due = (
                await s.execute(
                    select(Channel.owner, Channel.id, Channel.due)
                    .where(Channel.due <= stamp, Channel.owner.in_(allowed))
                    .order_by(Channel.due)
                    .limit(10)
                )
            ).all()
        for row in due:
            try:
                await self.enqueue(*row)
            except Notice:
                continue
        async with self.session.begin() as s:
            jid = await s.scalar(
                select(Job.id)
                .join(Channel, Channel.id == Job.channel)
                .where(Job.status == "queued", Channel.owner.in_(allowed))
                .order_by(Job.id)
                .limit(1)
            )
            if jid is None:
                return None
            j = await s.scalar(
                update(Job)
                .where(Job.id == jid, Job.status == "queued")
                .values(status="writing", changed=now(), version=Job.version + 1)
                .returning(Job)
            )
            if j:
                return j, await s.get(Channel, j.channel)

    async def transition(self, j, status, *, auto=False, **fields):
        stmt = update(Job).where(
            Job.id == j.id, Job.version == j.version, Job.status == j.status
        )
        if auto:
            stmt = stmt.where(
                Job.slot.is_not(None),
                Job.channel.in_(
                    select(Channel.id).where(
                        Channel.revision == j.revision,
                        Channel.auto.is_(True),
                        Channel.interval > 0,
                    )
                ),
            )
        async with self.session.begin() as s:
            result = await s.scalar(
                stmt.values(
                    status=status,
                    changed=now(),
                    version=j.version + 1,
                    active=None if status in FINAL else j.channel,
                    **fields,
                ).returning(Job)
            )
            if not result:
                raise Notice("Выпуск или настройки изменились. Открой его заново.")
            return result
