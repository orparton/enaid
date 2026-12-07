"""v0.3 wave 2: [owner] moderation console, replies, and private DMs.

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
    BLOCKED_CONTENT_ERROR,
    SQLiteBackend,
)


class WaveTwoBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM post_replies")
            self.backend.conn.execute("DELETE FROM direct_messages")
            self.backend.conn.execute("DELETE FROM post_yanks")
            self.backend.conn.execute("DELETE FROM friendships")
            self.backend.conn.execute("DELETE FROM posts")
            self.backend.conn.execute("DELETE FROM banned_usernames")
            self.backend.conn.execute("DELETE FROM users")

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
        self.other = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret3",
        )
        self.post = await self.backend.add_post(
            self.member["id"], "token bucket", "pub struct Bucket;", "rust"
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()


class ModerationConsoleTests(WaveTwoBase):
    async def test_the_banned_list_is_owner_only_and_sorted(self):
        self.assertEqual(await self.backend.banned_usernames(self.owner["id"]), [])

        await self.backend.ban_user(self.owner["id"], self.member["id"])
        await self.backend.ban_user(self.owner["id"], self.other["id"])
        self.assertEqual(
            await self.backend.banned_usernames(self.owner["id"]),
            ["crt_kid", "hexwitch"],
        )

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.banned_usernames(self.member["id"])
        self.assertEqual(
            str(caught.exception), "only an [owner] or [mod] can list banned usernames"
        )

    async def test_a_badge_can_be_granted_and_removed(self):
        updated = await self.backend.grant_badge(
            self.owner["id"], self.member["id"], "bug-hunter"
        )
        self.assertIn("bug-hunter", updated["badges"])

        # granting twice is idempotent, not a duplicate entry
        again = await self.backend.grant_badge(
            self.owner["id"], self.member["id"], "bug-hunter"
        )
        self.assertEqual(again["badges"].count("bug-hunter"), 1)

        removed = await self.backend.grant_badge(
            self.owner["id"], self.member["id"], "bug-hunter", remove=True
        )
        self.assertNotIn("bug-hunter", removed["badges"])

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.grant_badge(
                self.owner["id"], self.member["id"], "bug-hunter", remove=True
            )
        self.assertEqual(
            str(caught.exception), "that operator does not hold that badge"
        )

    async def test_only_an_owner_can_grant_or_remove_a_badge(self):
        with self.assertRaises(db.EnaidError):
            await self.backend.grant_badge(
                self.member["id"], self.other["id"], "vip"
            )

    async def test_banning_drops_replies_and_direct_messages_too(self):
        await self.backend.create_reply(
            self.other["id"], self.post, "a reply that must go"
        )
        await self.backend.send_dm(self.other["id"], self.member["id"], "hello")
        await self.backend.ban_user(self.owner["id"], self.other["id"])

        with self.backend.conn:
            replies = self.backend.conn.execute(
                "SELECT COUNT(*) FROM post_replies WHERE user_id = ?",
                (self.other["id"],),
            ).fetchone()[0]
            messages = self.backend.conn.execute(
                """SELECT COUNT(*) FROM direct_messages
                   WHERE sender_id = ? OR recipient_id = ?""",
                (self.other["id"], self.other["id"]),
            ).fetchone()[0]
        self.assertEqual(replies, 0)
        self.assertEqual(messages, 0)

    async def test_unban_restores_the_handle(self):
        await self.backend.ban_user(self.owner["id"], self.member["id"])
        lifted = await self.backend.unban_username(self.owner["id"], "@HexWitch")
        self.assertEqual(lifted, "hexwitch")
        self.assertEqual(await self.backend.banned_usernames(self.owner["id"]), [])


class ReplyTests(WaveTwoBase):
    async def test_a_reply_is_attached_to_its_post_in_the_feed(self):
        await self.backend.create_reply(self.other["id"], self.post, "nice bucket")
        posts = await self.backend.list_posts()
        stored = next(post for post in posts if post["id"] == self.post)
        self.assertEqual(stored["reply_count"], 1)
        self.assertEqual(stored["replies"][0]["body"], "nice bucket")
        self.assertEqual(stored["replies"][0]["username"], "crt_kid")

    async def test_reply_bodies_lose_escapes_and_control_characters(self):
        reply = await self.backend.create_reply(
            self.member["id"], self.post, "\x1b[31mred\x1b[0m\x07 hi"
        )
        self.assertEqual(reply["body"], "red hi")

    async def test_an_empty_or_oversized_reply_is_refused(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.create_reply(self.member["id"], self.post, "   ")
        self.assertEqual(str(caught.exception), "a reply is required")

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.create_reply(self.member["id"], self.post, "x" * 501)
        self.assertEqual(str(caught.exception), "a reply must be under 500 chars")

    async def test_a_reply_is_filtered(self):
        with patch.dict(os.environ, {"ENAID_BLOCKED_TERMS": "meanie"}, clear=False):
            with self.assertRaises(db.EnaidError) as caught:
                await self.backend.create_reply(
                    self.member["id"], self.post, "you m3anie"
                )
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)
        self.assertEqual(await self.backend.list_replies(self.post), [])

    async def test_the_author_and_the_owner_may_delete_a_reply(self):
        reply = await self.backend.create_reply(
            self.member["id"], self.post, "delete me"
        )
        with self.assertRaises(db.EnaidError):
            await self.backend.delete_reply(self.other["id"], reply["id"])

        await self.backend.delete_reply(self.owner["id"], reply["id"])
        self.assertEqual(await self.backend.list_replies(self.post), [])

        reply = await self.backend.create_reply(
            self.member["id"], self.post, "mine to remove"
        )
        await self.backend.delete_reply(self.member["id"], reply["id"])
        self.assertEqual(await self.backend.list_replies(self.post), [])


class DirectMessageTests(WaveTwoBase):
    async def test_a_message_lands_in_both_conversations(self):
        await self.backend.send_dm(self.member["id"], self.other["id"], "hello there")

        sent = await self.backend.dm_conversations(self.member["id"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["peer_id"], self.other["id"])
        self.assertEqual(sent[0]["username"], "crt_kid")
        self.assertEqual(sent[0]["unread"], 0)
        self.assertEqual(sent[0]["messages"][0]["body"], "hello there")

        received = await self.backend.dm_conversations(self.other["id"])
        self.assertEqual(received[0]["peer_id"], self.member["id"])
        self.assertEqual(received[0]["unread"], 1)

    async def test_unread_counts_track_mark_dms_read(self):
        await self.backend.send_dm(self.member["id"], self.other["id"], "one")
        await self.backend.send_dm(self.member["id"], self.other["id"], "two")
        self.assertEqual(await self.backend.unread_dm_count(self.other["id"]), 2)

        marked = await self.backend.mark_dms_read(self.other["id"])
        self.assertEqual(marked, 2)
        self.assertEqual(await self.backend.unread_dm_count(self.other["id"]), 0)

        conversations = await self.backend.dm_conversations(self.other["id"])
        self.assertEqual(conversations[0]["unread"], 0)
        self.assertTrue(
            all(int(message["is_read"]) == 1 for message in conversations[0]["messages"])
        )

    async def test_a_message_is_sanitized_and_limited(self):
        message_id = await self.backend.send_dm(
            self.member["id"], self.other["id"], "\x1b[2Jhello\x00"
        )
        self.assertGreater(message_id, 0)
        conversations = await self.backend.dm_conversations(self.other["id"])
        self.assertEqual(conversations[0]["messages"][0]["body"], "hello")

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.send_dm(
                self.member["id"], self.other["id"], "x" * 1001
            )
        self.assertEqual(str(caught.exception), "a message must be under 1000 chars")

    async def test_a_message_is_filtered_and_self_dms_are_refused(self):
        with patch.dict(os.environ, {"ENAID_BLOCKED_TERMS": "meanie"}, clear=False):
            with self.assertRaises(db.EnaidError) as caught:
                await self.backend.send_dm(
                    self.member["id"], self.other["id"], "hey meanie"
                )
        self.assertEqual(str(caught.exception), BLOCKED_CONTENT_ERROR)

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.send_dm(self.member["id"], self.member["id"], "hi")
        self.assertEqual(str(caught.exception), "you cannot message yourself")

        self.assertEqual(await self.backend.dm_conversations(self.member["id"]), [])


class WaveTwoScreenTests(WaveTwoBase):
    """The footer advertises the new keys, and they open the right modal."""

    def _app(self, operator):
        from textual.app import App

        from main import MainScreen

        backend = self.backend
        css = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

        class WaveTwoApp(App):
            CSS_PATH = css

            def __init__(self):
                super().__init__()
                self.db = db.Database(backend)
                self.operator = operator

            def set_operator(self, user):
                self.operator = user

            def on_mount(self):
                self.push_screen(MainScreen())

        return WaveTwoApp()

    async def test_member_keybar_has_reply_and_inbox_but_no_mod(self):
        app = self._app(self.member)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertIn("r:reply", bar)
            self.assertIn("i:inbox", bar)
            self.assertNotIn("x:mod", bar)
            self.assertNotIn("p:pin", bar)

    async def test_owner_footer_leaves_moderation_to_settings(self):
        app = self._app(self.owner)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertIn("o:settings", bar)
            self.assertNotIn("x:mod", bar)
            self.assertNotIn("p:pin", bar)

    async def test_unread_inbox_is_highlighted_in_the_footer(self):
        await self.backend.send_dm(self.other["id"], self.member["id"], "ping")
        app = self._app(self.member)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertIn("i:inbox (1)", bar)

    async def test_i_opens_the_inbox_and_r_opens_replies(self):
        from widgets import InboxModal, RepliesModal

        app = self._app(self.member)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            self.assertIsInstance(app.screen, InboxModal)
            await pilot.press("escape")
            await pilot.pause()

            await pilot.press("r")
            await pilot.pause()
            self.assertIsInstance(app.screen, RepliesModal)
            await pilot.press("escape")
            await pilot.pause()

    async def test_only_the_owner_opens_the_moderation_console(self):
        from widgets import ModerationModal

        app = self._app(self.member)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ModerationModal)

        app = self._app(self.owner)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            self.assertIsInstance(app.screen, ModerationModal)


if __name__ == "__main__":
    unittest.main()
