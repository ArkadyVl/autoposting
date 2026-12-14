"""One row per connected channel and one per editorial attempt."""

import time

from sqlalchemy import (
    JSON,
    BigInteger,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    inspect,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .contracts import POSITION_GENRES, POSITION_REQUIRED, Request
from .core import TYPES
from .memory import RATINGS, preferences, summarize
from .presets import PRESETS, STANDARD
from .schedule import (
    GENRES,
    ZoneError,
    active_mix,
    choose_genre,
    next_slot,
    parse_mix,
    parse_windows,
    window_at,
    zone,
)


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
    mix_weights: Mapped[dict[str, int]] = mapped_column(JSON, server_default="{}")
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
    voice: Mapped[str] = mapped_column(server_default="")
    position: Mapped[str] = mapped_column(Text, server_default="")
    author_preset: Mapped[str] = mapped_column(server_default=STANDARD)
    notes: Mapped[str] = mapped_column(server_default="")
    profanity: Mapped[str] = mapped_column(server_default="по стилю")
    zone: Mapped[str] = mapped_column(server_default="UTC")
    days: Mapped[str] = mapped_column(server_default="ежедневно")
    windows: Mapped[str] = mapped_column(server_default="")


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
    username: Mapped[str] = mapped_column(server_default="")

    genre: Mapped[str] = mapped_column(server_default="")
    author_preset: Mapped[str] = mapped_column(server_default=STANDARD)
    until: Mapped[int | None] = mapped_column(BigInteger)
    summary: Mapped[str] = mapped_column(server_default="")
    rating: Mapped[str] = mapped_column(server_default="")
    comment: Mapped[str] = mapped_column(server_default="")
    original: Mapped[str] = mapped_column(server_default="")


genre_index = Index("ix_jobs_channel_status_genre", Job.channel, Job.status, Job.genre)


class Panel(Base):
    __tablename__ = "panels"
    lease: Mapped[int] = mapped_column(BigInteger, server_default="0")
    owner: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    bot: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message: Mapped[int | None] = mapped_column(BigInteger)
    photo: Mapped[int | None] = mapped_column(BigInteger)
    busy_until: Mapped[int] = mapped_column(BigInteger, default=0)
    pending: Mapped[int | None]


def upgrade(conn):
    """Add fields from the first Telegram release without rebuilding user tables."""
    from sqlalchemy.schema import CreateColumn

    schema = inspect(conn)
    for table, names in (
        (
            Channel.__table__,
            (
                "voice",
                "notes",
                "profanity",
                "position",
                "zone",
                "days",
                "windows",
                "author_preset",
                "mix_weights",
            ),
        ),
        (Panel.__table__, ("lease",)),
        (
            Job.__table__,
            (
                "genre",
                "until",
                "summary",
                "rating",
                "comment",
                "original",
                "username",
                "author_preset",
            ),
        ),
    ):
        existing = {col["name"] for col in schema.get_columns(table.name)}
        for name in names:
            if name not in existing:
                definition = CreateColumn(table.c[name]).compile(dialect=conn.dialect)
                conn.exec_driver_sql(
                    f"ALTER TABLE {table.name} ADD COLUMN {definition}"
                )
    genre_index.create(conn, checkfirst=True)


class Notice(Exception):
    """Short text suitable for the user."""


CLEARABLE_FIELDS = frozenset({"sample", "voice", "notes", "position"})
TEXT_FIELDS = {
    "topic": 200,
    "mix_weights": 400,
    "voice": 500,
    "position": 1000,
    "notes": 1000,
    "zone": 64,
    "windows": 600,
    "audience": 250,
    "style": 600,
    "sample": 1200,
    "language": 40,
}
OPTIONS = {
    "interval": (0, 1, 2, 3, 4, 6, 8, 12, 24, 48),
    "post_type": GENRES,
    "author_preset": tuple(PRESETS),
    "profanity": ("по стилю", "без мата", "иногда", "крепко"),
    "days": ("ежедневно", "будни", "выходные"),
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
            await conn.run_sync(upgrade)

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

    async def channel_page(self, owner, page, size=8):
        query = (
            select(Channel.id, Channel.interval, Channel.title)
            .where(Channel.owner == owner)
            .order_by(Channel.id)
            .limit(size + 1)
        )
        async with self.session() as s:
            rows = (await s.execute(query.offset(page * size))).all()
        return rows[:size], len(rows) > size

    async def overview(self, owner, cid):
        # Job.active is unique and indexed, including for old channels.
        query = (
            select(Channel, Job.id, Job.status)
            .outerjoin(Job, Job.active == Channel.id)
            .where(Channel.id == cid, Channel.owner == owner)
        )
        async with self.session() as s:
            row = (await s.execute(query)).first()
            if not row:
                raise Notice("Канал недоступен.")
            return row

    async def issue_list(self, owner, cid, page=0, size=10):
        query = (
            select(Job.id, Job.status, Job.changed, Job.reason, Job.genre)
            .join(Channel, Channel.id == Job.channel)
            .where(Channel.owner == owner, Job.channel == cid)
            .order_by(Job.id.desc())
            .limit(size + 1)
        )
        async with self.session() as s:
            rows = (await s.execute(query.offset(page * size))).all()
        return rows[:size], len(rows) > size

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
                field not in CLEARABLE_FIELDS
                and len(value) < (2 if field == "topic" else 1)
            ):
                raise Notice("Проверь длину поля.")
        elif field == "photo" and value:
            pass
        elif field not in OPTIONS or value not in OPTIONS[field]:
            raise Notice("Неизвестный параметр.")
        changes = {field: value}
        if field == "mix_weights":
            try:
                changes[field] = parse_mix(value)
            except ValueError as exc:
                raise Notice(str(exc)) from None
        if field == "interval":
            if value and not c.topic:
                raise Notice("Сначала задай тему.")
            changes["due"] = now() + value * 3600 if value else None
        if field in ("zone", "days", "windows"):
            try:
                zone(changes.get("zone", c.zone))
                if field == "windows":
                    if not c.topic:
                        raise Notice("Сначала задай тему.")
                    parse_windows(value)
                    changes["interval"] = -1
                if changes.get("interval", c.interval) == -1:
                    changes["due"] = next_slot(
                        changes.get("windows", c.windows),
                        changes.get("zone", c.zone),
                        changes.get("days", c.days),
                        now(),
                    )
            except ValueError as exc:
                raise Notice(str(exc)) from None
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
            recent = list(
                await s.scalars(
                    query.order_by(Job.id.desc()).limit(24 if posted else 10)
                )
            )
            if posted and len(recent) == 24:
                # A bounded long-term index: one older publication per 30-day bucket.
                latest = func.max(Job.id)
                archive = (
                    select(latest)
                    .where(
                        Job.channel == cid,
                        Job.status == "posted",
                        Job.id < recent[-1].id,
                    )
                    .group_by(Job.changed // (30 * 86400))
                    .order_by(latest.desc())
                    .limit(12)
                )
                recent.extend(
                    await s.scalars(
                        query.where(Job.id.in_(archive)).order_by(Job.id.desc())
                    )
                )
            return recent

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

    async def relabel(self, owner, jid, version, genre):
        """Correct the history without changing the post or its publication time."""
        if genre not in TYPES:
            raise Notice("Выбери жанр публикации.")
        async with self.session.begin() as s:
            job = await s.scalar(
                update(Job)
                .where(
                    Job.id == jid,
                    Job.version == version,
                    Job.status == "posted",
                    Job.channel.in_(select(Channel.id).where(Channel.owner == owner)),
                )
                .values(genre=genre, version=Job.version + 1)
                .returning(Job)
            )
            if not job:
                raise Notice("Публикация недоступна или уже изменилась.")
            return job

    async def rate(self, owner, jid, rating, comment=""):
        if rating not in RATINGS or len(comment) > 300:
            raise Notice("Проверь оценку и длину комментария.")
        async with self.session.begin() as s:
            changed = await s.execute(
                update(Job)
                .where(
                    Job.id == jid,
                    Job.channel.in_(select(Channel.id).where(Channel.owner == owner)),
                    Job.text != "",
                    Job.status.in_(("review", "draft", "posted", "rejected")),
                )
                .values(rating=rating, comment=comment)
            )
            if not changed.rowcount:
                raise Notice("Выпуск недоступен для оценки.")

    async def feedback(self, owner, cid):
        async with self.session() as s:
            own = select(Channel.id).where(Channel.owner == owner)
            votes = await s.scalars(
                select(Job.rating)
                .where(Job.channel.in_(own), Job.rating != "")
                .order_by(Job.id.desc())
                .limit(60)
            )
            examples = await s.scalars(
                select(Job)
                .where(
                    Job.channel.in_(own),
                    Job.channel == cid,
                    or_(Job.rating != "", Job.original != ""),
                )
                .order_by(Job.id.desc())
                .limit(4)
            )
            return preferences(votes.all(), examples.all())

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
                mode = c.post_type
                until = None
                if slot is not None:
                    if c.interval == -1:
                        mode, until = window_at(c, slot)
                        c.due = next_slot(
                            c.windows, c.zone, c.days, max(now(), until - 1)
                        )
                        if now() >= until:
                            return None
                    else:
                        c.due = now() + 3600 * c.interval
                if await s.scalar(select(Job.id).where(Job.active == cid)):
                    if slot is not None:
                        return None
                    raise Notice("Уже есть активный выпуск. Открой его в меню канала.")
                if mode == "микс":
                    rows = await s.execute(
                        select(Job.genre, func.count())
                        .where(Job.channel == cid, Job.status == "posted")
                        .group_by(Job.genre)
                    )
                    mode = choose_genre(mode, dict(rows.all()), active_mix(c))
                blocked = mode is None or (
                    mode in POSITION_GENRES and not c.position.strip()
                )
                if blocked and slot is None:
                    raise Notice(POSITION_REQUIRED)
                j = Job(
                    channel=cid,
                    active=None if blocked else cid,
                    status="skipped" if blocked else "queued",
                    reason=POSITION_REQUIRED if blocked else "",
                    slot=slot,
                    revision=c.revision,
                    genre=mode or "",
                    author_preset=c.author_preset,
                    until=until,
                )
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
            except (Notice, ZoneError):
                # Leave this window untouched and keep processing other channels.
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
        if status == "posted":
            fields["summary"] = summarize(j.text)
        if auto:
            stmt = stmt.where(
                or_(Job.until.is_(None), Job.until > now()),
                Job.slot.is_not(None),
                Job.channel.in_(
                    select(Channel.id).where(
                        Channel.revision == j.revision,
                        Channel.auto.is_(True),
                        Channel.interval != 0,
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
