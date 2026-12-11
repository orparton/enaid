"""Link-GitHub tests: an existing passcode account gains github_id and [gh].

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import SQLiteBackend  # noqa: E402


class LinkGithubBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        # drop the offline seed so ids and accounts are predictable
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
        self.other = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret2",
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def test_link_attaches_github_id_to_an_existing_passcode_account(self):
        await self.backend.add_post(self.user["id"], "old post", "print(1)", "python")
        before = await self.backend.get_user_by_id(self.user["id"])

        with patch.object(
            db, "github_profile", AsyncMock(return_value=(4242, "hexwitch"))
        ):
            updated = await self.backend.link_github(
                self.user["id"], "gho_token", passcode="secret1"
            )

        self.assertEqual(updated["id"], before["id"])
        self.assertEqual(updated["username"], "hexwitch")
        self.assertEqual(updated["github_id"], 4242)
        self.assertEqual(updated["github_login"], "hexwitch")
        self.assertIn("gh", updated["badges"])
        # nothing else about the operator moved
        self.assertEqual(updated["is_owner"], before["is_owner"])
        self.assertEqual(updated["bio"], "art")
        self.assertEqual(updated["accent_color"], "#ff5f5f")

        posts = await self.backend.list_posts()
        self.assertEqual([post["user_id"] for post in posts], [self.user["id"]])

        # the original passcode still opens the same, now-linked row
        signed_in = await self.backend.login_or_register("hexwitch", "secret1")
        self.assertEqual(signed_in["id"], self.user["id"])
        self.assertIn("gh", signed_in["badges"])

    async def test_rejects_a_github_id_linked_to_another_account(self):
        with patch.object(
            db, "github_profile", AsyncMock(return_value=(4242, "hexwitch"))
        ):
            await self.backend.link_github(
                self.user["id"], "gho_token", passcode="secret1"
            )

        with patch.object(
            db, "github_profile", AsyncMock(return_value=(4242, "crt_kid"))
        ):
            with self.assertRaises(db.EnaidError) as caught:
                await self.backend.link_github(
                    self.other["id"], "gho_token", passcode="secret2"
                )

        self.assertIn(
            "GitHub account already linked to another user", str(caught.exception)
        )
        untouched = await self.backend.get_user_by_id(self.other["id"])
        self.assertIsNone(untouched.get("github_id"))
        self.assertNotIn("gh", untouched["badges"])
        # the original owner keeps its link
        owner = await self.backend.get_user_by_id(self.user["id"])
        self.assertEqual(owner["github_id"], 4242)

    async def test_relinking_the_same_account_survives_a_reload(self):
        with patch.object(
            db, "github_profile", AsyncMock(return_value=(4242, "hexwitch"))
        ):
            await self.backend.link_github(
                self.user["id"], "gho_token", passcode="secret1"
            )
            again = await self.backend.link_github(
                self.user["id"], "gho_token", passcode="secret1"
            )

        self.assertEqual(again["github_id"], 4242)

        fresh = SQLiteBackend(self.backend.path)
        await fresh.initialize()
        try:
            reloaded = await fresh.get_user_by_id(self.user["id"])
            self.assertEqual(reloaded["github_id"], 4242)
            self.assertEqual(reloaded["github_login"], "hexwitch")
            self.assertIn("gh", reloaded["badges"])
        finally:
            await fresh.close()

    async def test_link_keeps_an_owner_row_official(self):
        official = await self.backend.create_user(
            "orparton",
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            passcode="secret3",
        )
        before = await self.backend.get_user_by_id(official["id"])

        with patch.object(
            db, "github_profile", AsyncMock(return_value=(99, "orparton"))
        ):
            updated = await self.backend.link_github(
                official["id"], "gho_token", passcode="secret3"
            )

        self.assertEqual(updated["is_owner"], before["is_owner"])
        self.assertEqual(updated["badges"][:2], ["owner", "gh"])


class EditProfileLinkUiTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _user(**fields):
        user = {
            "id": 4,
            "username": "hexwitch",
            "status": "online",
            "accent_color": "#ff5f5f",
            "bio": "",
            "ascii_avatar": "",
            "github_id": None,
            "github_login": "",
            "badges": [],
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

    async def test_unlinked_profile_offers_the_link_button(self):
        from textual.css.query import NoMatches
        from textual.widgets import Static

        from widgets import ActionLabel

        app = await self._mount(self._user())
        async with app.run_test() as pilot:
            await pilot.pause()
            button = app.screen.query_one("#edit-github", ActionLabel)
            self.assertEqual(button.label, "[ link github ]")
            with self.assertRaises(NoMatches):
                app.screen.query_one("#edit-github-status", Static)

    async def test_a_successful_link_swaps_the_button_for_the_status_line(self):
        from textual.widgets import Static

        from widgets import ActionLabel

        app = await self._mount(self._user())
        async with app.run_test() as pilot:
            await pilot.pause()
            modal = app.screen
            modal.user = self._user(github_id=4242, github_login="hexwitch", badges=["gh"])
            await modal._show_linked()
            await pilot.pause()

            button = modal.query_one("#edit-github", ActionLabel)
            self.assertFalse(button.display)
            status = modal.query_one("#edit-github-status", Static).render()
            self.assertIn("github linked", status.plain)
            self.assertIn("@hexwitch", status.plain)
            self.assertIn("[gh]", status.plain)

    async def test_linked_profile_shows_status_instead_of_the_button(self):
        from textual.css.query import NoMatches
        from textual.widgets import Static

        from widgets import ActionLabel

        app = await self._mount(
            self._user(
                github_id=4242,
                github_login="hexwitch",
                badges=["gh"],
            )
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            with self.assertRaises(NoMatches):
                app.screen.query_one("#edit-github", ActionLabel)
            status = app.screen.query_one("#edit-github-status", Static).render()
            self.assertIn("github linked", status.plain)
            self.assertIn("@hexwitch", status.plain)
            self.assertIn("[gh]", status.plain)


if __name__ == "__main__":
    unittest.main()
