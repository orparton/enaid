"""The Wall of Shame: public ban reasons and the `w` overlay.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import (  # noqa: E402
    BAN_LIST_LIMIT,
    BAN_REASON_LIMIT,
    DEFAULT_BAN_REASON,
    SQLiteBackend,
    normalize_ban_reason,
)


class WallBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            for table in (
                "post_replies",
                "direct_messages",
                "post_yanks",
                "friendships",
                "posts",
                "banned_usernames",
                "users",
            ):
                self.backend.conn.execute(f"DELETE FROM {table}")

        self.owner = await self.backend.create_user(
            "orparton",
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            passcode="secret1",
        )
        self.bad = await self.backend.create_user(
            "badactor",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret2",
        )
        self.member = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret3",
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def _wall(self):
        return await self.backend.banned_users()


class BanReasonTests(WallBase):
    async def test_the_reason_is_stored_and_published(self):
        await self.backend.ban_user(
            self.owner["id"],
            self.bad["id"],
            "posted fork bomb",
            on_wall_of_shame=True,
        )

        stored = self.backend.conn.execute(
            "SELECT reason FROM banned_usernames"
        ).fetchone()
        self.assertEqual(stored["reason"], "posted fork bomb")

        wall = await self._wall()
        self.assertEqual(len(wall), 1)
        self.assertEqual(wall[0]["username"], "badactor")
        self.assertEqual(wall[0]["reason"], "posted fork bomb")
        self.assertTrue(wall[0]["banned_at"])

    async def test_ansi_and_control_characters_are_stripped(self):
        await self.backend.ban_user(
            self.owner["id"],
            self.bad["id"],
            "\x1b[31mspam\x1b[0m\n\tand\r\nflood\x07",
            on_wall_of_shame=True,
        )
        self.assertEqual((await self._wall())[0]["reason"], "spam and flood")

    async def test_a_blank_reason_becomes_the_default(self):
        await self.backend.ban_user(
            self.owner["id"], self.bad["id"], "  \n\t ", on_wall_of_shame=True
        )
        wall = await self._wall()
        self.assertEqual(wall[0]["reason"], DEFAULT_BAN_REASON)
        self.assertEqual(DEFAULT_BAN_REASON, "violated rules")

    async def test_a_filtered_reason_becomes_the_default(self):
        with patch.dict(
            os.environ, {"ENAID_BLOCKED_TERMS": "badword"}, clear=False
        ):
            await self.backend.ban_user(
                self.owner["id"],
                self.bad["id"],
                "you b4dw0rd",
                on_wall_of_shame=True,
            )
        self.assertEqual((await self._wall())[0]["reason"], DEFAULT_BAN_REASON)

    async def test_a_reason_is_cut_to_the_length_limit(self):
        self.assertEqual(normalize_ban_reason("x" * 200), "x" * BAN_REASON_LIMIT)
        await self.backend.ban_user(
            self.owner["id"], self.bad["id"], "y" * 200, on_wall_of_shame=True
        )
        self.assertEqual(
            len((await self._wall())[0]["reason"]), BAN_REASON_LIMIT
        )

    async def test_newest_ban_comes_first(self):
        other = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret4",
        )
        await self.backend.ban_user(
            self.owner["id"], self.bad["id"], "spam", on_wall_of_shame=True
        )
        await self.backend.ban_user(
            self.owner["id"], other["id"], "fork bomb", on_wall_of_shame=True
        )
        self.assertEqual(
            [entry["username"] for entry in await self._wall()],
            ["hexwitch", "badactor"],
        )

    async def test_unban_removes_the_entry(self):
        await self.backend.ban_user(self.owner["id"], self.bad["id"], "spam")
        await self.backend.unban_username(self.owner["id"], "badactor")
        self.assertEqual(await self._wall(), [])

    async def test_the_wall_stops_at_fifty(self):
        with self.backend.conn:
            for index in range(BAN_LIST_LIMIT + 5):
                self.backend.conn.execute(
                    """INSERT INTO banned_usernames
                         (username, banned_by, reason, banned_at, on_wall_of_shame)
                       VALUES (?, 'owner', '', '2026-01-01 00:00:00', 1)""",
                    (f"spam_{index:02d}",),
                )
        wall = await self._wall()
        self.assertEqual(len(wall), BAN_LIST_LIMIT)
        self.assertEqual(wall[0]["username"], f"spam_{BAN_LIST_LIMIT + 4:02d}")
        # a legacy row with no reason still explains itself
        self.assertEqual(wall[0]["reason"], DEFAULT_BAN_REASON)

    async def test_a_moderator_ban_also_carries_its_reason(self):
        await self.backend.set_mod(self.owner["id"], self.member["id"], True)
        await self.backend.ban_user(
            self.member["id"], self.bad["id"], "harassment", on_wall_of_shame=True
        )
        self.assertEqual((await self._wall())[0]["reason"], "harassment")


class WallScreenTests(WallBase):
    """`w` is a public read: a plain member sees the same wall as the owner."""

    def _app(self, operator):
        from textual.app import App

        from main import MainScreen

        backend = self.backend
        css = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

        class WallApp(App):
            CSS_PATH = css

            def __init__(self):
                super().__init__()
                self.db = db.Database(backend)
                self.operator = operator

            def set_operator(self, user):
                self.operator = user

            def on_mount(self):
                self.push_screen(MainScreen())

        return WallApp()

    async def test_w_opens_the_wall_for_a_plain_member(self):
        from widgets import WallOfShameModal

        app = self._app(self.member)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertIn("w:shame", bar)

            await pilot.press("w")
            await pilot.pause()
            self.assertIsInstance(app.screen, WallOfShameModal)

            await app.screen._load()
            await pilot.pause()
            body = app.screen.query_one("#shame-body").content.plain
            self.assertIn("no banned users yet \u2014 keep it clean", body)

            await pilot.press("escape")
            await pilot.pause()

    async def test_the_wall_lists_each_handle_beside_its_reason(self):
        from widgets import WallOfShameModal

        await self.backend.ban_user(
            self.owner["id"],
            self.bad["id"],
            "posted fork bomb",
            on_wall_of_shame=True,
        )
        app = self._app(self.member)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("w")
            await pilot.pause()
            self.assertIsInstance(app.screen, WallOfShameModal)

            await app.screen._load()
            await pilot.pause()
            body = app.screen.query_one("#shame-body").content.plain
            self.assertIn("@badactor \u2014 posted fork bomb", body)
            self.assertNotIn("keep it clean", body)

            await pilot.press("escape")
            await pilot.pause()

    async def test_the_footer_counts_banned_handles(self):
        await self.backend.ban_user(
            self.owner["id"], self.bad["id"], "spam", on_wall_of_shame=True
        )
        app = self._app(self.member)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertIn("w:shame (1)", bar)


class BanReasonMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_old_banned_table_gains_the_reason_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "enaid.db"
            raw = sqlite3.connect(path)
            raw.execute(
                """CREATE TABLE banned_usernames (
                     username TEXT PRIMARY KEY,
                     banned_at TEXT DEFAULT CURRENT_TIMESTAMP,
                     banned_by TEXT NOT NULL DEFAULT 'owner'
                   )"""
            )
            raw.execute(
                "INSERT INTO banned_usernames (username) VALUES ('badactor')"
            )
            raw.commit()
            raw.close()

            backend = SQLiteBackend(path)
            await backend.initialize()
            columns = {
                row["name"]
                for row in backend.conn.execute(
                    "PRAGMA table_info(banned_usernames)"
                )
            }
            self.assertIn("reason", columns)
            self.assertIn("on_wall_of_shame", columns)
            # a legacy row predates the toggle, so it is quiet until it opts in
            self.assertEqual(await backend.banned_users(), [])
            backend.conn.execute(
                "UPDATE banned_usernames SET on_wall_of_shame = 1"
            )
            backend.conn.commit()
            wall = await backend.banned_users()
            self.assertEqual(wall[0]["username"], "badactor")
            self.assertEqual(wall[0]["reason"], DEFAULT_BAN_REASON)
            await backend.close()


class WallReasonUnitTests(unittest.TestCase):
    def test_normalize_trims_and_defaults(self):
        self.assertEqual(normalize_ban_reason(None), DEFAULT_BAN_REASON)
        self.assertEqual(normalize_ban_reason("   "), DEFAULT_BAN_REASON)
        self.assertEqual(normalize_ban_reason("  spamming  "), "spamming")


if __name__ == "__main__":
    unittest.main()
