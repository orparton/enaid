"""GitHub-only lock tests: passcode login closes, github login still works.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import GITHUB_LOCK_ERROR, SQLiteBackend  # noqa: E402


class GithubOnlyLockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM post_yanks")
            self.backend.conn.execute("DELETE FROM friendships")
            self.backend.conn.execute("DELETE FROM posts")
            self.backend.conn.execute("DELETE FROM users")

        self.user = await self.backend.create_user(
            "hexwitch",
            bio="art",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret1",
        )
        self.linked = await self._link(self.user, 4242)

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def _link(self, user, github_id, handle="hexwitch", passcode="secret1"):
        with patch.object(
            db, "github_profile", AsyncMock(return_value=(github_id, handle))
        ):
            return await self.backend.link_github(
                user["id"], "gho_token", passcode=passcode
            )

    async def _save(self, user_id, github_only=None, **fields):
        payload = {
            "bio": "",
            "ascii_avatar": "",
            "accent_color": "#7bd88f",
            "status": "online",
        }
        payload.update(fields)
        await self.backend.update_profile(user_id, github_only=github_only, **payload)

    async def test_enabling_the_lock_blocks_passcode_login(self):
        await self._save(self.linked["id"], github_only=1)
        stored = await self.backend.get_user_by_id(self.linked["id"])
        self.assertEqual(int(stored["github_only"]), 1)

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.login_or_register("hexwitch", "secret1")
        self.assertEqual(str(caught.exception), GITHUB_LOCK_ERROR)

    async def test_locked_account_still_signs_in_with_github(self):
        await self._save(self.linked["id"], github_only=1)

        with patch.object(
            db, "github_profile", AsyncMock(return_value=(4242, "hexwitch"))
        ):
            signed_in = await self.backend.github_login("gho_token")

        self.assertEqual(signed_in["id"], self.linked["id"])
        self.assertEqual(signed_in["username"], "hexwitch")
        self.assertIn("gh", signed_in["badges"])
        self.assertEqual(int(signed_in["github_only"]), 1)

    async def test_cannot_lock_without_a_linked_github_account(self):
        bare = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret2",
        )
        with self.assertRaises(db.EnaidError) as caught:
            await self._save(bare["id"], github_only=1)
        self.assertIn("link a github account", str(caught.exception))

        self.assertEqual(
            int((await self.backend.get_user_by_id(bare["id"]))["github_only"] or 0), 0
        )
        # passcode login still works for the untouched row
        signed_in = await self.backend.login_or_register("crt_kid", "secret2")
        self.assertEqual(signed_in["id"], bare["id"])

    async def test_unlocking_restores_passcode_login(self):
        await self._save(self.linked["id"], github_only=1)
        await self._save(self.linked["id"], github_only=0)

        signed_in = await self.backend.login_or_register("hexwitch", "secret1")
        self.assertEqual(signed_in["id"], self.linked["id"])
        self.assertEqual(int(signed_in["github_only"]), 0)

    async def test_saving_a_profile_without_the_flag_keeps_the_lock(self):
        await self._save(self.linked["id"], github_only=1)
        await self._save(self.linked["id"], status="away")

        stored = await self.backend.get_user_by_id(self.linked["id"])
        self.assertEqual(int(stored["github_only"]), 1)
        self.assertEqual(stored["status"], "away")

    async def test_owner_auto_locks_when_github_is_linked(self):
        official = await self.backend.create_user(
            "orparton",
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            passcode="secret3",
        )
        linked = await self._link(
            official, 777, handle="orparton", passcode="secret3"
        )
        self.assertEqual(int(linked["github_only"]), 1)

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.login_or_register("orparton", "secret3")
        self.assertEqual(str(caught.exception), GITHUB_LOCK_ERROR)

    async def test_linking_needs_the_current_passcode(self):
        other = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#a78bfa",
            passcode="secret2",
        )
        with patch.object(
            db, "github_profile", AsyncMock(return_value=(99, "crt_kid"))
        ):
            # a bare session (or a wrong guess) must not bind an identity
            with self.assertRaises(db.AuthError):
                await self.backend.link_github(other["id"], "gho_token")
            with self.assertRaises(db.AuthError):
                await self.backend.link_github(
                    other["id"], "gho_token", passcode="nope-nope"
                )

        untouched = await self.backend.get_user_by_id(other["id"])
        self.assertIsNone(untouched.get("github_id"))

    async def test_a_linked_login_still_owes_the_2fa_code(self):
        secret = (await self.backend.begin_totp_setup(self.linked["id"]))["secret"]
        code = db.totp_code_at(secret, int(time.time()) // db.TOTP_STEP_SECONDS)
        await self.backend.confirm_totp_setup(self.linked["id"], code)

        with patch.object(
            db, "github_profile", AsyncMock(return_value=(4242, "hexwitch"))
        ):
            # github proves one factor; with 2fa on it is not a session yet
            gate = await self.backend.github_login("gho_token")
            self.assertEqual(gate, {"requires_2fa": True})
            signed = await self.backend.github_login("gho_token", totp_code=code)

        self.assertEqual(int(signed["id"]), self.linked["id"])

    async def test_owner_with_github_id_is_locked_even_without_the_flag(self):
        # a row from before the column existed: is_owner + github_id, flag 0
        official = await self.backend.create_user(
            "orparton",
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            passcode="secret3",
        )
        with self.backend.conn:
            self.backend.conn.execute(
                "UPDATE users SET github_id = ?, github_only = 0 WHERE id = ?",
                (777, official["id"]),
            )

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.login_or_register("orparton", "secret3")
        self.assertEqual(str(caught.exception), GITHUB_LOCK_ERROR)


class GithubOnlyToggleUiTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _user(**fields):
        user = {
            "id": 4,
            "username": "hexwitch",
            "status": "online",
            "accent_color": "#ff5f5f",
            "bio": "",
            "ascii_avatar": "",
            "github_id": 4242,
            "github_login": "hexwitch",
            "github_only": 0,
            "badges": ["gh"],
        }
        user.update(fields)
        return user

    async def _mount(self, user):
        from textual.app import App, ComposeResult
        from textual.widgets import Static

        from widgets import EditProfileModal

        class ModalTestApp(App):
            def compose(self) -> ComposeResult:
                yield Static("host")

            def on_mount(self) -> None:
                self.push_screen(EditProfileModal(user))

        app = ModalTestApp()
        return app

    async def test_linked_account_shows_an_unchecked_lock_toggle(self):
        from widgets import ActionLabel

        app = await self._mount(self._user())
        async with app.run_test() as pilot:
            await pilot.pause()
            toggle = app.screen.query_one("#edit-github-only", ActionLabel)
            self.assertEqual(toggle.label, "[ ] lock account to github login only")

    async def test_a_locked_account_shows_a_checked_toggle(self):
        from widgets import ActionLabel

        app = await self._mount(self._user(github_only=1))
        async with app.run_test() as pilot:
            await pilot.pause()
            toggle = app.screen.query_one("#edit-github-only", ActionLabel)
            self.assertEqual(toggle.label, "[x] lock account to github login only")

    async def test_clicking_the_toggle_flips_it_and_saves_the_flag(self):
        from widgets import ActionLabel

        app = await self._mount(self._user())
        async with app.run_test() as pilot:
            await pilot.pause()
            toggle = app.screen.query_one("#edit-github-only", ActionLabel)
            toggle.action_press()
            await pilot.pause()
            self.assertEqual(toggle.label, "[x] lock account to github login only")
            self.assertEqual(app.screen._github_only, True)

    async def test_an_unlinked_account_never_sees_the_lock_toggle(self):
        from textual.css.query import NoMatches

        from widgets import ActionLabel

        app = await self._mount(self._user(github_id=None, github_login="", badges=[]))
        async with app.run_test() as pilot:
            await pilot.pause()
            with self.assertRaises(NoMatches):
                app.screen.query_one("#edit-github-only", ActionLabel)


if __name__ == "__main__":
    unittest.main()
