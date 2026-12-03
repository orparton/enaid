"""Moderation: permanent handle bans and the server-side content filter.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import (  # noqa: E402
    BANNED_USERNAME_ERROR,
    BLOCKED_CONTENT_ERROR,
    SQLiteBackend,
    has_blocked_content,
    normalize_for_filter,
)


class ModerationBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM post_yanks")
            self.backend.conn.execute("DELETE FROM friendships")
            self.backend.conn.execute("DELETE FROM posts")
            self.backend.conn.execute("DELETE FROM users")
            self.backend.conn.execute("DELETE FROM banned_usernames")

        self.owner = await self.backend.create_user(
            "orparton",
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            passcode="secret1",
        )
        self.member = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret2",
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


class BannedUsernameTests(ModerationBase):
    async def test_banning_records_the_lowercase_handle(self):
        await self.backend.ban_user(self.owner["id"], self.member["id"])
        self.assertEqual(await self._banned_handles(), ["hexwitch"])
        self.assertIsNone(await self.backend.get_user("hexwitch"))

    async def test_a_banned_handle_cannot_register_again(self):
        await self.backend.ban_user(self.owner["id"], self.member["id"])

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.login_or_register("hexwitch", "brandnew1")
        self.assertEqual(str(caught.exception), BANNED_USERNAME_ERROR)
        self.assertIsNone(await self.backend.get_user("hexwitch"))

    async def test_the_ban_ignores_handle_case(self):
        await self.backend.ban_user(self.owner["id"], self.member["id"])
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.login_or_register("HexWitch", "brandnew1")
        self.assertEqual(str(caught.exception), BANNED_USERNAME_ERROR)

    async def test_a_banned_handle_cannot_return_through_github(self):
        await self.backend.ban_user(self.owner["id"], self.member["id"])
        with patch.object(
            db, "github_profile", AsyncMock(return_value=(4242, "hexwitch"))
        ):
            with self.assertRaises(db.EnaidError) as caught:
                await self.backend.github_login("gho_token")
        self.assertEqual(str(caught.exception), BANNED_USERNAME_ERROR)
        self.assertIsNone(await self.backend.get_user("hexwitch"))

    async def test_unban_restores_eligibility(self):
        await self.backend.ban_user(self.owner["id"], self.member["id"])
        handle = await self.backend.unban_username(self.owner["id"], "@HexWitch")
        self.assertEqual(handle, "hexwitch")
        self.assertEqual(await self._banned_handles(), [])

        signed_in = await self.backend.login_or_register("hexwitch", "brandnew1")
        self.assertEqual(signed_in["username"], "hexwitch")

    async def test_only_an_owner_can_unban(self):
        await self.backend.ban_user(self.owner["id"], self.member["id"])
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.unban_username(self.member["id"], "hexwitch")
        self.assertEqual(
            str(caught.exception), "only an [owner] or [mod] can unban a username"
        )
        self.assertEqual(await self._banned_handles(), ["hexwitch"])

    async def test_unbanning_an_unknown_handle_reports_it(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.unban_username(self.owner["id"], "nobody")
        self.assertEqual(str(caught.exception), "that handle is not banned")

    async def test_banning_a_second_handle_keeps_the_first_ban(self):
        other = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret3",
        )
        await self.backend.ban_user(self.owner["id"], self.member["id"])
        await self.backend.ban_user(self.owner["id"], other["id"])
        self.assertEqual(await self._banned_handles(), ["crt_kid", "hexwitch"])


class ContentFilterTests(ModerationBase):
    def setUp(self):
        self._env = patch.dict(
            os.environ, {"ENAID_BLOCKED_TERMS": "badword, meanie"}, clear=False
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()

    async def test_a_plain_blocked_handle_is_refused(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.login_or_register("badword", "secret9")
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)
        self.assertIsNone(await self.backend.get_user("badword"))

    async def test_leetspeak_is_folded_back_to_letters(self):
        self.assertEqual(normalize_for_filter("b4dw0rd"), "badword")
        self.assertEqual(normalize_for_filter("B@d-W0rd"), "badword")
        self.assertEqual(normalize_for_filter("$h1t"), "shit")

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.login_or_register("b4dw0rd", "secret9")
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)

    async def test_clean_content_passes_the_filter(self):
        signed_in = await self.backend.login_or_register("clean_user", "secret9")
        self.assertEqual(signed_in["username"], "clean_user")
        self.assertFalse(has_blocked_content(["a friendly bio about rust"]))

    async def test_blocked_bio_or_status_is_refused(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.update_profile(
                self.member["id"],
                bio="you are a b4dw0rd",
                ascii_avatar="",
                accent_color="#7bd88f",
                status="online",
            )
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.update_profile(
                self.member["id"],
                bio="",
                ascii_avatar="",
                accent_color="#7bd88f",
                status="b@dword",
            )
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)

        # nothing was written
        stored = await self.backend.get_user_by_id(self.member["id"])
        self.assertEqual(stored["bio"], "")
        self.assertEqual(stored["status"], "online")

    async def test_blocked_posts_are_refused(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.add_post(
                self.member["id"], "just a caption", "meanie in code", "python"
            )
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)
        self.assertEqual(await self.backend.list_posts(), [])

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.add_post(
                self.member["id"], "b@dw0rd", "print(1)", "python"
            )
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)

    async def test_clean_posts_still_ship(self):
        post_id = await self.backend.add_post(
            self.member["id"], "token bucket", "pub struct Bucket;", "rust"
        )
        self.assertIsNotNone(post_id)
        self.assertEqual(len(await self.backend.list_posts()), 1)


class NoStoredWordListTests(unittest.IsolatedAsyncioTestCase):
    """The repository stores no word list; operators supply their own terms."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM post_yanks")
            self.backend.conn.execute("DELETE FROM friendships")
            self.backend.conn.execute("DELETE FROM posts")
            self.backend.conn.execute("DELETE FROM users")
        self.member = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret2",
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def test_nothing_is_blocked_without_configured_terms(self):
        with patch.dict(os.environ, {"ENAID_BLOCKED_TERMS": ""}, clear=False):
            self.assertEqual(db.blocked_terms(), ())
            self.assertFalse(db.has_blocked_content(["bastard"]))

            post_id = await self.backend.add_post(
                self.member["id"], "bastard", "print(1)", "python"
            )
        self.assertIsNotNone(post_id)

    async def test_configured_terms_still_apply(self):
        with patch.dict(os.environ, {"ENAID_BLOCKED_TERMS": "wibble"}, clear=False):
            self.assertTrue(db.has_blocked_content(["a w1bble moment"]))
            with self.assertRaises(db.EnaidError) as caught:
                await self.backend.add_post(
                    self.member["id"], "w1bble", "print(1)", "python"
                )
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)


if __name__ == "__main__":
    unittest.main()
