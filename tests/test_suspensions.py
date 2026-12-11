"""Timed suspensions: write locks that expire, and the mod console controls.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import (  # noqa: E402
    DEFAULT_SUSPEND_REASON,
    SUSPEND_MAX_MINUTES,
    SQLiteBackend,
    format_remaining,
    normalize_suspend_minutes,
    suspension_error,
)


class SuspensionBase(unittest.IsolatedAsyncioTestCase):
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
        await self.backend.set_mod(self.owner["id"], self.mod["id"], True)
        await self.backend.set_mod(self.owner["id"], self.other_mod["id"], True)
        self.post = await self.backend.add_post(
            self.owner["id"], "token bucket", "pub struct Bucket;", "rust"
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    def _stored(self, handle: str):
        return self.backend.conn.execute(
            "SELECT id, suspended_until, suspend_reason FROM users WHERE username = ?",
            (handle,),
        ).fetchone()

    async def _write_calls(self, handle: str = "crt_kid"):
        """Every write a suspended operator may not perform, as coroutines."""
        member = int(self.member["id"])
        return {
            "post": lambda: self.backend.add_post(
                member, "hello", "print(1)", "python"
            ),
            "reply": lambda: self.backend.create_reply(member, self.post, "hi"),
            "dm": lambda: self.backend.send_dm(member, int(self.owner["id"]), "hi"),
            "profile": lambda: self.backend.update_profile(
                member,
                bio="new bio",
                ascii_avatar="",
                accent_color="#7bd88f",
                status="online",
            ),
            "friend": lambda: self.backend.friend_action(
                member, int(self.other_mod["id"])
            ),
            # yanking and bookmarking are writes too: a mute stops both
            "yank": lambda: self.backend.yank_post(member, int(self.post)),
            "bookmark": lambda: self.backend.toggle_bookmark(
                member, int(self.post)
            ),
        }


class SuspendTests(SuspensionBase):
    async def test_a_suspension_records_its_expiry_and_reason(self):
        before = int(time.time())
        entry = await self.backend.suspend_user(
            self.owner["id"], "@Crt_Kid", 60, "spam in the feed"
        )
        self.assertEqual(entry["username"], "crt_kid")
        self.assertEqual(entry["suspend_reason"], "spam in the feed")
        self.assertGreaterEqual(entry["suspended_until"], before + 3600)

        stored = self._stored("crt_kid")
        self.assertEqual(int(stored["suspended_until"]), entry["suspended_until"])
        self.assertEqual(stored["suspend_reason"], "spam in the feed")
        # the account and its handle still exist: this is a mute, not a ban
        self.assertIsNotNone(await self.backend.get_user("crt_kid"))

    async def test_a_suspended_member_cannot_write_until_it_expires(self):
        await self.backend.suspend_user(
            self.mod["id"], "crt_kid", 1440, "spam in the feed"
        )

        for label, call in (await self._write_calls()).items():
            with self.subTest(write=label):
                with self.assertRaises(db.EnaidError) as caught:
                    await call()
                self.assertRegex(
                    str(caught.exception),
                    r"^Account suspended \([^)]+ left\): spam in the feed$",
                )

        # reads still work: a suspension is not a lockout
        self.assertEqual(len(await self.backend.list_posts()), 1)
        self.assertIsNotNone(await self.backend.get_user("crt_kid"))

    async def test_an_expired_suspension_unlocks_automatically(self):
        await self.backend.suspend_user(self.owner["id"], "crt_kid", 60, "spam")
        with self.backend.conn:
            self.backend.conn.execute(
                "UPDATE users SET suspended_until = ? WHERE id = ?",
                (int(time.time()) - 1, int(self.member["id"])),
            )

        post_id = await self.backend.add_post(
            self.member["id"], "back", "print(1)", "python"
        )
        self.assertIsNotNone(post_id)
        await self.backend.create_reply(
            self.member["id"], self.post, "back again"
        )
        await self.backend.send_dm(
            self.member["id"], int(self.owner["id"]), "hello"
        )

        # an expired row is not an active suspension
        self.assertEqual(await self.backend.suspended_users(self.owner["id"]), [])

    async def test_unsuspend_lifts_it_early(self):
        await self.backend.suspend_user(self.owner["id"], "crt_kid", 60, "spam")
        lifted = await self.backend.unsuspend_user(self.owner["id"], "@crt_kid")
        self.assertEqual(lifted, "crt_kid")

        stored = self._stored("crt_kid")
        self.assertEqual(int(stored["suspended_until"]), 0)
        self.assertEqual(stored["suspend_reason"], "")

        post_id = await self.backend.add_post(
            self.member["id"], "back", "print(1)", "python"
        )
        self.assertIsNotNone(post_id)

    async def test_unsuspending_a_clean_operator_reports_it(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.unsuspend_user(self.owner["id"], "crt_kid")
        self.assertEqual(str(caught.exception), "that operator is not suspended")

    async def test_only_a_moderator_can_suspend(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.suspend_user(
                self.member["id"], "tty_wizard", 60, "nope"
            )
        self.assertEqual(
            str(caught.exception), "only an [owner] or [mod] can suspend a user"
        )
        self.assertEqual(int(self._stored("tty_wizard")["suspended_until"]), 0)

    async def test_a_mod_cannot_suspend_the_owner(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.suspend_user(
                self.mod["id"], "orparton", 60, "nope"
            )
        self.assertEqual(
            str(caught.exception), "cannot suspend the [owner] account"
        )

    async def test_a_mod_cannot_suspend_another_mod(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.suspend_user(
                self.mod["id"], "tty_wizard", 60, "peer pressure"
            )
        self.assertEqual(
            str(caught.exception), "a [mod] cannot suspend another [mod]"
        )

    async def test_the_owner_may_suspend_a_mod(self):
        entry = await self.backend.suspend_user(
            self.owner["id"], "tty_wizard", 60, "cooling off"
        )
        self.assertEqual(entry["username"], "tty_wizard")
        with self.assertRaises(db.EnaidError):
            await self.backend.add_post(
                self.other_mod["id"], "still here", "print(1)", "python"
            )

    async def test_nobody_may_suspend_themselves(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.suspend_user(
                self.owner["id"], "orparton", 60, "self"
            )
        self.assertEqual(
            str(caught.exception), "you cannot suspend your own account"
        )

    async def test_an_unknown_handle_reports_it(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.suspend_user(self.owner["id"], "nobody", 60, "")
        self.assertEqual(str(caught.exception), "no such user")

    async def test_durations_are_positive_and_capped_at_a_year(self):
        for bad in (0, -5, SUSPEND_MAX_MINUTES + 1, "soon"):
            with self.subTest(duration=bad):
                with self.assertRaises(db.EnaidError):
                    normalize_suspend_minutes(bad)

        self.assertEqual(normalize_suspend_minutes("60"), 60)
        self.assertEqual(normalize_suspend_minutes(SUSPEND_MAX_MINUTES), 525600)

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.suspend_user(
                self.owner["id"], "crt_kid", SUSPEND_MAX_MINUTES + 1, "forever"
            )
        self.assertEqual(
            str(caught.exception), "a suspension may last at most 365 days"
        )

    async def test_the_reason_is_sanitized_and_defaulted(self):
        await self.backend.suspend_user(
            self.owner["id"], "crt_kid", 60, "\x1b[31mspam\x1b[0m\n\tand\rmore"
        )
        stored = self._stored("crt_kid")["suspend_reason"]
        self.assertNotIn("\x1b", stored)
        self.assertNotIn("\n", stored)
        self.assertEqual(stored, "spam andmore")

        await self.backend.suspend_user(self.owner["id"], "crt_kid", 60, "   ")
        self.assertEqual(
            self._stored("crt_kid")["suspend_reason"], DEFAULT_SUSPEND_REASON
        )

        with patch.dict(
            os.environ, {"ENAID_BLOCKED_TERMS": "badword"}, clear=False
        ):
            await self.backend.suspend_user(
                self.owner["id"], "crt_kid", 60, "you b4dw0rd"
            )
        self.assertEqual(
            self._stored("crt_kid")["suspend_reason"], DEFAULT_SUSPEND_REASON
        )

    async def test_active_suspensions_are_listed_for_moderators_only(self):
        await self.backend.suspend_user(self.owner["id"], "crt_kid", 1440, "spam")
        await self.backend.suspend_user(
            self.owner["id"], "tty_wizard", 60, "cooling off"
        )

        active = await self.backend.suspended_users(self.mod["id"])
        self.assertEqual(
            [entry["username"] for entry in active], ["tty_wizard", "crt_kid"]
        )
        self.assertEqual(active[0]["suspend_reason"], "cooling off")
        self.assertGreater(active[0]["suspended_until"], int(time.time()))

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.suspended_users(self.member["id"])
        self.assertEqual(
            str(caught.exception), "only an [owner] or [mod] can list suspensions"
        )

    async def test_a_suspension_never_reaches_the_wall_of_shame(self):
        bad = await self.backend.create_user(
            "badactor",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret5",
        )
        await self.backend.ban_user(
            self.owner["id"], bad["id"], "posted fork bomb", on_wall_of_shame=True
        )
        await self.backend.suspend_user(self.owner["id"], "crt_kid", 60, "spam")

        wall = await self.backend.banned_users()
        self.assertEqual([entry["username"] for entry in wall], ["badactor"])
        self.assertNotIn(
            "crt_kid", [entry["username"] for entry in wall]
        )

    async def test_the_public_user_dict_hides_suspensions(self):
        await self.backend.suspend_user(self.owner["id"], "crt_kid", 60, "spam")
        stored = self._stored("crt_kid")
        self.assertGreater(int(stored["suspended_until"]), 0)

        public = await self.backend.get_user_by_id(self.member["id"])
        self.assertNotIn("suspended_until", public)
        self.assertNotIn("suspend_reason", public)
        peers = await self.backend.list_users(self.owner["id"])
        for peer in peers:
            self.assertNotIn("suspended_until", peer)
            self.assertNotIn("suspend_reason", peer)


class SuspensionMessageTests(unittest.TestCase):
    def test_the_remaining_time_is_coarse_and_readable(self):
        self.assertEqual(format_remaining(3661), "1h 1m")
        self.assertEqual(format_remaining(90061), "1d 1h")
        self.assertEqual(format_remaining(90), "1m")
        self.assertEqual(format_remaining(40), "40s")

        now = 1_000_000
        self.assertEqual(
            suspension_error(
                {"suspended_until": now + 3661, "suspend_reason": "spam"},
                now=now,
            ),
            "Account suspended (1h 1m left): spam",
        )
        self.assertIsNone(
            suspension_error({"suspended_until": now - 1}, now=now)
        )
        self.assertEqual(
            suspension_error({"suspended_until": now + 60}, now=now),
            "Account suspended (1m left): violated rules",
        )


class SuspendScreenTests(SuspensionBase):
    """The mod console grows a Timed Suspension section."""

    def _app(self, operator):
        from textual.app import App

        from main import MainScreen

        backend = self.backend
        css = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

        class SuspendApp(App):
            CSS_PATH = css

            def __init__(self):
                super().__init__()
                self.db = db.Database(backend)
                self.operator = operator

            def set_operator(self, user):
                self.operator = user

            def on_mount(self):
                self.push_screen(MainScreen())

        return SuspendApp()

    async def test_the_console_offers_timed_suspension(self):
        from textual.widgets import Input

        from widgets import ActionLabel, ModerationModal

        app = self._app(self.mod)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            self.assertIsInstance(app.screen, ModerationModal)
            self.assertEqual(len(app.screen.query("#mod-suspend")), 1)
            self.assertEqual(len(app.screen.query("#mod-suspend-reason")), 1)
            for minutes in (60, 1440, 10080, 43200):
                self.assertEqual(
                    len(app.screen.query(f"#mod-suspend-{minutes}")), 1
                )
            self.assertEqual(len(app.screen.query("#mod-suspend-go")), 1)
            self.assertEqual(len(app.screen.query("#mod-unsuspend-go")), 1)
            self.assertEqual(len(app.screen.query("#mod-suspended")), 1)
            self.assertEqual(len(app.screen.query("#mod-ban")), 1)

            # a preset moves the chosen duration without touching the label
            app.screen.query_one("#mod-suspend-1440", ActionLabel).action_press()
            await pilot.pause()
            self.assertEqual(app.screen._suspend_minutes, 1440)

            # suspension still needs a handle
            app.screen.query_one("#mod-suspend-go", ActionLabel).action_press()
            await pilot.pause()
            self.assertIn("enter a @username", app.screen.query_one("#mod-hint").content.plain)

            app.screen.query_one("#mod-suspend", Input).value = "crt_kid"
            app.screen.query_one("#mod-suspend-reason", Input).value = "spam"
            app.screen.query_one("#mod-suspend-go", ActionLabel).action_press()
            await pilot.pause()
            await app.screen._reload_suspended()
            await pilot.pause()

            stored = self._stored("crt_kid")
            self.assertGreater(int(stored["suspended_until"]), int(time.time()))
            self.assertEqual(stored["suspend_reason"], "spam")
            body = app.screen.query_one("#mod-suspended").content.plain
            self.assertIn("@crt_kid", body)
            self.assertIn("spam", body)

            await pilot.press("escape")
            await pilot.pause()

    async def test_the_member_screen_does_not_open_moderation(self):
        app = self._app(self.member)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            from widgets import ModerationModal

            self.assertNotIsInstance(app.screen, ModerationModal)


if __name__ == "__main__":
    unittest.main()
