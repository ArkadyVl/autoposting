import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from autopost.db import Notice, Store
from autopost.schedule import choose_genre, next_slot, parse_windows, zone
from autopost.stats import totals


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
        self.assertNotEqual(choose_genre("микс", ["мнение", "мнение"]), "мнение")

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
