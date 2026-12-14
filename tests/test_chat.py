"""v0.5 [ CHAT ]: the rolling IRC window, its writes, and the client checks.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import CHAT_DEFAULT, CHAT_KEEP, MAX_CHAT, SQLiteBackend, EnaidError  # noqa: E402
from modals import (  # noqa: E402
    CHAT_IDLE_SECONDS,
    CHAT_POLL_SECONDS,
    chat_poll_delay,
    chat_should_poll,
)
from widgets import chat_line_text, chat_notice_text, chat_stamp  # noqa: E402


class ChatBackendTests(unittest.IsolatedAsyncioTestCase):
    """The offline backend runs the same rules the relay enforces."""

    async def asyncSetUp(self):
        db.reset_chat_limits()
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM chat_messages")
            self.backend.conn.execute("DELETE FROM mod_audit")
            self.backend.conn.execute("DELETE FROM users")

        self.member = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret1",
        )
        self.mod = await self.backend.create_user(
            "nightmod",
            bio="",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret1",
        )
        with self.backend.conn:
            self.backend.conn.execute(
                "UPDATE users SET is_mod = 1 WHERE id = ?", (int(self.mod["id"]),)
            )
            # both are signed in, so both are inside the two-minute window
            self.backend.conn.execute("UPDATE users SET status = 'online'")

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()
        db.reset_chat_limits()

    def _count(self) -> int:
        row = self.backend.conn.execute(
            "SELECT COUNT(*) FROM chat_messages"
        ).fetchone()
        return int(row[0] if row else 0)

    async def test_send_and_read_one_line(self):
        message = await self.backend.send_chat(
            int(self.member["id"]), "hello   the   room"
        )
        self.assertEqual(message["body"], "hello the room")
        self.assertEqual(message["username"], "hexwitch")
        self.assertEqual(message["role"], "user")
        self.assertEqual(message["is_action"], 0)

        snapshot = await self.backend.chat_snapshot()
        self.assertEqual([entry["id"] for entry in snapshot["messages"]], [message["id"]])
        self.assertEqual(snapshot["last_id"], message["id"])
        # the sender just heartbeat, so they are in the `●` list
        self.assertIn(
            "hexwitch",
            [entry["username"] for entry in snapshot["online"]],
        )

    async def test_me_is_stored_as_an_action(self):
        message = await self.backend.send_chat(
            int(self.member["id"]), "/me waves at the room"
        )
        self.assertEqual(message["body"], "waves at the room")
        self.assertEqual(message["is_action"], 1)

    async def test_bad_lines_are_refused(self):
        user_id = int(self.member["id"])
        with self.assertRaises(EnaidError):
            await self.backend.send_chat(user_id, "   ")
        with self.assertRaises(EnaidError):
            await self.backend.send_chat(user_id, "/me")
        with self.assertRaises(EnaidError):
            await self.backend.send_chat(user_id, "/clear")
        with self.assertRaises(EnaidError):
            await self.backend.send_chat(user_id, "x" * (MAX_CHAT + 1))
        self.assertEqual(self._count(), 0)

    async def test_a_suspended_operator_cannot_talk(self):
        with self.backend.conn:
            self.backend.conn.execute(
                "UPDATE users SET suspended_until = ?, suspend_reason = ? WHERE id = ?",
                (int(time.time()) + 600, "spam", int(self.member["id"])),
            )
        with self.assertRaises(EnaidError):
            await self.backend.send_chat(int(self.member["id"]), "let me in")
        self.assertEqual(self._count(), 0)

    async def test_the_table_never_passes_one_hundred_rows(self):
        now = time.strftime("%Y-%m-%d %H:%M")
        with self.backend.conn:
            for index in range(CHAT_KEEP + 5):
                self.backend.conn.execute(
                    """INSERT INTO chat_messages
                         (user_id, username, role, body, is_action, created_at)
                       VALUES (?, ?, 'user', ?, 0, ?)""",
                    (int(self.member["id"]), "hexwitch", f"line {index}", now),
                )
        self.assertEqual(self._count(), CHAT_KEEP + 5)

        await self.backend.send_chat(int(self.member["id"]), "one more")
        self.assertEqual(self._count(), CHAT_KEEP)

    async def test_since_id_reads_only_what_is_new(self):
        now = time.strftime("%Y-%m-%d %H:%M")
        with self.backend.conn:
            for index in range(6):
                self.backend.conn.execute(
                    """INSERT INTO chat_messages
                         (user_id, username, role, body, is_action, created_at)
                       VALUES (?, ?, 'user', ?, 0, ?)""",
                    (int(self.member["id"]), "hexwitch", f"line {index}", now),
                )
        ids = [
            int(row[0])
            for row in self.backend.conn.execute(
                "SELECT id FROM chat_messages ORDER BY id"
            ).fetchall()
        ]
        snapshot = await self.backend.chat_snapshot(ids[3])
        self.assertEqual(
            [entry["id"] for entry in snapshot["messages"]], ids[4:]
        )
        # a cold read is capped at the newest fifty, not the whole table
        cold = await self.backend.chat_snapshot()
        self.assertLessEqual(len(cold["messages"]), CHAT_DEFAULT)

    async def test_the_word_filter_applies_to_chat(self):
        # the operator's own term list is the local filter's source
        with mock.patch.dict(os.environ, {"ENAID_BLOCKED_TERMS": "meanie"}):
            with self.assertRaises(EnaidError):
                await self.backend.send_chat(
                    int(self.member["id"]), "hey meanie"
                )
        self.assertEqual(self._count(), 0)

    async def test_a_moderator_deletes_and_the_audit_row_stays(self):
        message = await self.backend.send_chat(
            int(self.member["id"]), "spam spam spam"
        )
        await self.backend.delete_chat_message(
            int(self.mod["id"]), message["id"], "spam"
        )
        self.assertEqual(self._count(), 0)
        audit = self.backend.conn.execute(
            "SELECT actor_username, action, target, reason FROM mod_audit"
        ).fetchall()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["actor_username"], "nightmod")
        self.assertEqual(audit[0]["action"], "chat_delete")
        self.assertEqual(audit[0]["target"], f"#{message['id']} @hexwitch")
        self.assertEqual(audit[0]["reason"], "spam")

    async def test_a_member_cannot_delete_a_line(self):
        message = await self.backend.send_chat(int(self.member["id"]), "mine")
        with self.assertRaises(EnaidError):
            await self.backend.delete_chat_message(
                int(self.member["id"]), message["id"]
            )
        self.assertEqual(self._count(), 1)

    async def test_deleting_a_missing_line_is_refused(self):
        with self.assertRaises(EnaidError):
            await self.backend.delete_chat_message(int(self.mod["id"]), 999)
        row = self.backend.conn.execute("SELECT COUNT(*) FROM mod_audit").fetchone()
        self.assertEqual(int(row[0]), 0)


class ChatLimitTests(unittest.IsolatedAsyncioTestCase):
    """The client's own speed bump matches the relay's numbers."""

    def setUp(self):
        db.reset_chat_limits()

    def tearDown(self):
        db.reset_chat_limits()


    def test_one_line_every_second_and_a_half(self):
        self.assertEqual(db.chat_rate_wait(7, now=100.0), 0.0)
        db.note_chat_send(7, now=100.0)
        self.assertGreater(db.chat_rate_wait(7, now=100.5), 0.0)
        self.assertEqual(db.chat_rate_wait(7, now=102.0), 0.0)

    def test_twenty_lines_a_minute(self):
        for index in range(db.CHAT_RATE_MAX):
            db.note_chat_send(8, now=200.0 + index * 2)
        self.assertGreater(db.chat_rate_wait(8, now=240.0), 0.0)
        self.assertEqual(db.chat_rate_wait(8, now=261.0), 0.0)

    async def test_a_fast_second_line_is_refused(self):
        backend = SQLiteBackend(Path(tempfile.mkdtemp()) / "enaid.db")
        await backend.initialize()
        try:
            with backend.conn:
                backend.conn.execute("DELETE FROM chat_messages")
            user = await backend.create_user(
                "quickfingers",
                bio="",
                ascii_avatar="",
                accent_color="#ff5f5f",
                passcode="secret1",
            )
            await backend.send_chat(int(user["id"]), "first")
            with self.assertRaises(EnaidError):
                await backend.send_chat(int(user["id"]), "second")
        finally:
            await backend.close()


class ChatRenderTests(unittest.TestCase):
    """The log reads like an IRC client, whatever the theme."""

    def test_a_plain_line_reads_like_irc(self):
        line = chat_line_text(
            {
                "created_at": "2026-12-14 21:07",
                "username": "orparton",
                "role": "owner",
                "body": "evening",
                "is_action": 0,
            }
        )
        self.assertEqual(line.plain, "[21:07] [owner] @orparton: evening")

    def test_an_emote_is_an_asterisk_line(self):
        line = chat_line_text(
            {
                "created_at": "2026-12-14 21:07",
                "username": "orparton",
                "role": "owner",
                "body": "waves",
                "is_action": 1,
            }
        )
        self.assertEqual(line.plain, "[21:07] [owner] * @orparton waves")

    def test_a_stamp_survives_a_short_or_missing_value(self):
        self.assertEqual(chat_stamp("2026-12-14 21:07"), "21:07")
        self.assertEqual(chat_stamp("21:07"), "21:07")
        self.assertEqual(chat_stamp(None), "--:--")

    def test_a_system_notice_is_labelled(self):
        self.assertTrue(chat_notice_text("chat cleared").plain.startswith("[SYSTEM] "))


class ChatPollingTests(unittest.TestCase):
    """Polling is 2.5s while the room is open, and nothing when it is not."""

    def test_the_room_polls_every_two_and_a_half_seconds(self):
        self.assertEqual(CHAT_POLL_SECONDS, 2.5)
        self.assertEqual(chat_poll_delay(0), 2.5)

    def test_an_idle_room_slows_down(self):
        self.assertEqual(
            chat_poll_delay(CHAT_IDLE_SECONDS), CHAT_POLL_SECONDS * 4
        )

    def test_no_poll_when_closed_or_already_in_flight(self):
        self.assertTrue(chat_should_poll(True, False))
        self.assertFalse(chat_should_poll(False, False))
        self.assertFalse(chat_should_poll(True, True))


if __name__ == "__main__":
    unittest.main()
