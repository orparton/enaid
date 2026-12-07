"""The [mod] role: owner-only appointment and the powers a [mod] may wield.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import (  # noqa: E402
    BADGE_ORDER,
    SQLiteBackend,
    compute_badges,
    is_moderator,
)


class ModRoleBase(unittest.IsolatedAsyncioTestCase):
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
        self.mod = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret2",
        )
        self.other_mod = await self.backend.create_user(
            "tty_wizard",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret3",
        )
        self.member = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#a78bfa",
            passcode="secret4",
        )
        # the owner appoints two peers
        await self.backend.set_mod(self.owner["id"], self.mod["id"], True)
        await self.backend.set_mod(self.owner["id"], self.other_mod["id"], True)

        self.post = await self.backend.add_post(
            self.member["id"], "token bucket", "pub struct Bucket;", "rust"
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def _banned_handles(self):
        return [
            str(row["username"])
            for row in self.backend.conn.execute(
                "SELECT username FROM banned_usernames ORDER BY username"
            )
        ]


class AppointmentTests(ModRoleBase):
    async def test_the_owner_promotes_and_demotes_a_mod(self):
        promoted = await self.backend.get_user("hexwitch")
        self.assertEqual(int(promoted["is_mod"]), 1)
        self.assertIn("mod", promoted["badges"])

        # the [mod] badge sits directly after [owner]
        self.assertEqual(BADGE_ORDER.index("mod"), BADGE_ORDER.index("owner") + 1)

        demoted = await self.backend.set_mod(
            self.owner["id"], self.mod["id"], False
        )
        self.assertEqual(int(demoted["is_mod"]), 0)
        self.assertNotIn("mod", demoted["badges"])

    async def test_a_regular_user_cannot_appoint_a_mod(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.set_mod(self.member["id"], self.other_mod["id"], True)
        self.assertEqual(
            str(caught.exception), "only an [owner] can change moderator status"
        )
        stored = await self.backend.get_user("tty_wizard")
        self.assertEqual(int(stored["is_mod"]), 1)  # unchanged

    async def test_a_mod_cannot_appoint_another_mod(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.set_mod(self.mod["id"], self.member["id"], True)
        self.assertEqual(
            str(caught.exception), "only an [owner] can change moderator status"
        )
        self.assertEqual(int((await self.backend.get_user("crt_kid"))["is_mod"]), 0)

    async def test_the_owner_cannot_be_appointed_as_a_mod(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.set_mod(self.owner["id"], self.owner["id"], True)
        self.assertEqual(
            str(caught.exception), "the [owner] account cannot be a moderator"
        )
        self.assertEqual(int((await self.backend.get_user("orparton"))["is_mod"]), 0)

    async def test_is_moderator_covers_owner_and_mod_only(self):
        self.assertTrue(is_moderator({"is_owner": 1}))
        self.assertTrue(is_moderator({"is_mod": 1}))
        self.assertFalse(is_moderator({"is_owner": 0, "is_mod": 0}))
        self.assertFalse(is_moderator(None))

    async def test_the_badge_is_derived_from_the_flag(self):
        # an id outside the early window isolates the flag-only badge
        self.assertEqual(compute_badges({"id": 100, "is_mod": 1}), ["mod"])
        self.assertEqual(compute_badges({"id": 100, "is_mod": 0}), [])


class ModPowerTests(ModRoleBase):
    async def test_a_mod_deletes_any_post(self):
        await self.backend.delete_post(self.mod["id"], self.post)
        self.assertEqual(await self.backend.list_posts(), [])

    async def test_a_mod_deletes_any_reply(self):
        reply = await self.backend.create_reply(
            self.member["id"], self.post, "delete me"
        )
        await self.backend.delete_reply(self.mod["id"], reply["id"])
        self.assertEqual(await self.backend.list_replies(self.post), [])

    async def test_a_mod_pins_and_unpins(self):
        self.assertTrue(await self.backend.pin_post(self.mod["id"], self.post))
        posts = await self.backend.list_posts()
        self.assertEqual(int(posts[0]["is_pinned"]), 1)

        self.assertFalse(await self.backend.pin_post(self.mod["id"], self.post))
        posts = await self.backend.list_posts()
        self.assertEqual(int(posts[0]["is_pinned"]), 0)

    async def test_a_mod_bans_and_unbans_a_regular_user(self):
        await self.backend.ban_user(self.mod["id"], self.member["id"])
        self.assertEqual(await self._banned_handles(), ["crt_kid"])
        self.assertIsNone(await self.backend.get_user("crt_kid"))
        self.assertEqual(
            await self.backend.banned_usernames(self.mod["id"]), ["crt_kid"]
        )

        lifted = await self.backend.unban_username(self.mod["id"], "crt_kid")
        self.assertEqual(lifted, "crt_kid")
        self.assertEqual(await self._banned_handles(), [])

    async def test_a_mod_cannot_ban_the_owner(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.ban_user(self.mod["id"], self.owner["id"])
        self.assertEqual(str(caught.exception), "cannot ban the [owner] account")
        self.assertIsNotNone(await self.backend.get_user("orparton"))
        self.assertEqual(await self._banned_handles(), [])

    async def test_a_mod_cannot_ban_another_mod(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.ban_user(self.mod["id"], self.other_mod["id"])
        self.assertEqual(str(caught.exception), "a [mod] cannot ban another [mod]")
        self.assertIsNotNone(await self.backend.get_user("tty_wizard"))
        self.assertEqual(await self._banned_handles(), [])

    async def test_a_mod_cannot_ban_itself(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.ban_user(self.mod["id"], self.mod["id"])
        self.assertEqual(str(caught.exception), "you cannot ban your own account")
        self.assertIsNotNone(await self.backend.get_user("hexwitch"))

    async def test_the_owner_can_still_ban_a_mod(self):
        await self.backend.ban_user(self.owner["id"], self.other_mod["id"])
        self.assertIsNone(await self.backend.get_user("tty_wizard"))
        self.assertEqual(await self._banned_handles(), ["tty_wizard"])

    async def test_a_mod_cannot_grant_a_badge(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.grant_badge(self.mod["id"], self.member["id"], "vip")
        self.assertEqual(str(caught.exception), "only an [owner] can grant a badge")
        stored = await self.backend.get_user("crt_kid")
        self.assertNotIn("vip", stored["badges"])

    async def test_a_regular_user_still_has_no_moderation_powers(self):
        outsider = await self.backend.create_user(
            "quiet_one",
            bio="",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret5",
        )
        outsider_post = await self.backend.add_post(
            outsider["id"], "theirs", "print(1)", "python"
        )
        outsider_reply = await self.backend.create_reply(
            outsider["id"], self.post, "theirs too"
        )

        attempts = (
            lambda: self.backend.delete_post(self.member["id"], outsider_post),
            lambda: self.backend.delete_reply(
                self.member["id"], outsider_reply["id"]
            ),
            lambda: self.backend.pin_post(self.member["id"], outsider_post),
            lambda: self.backend.ban_user(self.member["id"], outsider["id"]),
            lambda: self.backend.unban_username(self.member["id"], "quiet_one"),
            lambda: self.backend.banned_usernames(self.member["id"]),
        )
        for attempt in attempts:
            with self.assertRaises(db.EnaidError):
                await attempt()
        self.assertEqual(len(await self.backend.list_posts()), 2)
        self.assertEqual(len(await self.backend.list_replies(self.post)), 1)
        self.assertEqual(await self._banned_handles(), [])
        self.assertIsNotNone(await self.backend.get_user("quiet_one"))


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_old_users_table_gains_is_mod(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "enaid.db"
            raw = sqlite3.connect(path)
            raw.execute(
                """CREATE TABLE users (
                     id INTEGER PRIMARY KEY AUTOINCREMENT,
                     username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                     passcode_hash TEXT NOT NULL DEFAULT '',
                     bio TEXT NOT NULL DEFAULT '',
                     ascii_avatar TEXT NOT NULL DEFAULT '',
                     accent_color TEXT NOT NULL DEFAULT '#7bd88f',
                     status TEXT NOT NULL DEFAULT 'offline',
                     is_owner INTEGER NOT NULL DEFAULT 0,
                     github_id INTEGER,
                     github_login TEXT NOT NULL DEFAULT '',
                     github_only INTEGER DEFAULT 0,
                     extra_badges TEXT NOT NULL DEFAULT '',
                     created_at TEXT NOT NULL DEFAULT ''
                   )"""
            )
            raw.commit()
            raw.close()

            backend = SQLiteBackend(path)
            await backend.initialize()
            columns = {
                row["name"]
                for row in backend.conn.execute("PRAGMA table_info(users)")
            }
            self.assertIn("is_mod", columns)
            row = backend.conn.execute("SELECT is_mod FROM users LIMIT 1").fetchone()
            self.assertEqual(int(row["is_mod"]), 0)
            await backend.close()


class ModScreenTests(ModRoleBase):
    """The footer and the console honour [mod] without giving it owner tools."""

    def _app(self, operator):
        from textual.app import App

        from main import MainScreen

        backend = self.backend
        css = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

        class ModApp(App):
            CSS_PATH = css

            def __init__(self):
                super().__init__()
                self.db = db.Database(backend)
                self.operator = operator

            def set_operator(self, user):
                self.operator = user

            def on_mount(self):
                self.push_screen(MainScreen())

        return ModApp()

    async def test_a_mod_footer_stays_clean(self):
        mod = await self.backend.get_user("hexwitch")
        app = self._app(mod)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertIn("o:settings", bar)
            self.assertNotIn("x:mod", bar)
            self.assertNotIn("p:pin", bar)

    async def test_a_member_footer_stays_without_moderation_keys(self):
        member = await self.backend.get_user("crt_kid")
        app = self._app(member)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertNotIn("x:mod", bar)
            self.assertNotIn("p:pin", bar)

    async def test_a_mod_opens_the_console_without_owner_sections(self):
        from widgets import ModerationModal

        mod = await self.backend.get_user("hexwitch")
        app = self._app(mod)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            self.assertIsInstance(app.screen, ModerationModal)
            self.assertEqual(len(app.screen.query("#mod-promote")), 0)
            self.assertEqual(len(app.screen.query("#mod-badge-user")), 0)
            # the ban controls a [mod] does own are present
            self.assertEqual(len(app.screen.query("#mod-ban")), 1)
            await pilot.press("escape")
            await pilot.pause()

    async def test_the_owner_console_promotes_a_mod_from_the_form(self):
        from textual.widgets import Input

        from widgets import ModerationModal

        owner = await self.backend.get_user("orparton")
        app = self._app(owner)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            self.assertIsInstance(app.screen, ModerationModal)
            self.assertEqual(len(app.screen.query("#mod-promote")), 1)

            app.screen.query_one("#mod-promote", Input).value = "crt_kid"
            await app.screen._change_mod(True)
            await pilot.pause()

        stored = await self.backend.get_user("crt_kid")
        self.assertEqual(int(stored["is_mod"]), 1)
        self.assertIn("mod", stored["badges"])


class ModBadgeRenderingTests(unittest.TestCase):
    def test_the_mod_badge_is_teal_and_listed_in_the_card(self):
        from widgets import BADGE_COLORS, badge_text, badges_body

        self.assertEqual(BADGE_COLORS["mod"], "#10b981")
        rendered = badge_text("mod")
        self.assertEqual(rendered.plain, "[mod]")
        self.assertIn("#10b981", str(rendered.style))

        user = {"username": "hexwitch", "id": 3, "is_mod": 1, "badges": ["mod"]}
        body = badges_body(user)
        self.assertIn(
            "[x] [mod]  community moderator (appointed by owner)", body.plain
        )


if __name__ == "__main__":
    unittest.main()
