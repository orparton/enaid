"""The opt-in Wall of Shame and the one-shot unban appeal.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import (  # noqa: E402
    APPEAL_MESSAGE_LIMIT,
    APPEAL_MISSING_ERROR,
    APPEAL_NOT_BANNED_ERROR,
    APPEAL_OWNER_ERROR,
    APPEAL_PENDING_ERROR,
    APPEAL_REQUIRED_ERROR,
    BANNED_USERNAME_ERROR,
    DEFAULT_BAN_REASON,
    EnaidError,
    SQLiteBackend,
)


class AppealBase(unittest.IsolatedAsyncioTestCase):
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
                "ban_appeals",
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
        self.member = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret3",
        )
        self.bad = await self.backend.create_user(
            "badactor",
            bio="",
            ascii_avatar="",
            accent_color="#a78bfa",
            passcode="secret4",
        )
        await self.backend.set_mod(self.owner["id"], self.mod["id"], True)

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def _ban(self, *, wall: bool = False, by: dict | None = None, reason="spam"):
        actor = by or self.owner
        await self.backend.ban_user(
            actor["id"],
            self.bad["id"],
            reason,
            on_wall_of_shame=wall,
        )
        return "badactor"

    def _wall_flag(self, handle: str = "badactor") -> int:
        row = self.backend.conn.execute(
            "SELECT on_wall_of_shame FROM banned_usernames WHERE username = ?",
            (handle,),
        ).fetchone()
        return int(row["on_wall_of_shame"] or 0)


class WallToggleTests(AppealBase):
    async def test_a_quiet_ban_locks_the_handle_but_stays_off_the_wall(self):
        await self._ban(wall=False)

        self.assertEqual(self._wall_flag(), 0)
        self.assertEqual(await self.backend.banned_users(), [])
        # the handle is still locked: the row outlived the account
        with self.assertRaises(EnaidError) as caught:
            await self.backend.login_or_register("badactor", "secret9")
        self.assertEqual(str(caught.exception), BANNED_USERNAME_ERROR)
        # a moderator still sees it for unbanning
        self.assertEqual(
            await self.backend.banned_usernames(self.mod["id"]), ["badactor"]
        )

    async def test_an_opt_in_ban_appears_on_the_wall(self):
        await self._ban(wall=True)

        self.assertEqual(self._wall_flag(), 1)
        wall = await self.backend.banned_users()
        self.assertEqual([entry["username"] for entry in wall], ["badactor"])
        self.assertEqual(wall[0]["reason"], "spam")

    async def test_the_default_ban_is_quiet(self):
        await self.backend.ban_user(self.owner["id"], self.bad["id"], "spam")
        self.assertEqual(self._wall_flag(), 0)
        self.assertEqual(await self.backend.banned_users(), [])


class AppealTests(AppealBase):
    async def test_an_appeal_requires_a_locked_handle(self):
        with self.assertRaises(EnaidError) as caught:
            await self.backend.submit_appeal("crt_kid", "let me back in")
        self.assertEqual(str(caught.exception), APPEAL_NOT_BANNED_ERROR)

        with self.assertRaises(EnaidError) as caught:
            await self.backend.submit_appeal("nobody", "hello")
        self.assertEqual(str(caught.exception), APPEAL_NOT_BANNED_ERROR)

    async def test_an_appeal_must_come_from_the_handles_owner(self):
        await self._ban()

        # a stranger with no credential cannot speak for somebody else
        with self.assertRaises(db.AuthError) as caught:
            await self.backend.submit_appeal("badactor", "let me back in")
        self.assertEqual(str(caught.exception), APPEAL_OWNER_ERROR)

        # nor can somebody who guesses wrong, so the slot stays free
        with self.assertRaises(db.AuthError):
            await self.backend.submit_appeal(
                "badactor", "let me back in", passcode="not-it"
            )
        self.assertEqual(
            self.backend.conn.execute("SELECT COUNT(*) FROM ban_appeals").fetchone()[0],
            0,
        )

        # the real owner gets through with the passcode it was banned under
        await self.backend.submit_appeal(
            "badactor", "let me back in", passcode="secret4"
        )
        self.assertEqual(
            [entry["username"] for entry in await self.backend.ban_appeals(self.owner["id"])],
            ["badactor"],
        )

    async def test_a_handle_may_appeal_only_once(self):
        await self._ban()
        await self.backend.submit_appeal(
            "badactor", "it was a mistake", passcode="secret4"
        )

        with self.assertRaises(EnaidError) as caught:
            await self.backend.submit_appeal(
                "badactor", "please", passcode="secret4"
            )
        self.assertEqual(str(caught.exception), APPEAL_PENDING_ERROR)

        stored = self.backend.conn.execute(
            "SELECT message FROM ban_appeals"
        ).fetchall()
        self.assertEqual([row["message"] for row in stored], ["it was a mistake"])

    async def test_the_message_is_one_sanitized_filtered_line(self):
        await self._ban()

        with self.assertRaises(EnaidError) as caught:
            await self.backend.submit_appeal("badactor", "   ", passcode="secret4")
        self.assertEqual(str(caught.exception), APPEAL_REQUIRED_ERROR)

        with patch.dict(os.environ, {"ENAID_BLOCKED_TERMS": "badword"}, clear=False):
            with self.assertRaises(EnaidError):
                await self.backend.submit_appeal(
                    "badactor", "you b4dw0rd", passcode="secret4"
                )

        await self.backend.submit_appeal(
            "badactor",
            "\x1b[31mmisclicked\x1b[0m\n\tand\r\nsorry" + "x" * 400,
            passcode="secret4",
        )
        message = self.backend.conn.execute(
            "SELECT message FROM ban_appeals"
        ).fetchone()["message"]
        self.assertIn("misclicked and sorry", message)
        self.assertNotIn("\x1b", message)
        self.assertNotIn("\n", message)
        self.assertLessEqual(len(message), APPEAL_MESSAGE_LIMIT)

    async def test_only_moderators_read_the_queue(self):
        await self._ban()
        await self.backend.submit_appeal("badactor", "please", passcode="secret4")

        for actor in (self.owner, self.mod):
            appeals = await self.backend.ban_appeals(actor["id"])
            self.assertEqual([entry["username"] for entry in appeals], ["badactor"])
            self.assertEqual(appeals[0]["message"], "please")

        with self.assertRaises(EnaidError):
            await self.backend.ban_appeals(self.member["id"])

    async def test_dismiss_keeps_the_handle_banned(self):
        await self._ban()
        await self.backend.submit_appeal("badactor", "please", passcode="secret4")

        handle = await self.backend.resolve_appeal(
            self.mod["id"], "@BadActor", approve=False
        )
        self.assertEqual(handle, "badactor")
        self.assertEqual(await self.backend.ban_appeals(self.mod["id"]), [])
        self.assertEqual(
            await self.backend.banned_usernames(self.mod["id"]), ["badactor"]
        )

    async def test_approve_unbans_and_clears_the_appeal(self):
        await self._ban(by=self.mod)
        await self.backend.submit_appeal("badactor", "please", passcode="secret4")

        await self.backend.resolve_appeal(self.mod["id"], "badactor", approve=True)
        self.assertEqual(await self.backend.ban_appeals(self.mod["id"]), [])
        self.assertEqual(await self.backend.banned_usernames(self.mod["id"]), [])
        # the handle can register again
        user = await self.backend.login_or_register("badactor", "secret9")
        self.assertEqual(user["username"], "badactor")

    async def test_a_mod_cannot_approve_an_owner_ban(self):
        await self._ban()
        await self.backend.submit_appeal("badactor", "please", passcode="secret4")

        with self.assertRaises(EnaidError) as caught:
            await self.backend.resolve_appeal(self.mod["id"], "badactor", approve=True)
        self.assertEqual(str(caught.exception), "only an [owner] can lift an owner ban")
        # the appeal survives the refused approval
        self.assertEqual(
            [entry["username"] for entry in await self.backend.ban_appeals(self.mod["id"])],
            ["badactor"],
        )

        await self.backend.resolve_appeal(self.owner["id"], "badactor", approve=True)
        self.assertEqual(await self.backend.ban_appeals(self.owner["id"]), [])

    async def test_a_missing_appeal_is_reported(self):
        await self._ban()
        with self.assertRaises(EnaidError) as caught:
            await self.backend.resolve_appeal(self.mod["id"], "badactor", approve=True)
        self.assertEqual(str(caught.exception), APPEAL_MISSING_ERROR)

    async def test_a_manual_unban_clears_the_pending_appeal(self):
        await self._ban()
        await self.backend.submit_appeal("badactor", "please", passcode="secret4")
        await self.backend.unban_username(self.owner["id"], "badactor")
        self.assertEqual(await self.backend.ban_appeals(self.owner["id"]), [])


class AppealScreenTests(AppealBase):
    """`x:mod` grows the wall toggle and a pending-appeal queue."""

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

    async def test_the_console_bans_onto_the_wall_and_settles_an_appeal(self):
        from textual.widgets import Input

        from widgets import ActionLabel, ModerationModal

        app = self._app(self.mod)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            self.assertIsInstance(app.screen, ModerationModal)

            toggle = app.screen.query_one("#mod-ban-wall", ActionLabel)
            self.assertEqual(toggle.label, "[ ] include on wall of shame")
            toggle.action_press()
            await pilot.pause()
            self.assertTrue(app.screen._on_wall)
            self.assertEqual(toggle.label, "[x] include on wall of shame")

            app.screen.query_one("#mod-ban", Input).value = "badactor"
            app.screen.query_one("#mod-ban-reason", Input).value = "spam"
            app.screen.query_one("#mod-ban-go", ActionLabel).action_press()
            await pilot.pause()
            app.screen.query_one("#mod-ban-go", ActionLabel).action_press()
            await pilot.pause()

            self.assertEqual(self._wall_flag(), 1)
            self.assertEqual(
                [entry["username"] for entry in await self.backend.banned_users()],
                ["badactor"],
            )

            # the banned handle appeals; the console lists it with both buttons
            await self.backend.submit_appeal(
                "badactor", "i misclicked", passcode="secret4"
            )
            await app.screen._reload_appeals()
            await pilot.pause()
            self.assertEqual(
                len(app.screen.query("#appeal-unban-badactor")), 1
            )
            self.assertEqual(
                len(app.screen.query("#appeal-dismiss-badactor")), 1
            )
            body = app.screen.query(".mod-appeal-text")
            self.assertTrue(
                any("i misclicked" in static.content.plain for static in body)
            )

            app.screen.query_one("#appeal-dismiss-badactor", ActionLabel).action_press()
            await pilot.pause()
            self.assertEqual(await self.backend.ban_appeals(self.mod["id"]), [])
            self.assertEqual(
                await self.backend.banned_usernames(self.mod["id"]), ["badactor"]
            )
            await pilot.press("escape")
            await pilot.pause()


class LoginAppealTests(AppealBase):
    """A refused login reveals the one-shot appeal, right on the card."""

    def _app(self):
        from textual.app import App

        import main

        backend = self.backend

        class FakeDb:
            async def all_users(self):
                return []

            async def login_or_register(self, username, passcode, *, totp_code=None):
                return await backend.login_or_register(
                    username, passcode, totp_code=totp_code
                )

            async def submit_appeal(self, username, message, **kwargs):
                return await backend.submit_appeal(username, message, **kwargs)

        class LoginApp(App):
            CSS_PATH = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

            def __init__(self):
                super().__init__()
                self.db = FakeDb()
                self.startup_error = None

            def set_operator(self, user):
                self.operator = user

            def switch_screen(self, screen):
                self.switched = screen

            def on_mount(self):
                self.push_screen(main.LoginScreen())

        return LoginApp()

    async def test_a_banned_login_reveals_and_sends_the_appeal(self):
        from textual.widgets import Input

        await self._ban()
        app = self._app()
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(
                app.screen.query_one("#login-appeal").styles.display, "none"
            )

            app.screen.query_one("#login-handle", Input).value = "badactor"
            app.screen.query_one("#login-passcode", Input).value = "secret4"
            await app.screen._submit()
            await pilot.pause()

            self.assertEqual(
                app.screen.query_one("#login-appeal").styles.display, "block"
            )
            self.assertIn(
                "permanently banned",
                app.screen.query_one("#login-error").content.plain,
            )

            app.screen.query_one("#login-appeal-message", Input).value = (
                "it was a mistake"
            )
            await app.screen._send_appeal()
            await pilot.pause()

            appeals = await self.backend.ban_appeals(self.owner["id"])
            self.assertEqual(
                [(entry["username"], entry["message"]) for entry in appeals],
                [("badactor", "it was a mistake")],
            )
            self.assertEqual(
                app.screen.query_one("#login-appeal").styles.display, "none"
            )
            self.assertIn(
                "appeal sent", app.screen.query_one("#login-error").content.plain
            )


if __name__ == "__main__":
    unittest.main()
