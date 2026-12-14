import unittest
from collections import Counter
from datetime import UTC, datetime
from unittest.mock import patch

from autopost.db import Job, Notice, Store
from autopost.schedule import (
    MIX,
    choose_genre,
    next_slot,
    parse_mix,
    parse_windows,
    zone,
)
from autopost.stats import report, totals


def timestamp(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp())


class Windows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Store("sqlite+aiosqlite://")
        self.addAsyncCleanup(self.db.engine.dispose)
        await self.db.init()
        self.cid = (await self.db.connect(1, -100, "Тест")).id
        await self.db.configure(1, self.cid, "topic", "Экономика")

    def test_calendar(self):
        friday = timestamp("2026-12-11T21:59")
        stamp = next_slot("08:00-10:00 мнение", "Europe/Moscow", "будни", friday)
        local = datetime.fromtimestamp(stamp, zone("Europe/Moscow"))
        self.assertEqual(local.weekday(), 0)
        self.assertIn(local.hour, (8, 9))
        # Nonexistent local hour during spring DST.
        start = timestamp("2026-03-08T05:10")
        launch = next_slot("02:00-03:00", "America/New_York", "ежедневно", start)
        self.assertEqual(
            datetime.fromtimestamp(launch, zone("America/New_York")).day, 9
        )
        for bad in [
            "12:00-11:00",
            "10:00-12:00\n11:59-12:10",
            "00:00-00:01",
            "08:00-09:00 абракадабра",
        ]:
            with self.assertRaises(ValueError):
                parse_windows(bad)

    def test_mix_uses_percentage_points_and_stable_ties(self):
        counts = Counter()
        for _ in range(100):
            counts[choose_genre("микс", counts)] += 1
        self.assertEqual(counts, MIX)
        weights = {"юмор": 10, "новость": 60, "мнение": 30}
        # Deficits are +10, +20 and -30, even though humour is entirely absent.
        posts = {"новость": 4, "мнение": 6}
        self.assertEqual(choose_genre("микс", posts, weights), "новость")
        self.assertEqual(choose_genre("юмор", posts, weights), "юмор")
        self.assertEqual(choose_genre("микс", [], weights), "новость")
        self.assertEqual(
            choose_genre("микс", [], {"юмор": 50, "новость": 50}), "новость"
        )

    def test_parse_mix(self):
        self.assertEqual(parse_mix("-"), {})
        self.assertEqual(
            parse_mix("Юмор 50%\nинтересный факт: 50, Мнение 0"),
            {"юмор": 50, "интересный факт": 50},
        )
        for invalid in (
            "",
            "микс 100",
            "юмор 99",
            "новость 101",
            "юмор -1",
            "юмор 50, Юмор 50",
            "юмор 99.5",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_mix(invalid)

    async def test_mix_counts_all_publications_only_in_this_channel(self):
        other = await self.db.connect(1, -101, "Другой канал")
        await self.db.configure(1, self.cid, "post_type", "микс")
        await self.db.configure(1, self.cid, "mix_weights", "новость 50, юмор 50")
        # A recent-history sample would favour news. All 100 posts favour humour.
        async with self.db.session.begin() as s:
            for cid, status, genre, n in (
                (self.cid, "posted", "новость", 60),
                (self.cid, "posted", "юмор", 40),
                (other.id, "posted", "юмор", 50),
                (self.cid, "rejected", "юмор", 30),
                (self.cid, "failed", "юмор", 1),
                (self.cid, "skipped", "юмор", 1),
            ):
                s.add_all(
                    Job(channel=cid, revision=1, genre=genre, status=status)
                    for _ in range(n)
                )
        j = await self.db.enqueue(1, self.cid)
        self.assertEqual(j.genre, "юмор")
        await self.db.transition(j, "draft")
        stats = await report(self.db, 1, self.cid)
        self.assertIn("Юмор · 40 · 40.0% · 50%", stats)
        self.assertIn("«юмор»", stats)
        with self.assertRaises(Notice):
            await report(self.db, 2, self.cid)

    async def test_mix_window_includes_manual_posts_and_unknown_legacy_types(self):
        await self.db.configure(1, self.cid, "mix_weights", "новость 60\nюмор 40")
        manual = await self.db.enqueue(1, self.cid)
        self.assertEqual(manual.genre, "новость")
        await self.db.transition(manual, "posted", text="Новость")
        legacy = await self.db.enqueue(1, self.cid)
        await self.db.transition(legacy, "posted", genre="")
        self.assertIn("Без жанра · 1 · 50.0% · 0%", await report(self.db, 1, self.cid))
        with patch("autopost.db.now", return_value=timestamp("2026-12-14T06:00")):
            await self.db.configure(1, self.cid, "windows", "08:00-10:00 микс")
        c = await self.db.channel(1, self.cid)
        with patch("autopost.db.now", return_value=c.due):
            job, _ = await self.db.claim([1])
        self.assertEqual(job.genre, "юмор")
        self.assertEqual(c.post_type, "новость")

    async def test_correcting_a_genre_affects_only_future_choices(self):
        await self.db.configure(1, self.cid, "mix_weights", "новость 50, юмор 50")
        await self.db.configure(1, self.cid, "post_type", "микс")
        j = await self.db.enqueue(1, self.cid)
        with self.assertRaises(Notice):
            await self.db.relabel(1, j.id, j.version, "юмор")
        with patch("autopost.db.now", return_value=1):
            posted = await self.db.transition(j, "posted", text="Текст", message_id=45)
        for owner, genre in ((2, "юмор"), (1, "микс")):
            with self.assertRaises(Notice):
                await self.db.relabel(owner, j.id, posted.version, genre)
        fixed = await self.db.relabel(1, j.id, posted.version, "юмор")
        self.assertEqual(
            (fixed.changed, fixed.message_id, fixed.text), (1, 45, "Текст")
        )
        with self.assertRaises(Notice):
            await self.db.relabel(1, j.id, posted.version, "новость")
        self.assertEqual((await self.db.enqueue(1, self.cid)).genre, "новость")

    async def test_one_run_and_cutoff(self):
        start = timestamp("2026-12-14T06:00")
        await self.db.configure(1, self.cid, "auto", True)
        with patch("autopost.db.now", return_value=start):
            await self.db.configure(
                1, self.cid, "windows", "08:00-10:00 мнение\n12:00-14:00"
            )
        c = await self.db.channel(1, self.cid)
        with patch("autopost.db.now", return_value=c.due):
            j, _ = await self.db.claim([1])
            self.assertEqual(j.genre, "мнение")
            self.assertIsNone(await self.db.claim([1]))
            updated = await self.db.channel(1, self.cid)
            self.assertGreaterEqual(updated.due, start + 6 * 3600)
            j = await self.db.transition(j, "draft")
        with (
            patch("autopost.db.now", return_value=start + 4 * 3600),
            self.assertRaises(Notice),
        ):
            await self.db.transition(j, "sending", auto=True)
        await self.db.configure(1, self.cid, "interval", 0)
        self.assertIsNone((await self.db.channel(1, self.cid)).due)

    async def test_votes(self):
        j = await self.db.enqueue(1, self.cid)
        j = await self.db.transition(j, "posted", text="Первый пост")
        with self.assertRaises(Notice):
            await self.db.rate(2, j.id, "скучно")
        await self.db.rate(1, j.id, "скучно")
        await self.db.rate(1, j.id, "шаблонно")
        self.assertEqual((await totals(self.db))[1], {"шаблонно": 1})
        self.assertFalse((await totals(self.db, 2))[1])
        self.assertFalse((await self.db.feedback(2, self.cid))["channel_examples"])
        self.assertEqual(
            (await self.db.feedback(1, self.cid))["owner_feedback"], {"шаблонно": 1}
        )
