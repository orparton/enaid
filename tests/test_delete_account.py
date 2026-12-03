"""Self-serve account deletion: owns rows, owner guard, and no ban.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import OWNER_DELETE_ERROR, SQLiteBackend  # noqa: E402


class DeleteAccountBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM direct_messages")
            self.backend.conn.execute("DELETE FROM post_replies")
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
        self.other = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret3",
        )

        self.member_post = await self.backend.add_post(
            self.member["id"], "from hexwitch", "print(1)", "python"
        )
        self.other_post = await self.backend.add_post(
            self.other["id"], "from crt_kid", "print(2)", "python"
        )
        await self.backend.create_reply(
            self.member["id"], self.other_post, "member reply"
        )
        await self.backend.create_reply(
            self.other["id"], self.member_post, "other reply"
        )
        await self.backend.yank_post(self.member["id"], self.other_post)
        await self.backend.yank_post(self.other["id"], self.member_post)
        await self.backend.send_dm(self.member["id"], self.other["id"], "hi there")
        await self.backend.send_dm(self.other["id"], self.member["id"], "hey")
        await self.backend.friend_action(self.member["id"], self.other["id"])

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    def _count(self, table: str) -> int:
        return int(
            self.backend.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        )

    async def _banned_handles(self):
        return [
            str(row["username"])
            for row in self.backend.conn.execute(
                "SELECT username FROM banned_usernames ORDER BY username"
            )
        ]


class DeleteAccountTests(DeleteAccountBase):
    async def test_deletes_the_user_and_every_record_they_own(self):
        await self.backend.delete_account(self.member["id"])

        self.assertIsNone(await self.backend.get_user_by_id(self.member["id"]))
        self.assertIsNone(await self.backend.get_user("hexwitch"))

        posts = await self.backend.list_posts()
        self.assertEqual([post["id"] for post in posts], [self.other_post])

        # the member's reply, and the reply left on the member's deleted post
        self.assertEqual(self._count("post_replies"), 0)
        self.assertEqual(self._count("post_yanks"), 0)
        self.assertEqual(self._count("direct_messages"), 0)
        self.assertEqual(self._count("friendships"), 0)

    async def test_other_operators_keep_their_posts_and_account(self):
        await self.backend.delete_account(self.member["id"])

        survived = await self.backend.get_user_by_id(self.other["id"])
        self.assertIsNotNone(survived)
        self.assertEqual(survived["username"], "crt_kid")
        posts = await self.backend.list_posts()
        self.assertEqual([post["id"] for post in posts], [self.other_post])

    async def test_the_handle_is_not_banned_and_may_register_again(self):
        with self.backend.conn:
            self.backend.conn.execute(
                "INSERT INTO banned_usernames (username) VALUES ('ghost')"
            )

        await self.backend.delete_account(self.member["id"])

        self.assertEqual(await self._banned_handles(), ["ghost"])
        signed_in = await self.backend.login_or_register("hexwitch", "brandnew1")
        self.assertEqual(signed_in["username"], "hexwitch")
        self.assertNotEqual(int(signed_in["id"]), int(self.member["id"]))

    async def test_the_owner_account_cannot_delete_itself(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.delete_account(self.owner["id"])
        self.assertEqual(str(caught.exception), OWNER_DELETE_ERROR)

        self.assertIsNotNone(await self.backend.get_user_by_id(self.owner["id"]))
        self.assertEqual(self._count("users"), 3)

    async def test_deleting_an_unknown_id_reports_it(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.delete_account(999_999)
        self.assertEqual(str(caught.exception), "no such user")


if __name__ == "__main__":
    unittest.main()
