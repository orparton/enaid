"""Relay mode's incremental sync: version stamps and unchanged replies."""

import unittest

import db

USER = {
    "id": 1,
    "username": "ada",
    "badge_stats": {},
    "badges": [],
}


class RelayRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if db.httpx is None:  # pragma: no cover - httpx is a hard dependency
            self.skipTest("httpx is not installed")
        self.backend = db.RelayBackend("https://relay.test/api")
        self.addAsyncCleanup(self.backend.close)
        self.calls: list[tuple[str, dict]] = []

    async def test_unchanged_reply_keeps_the_snapshot_and_reads_only_unread(self):
        replies = [
            {
                "ok": True,
                "version": 7,
                "users": [USER],
                "posts": [],
                "friendships": [],
                "unread_dm_count": 2,
            },
            {"ok": True, "unchanged": True, "version": 7, "unread_dm_count": 5},
        ]

        async def fake_call(action, **payload):
            self.calls.append((action, payload))
            return replies.pop(0)

        self.backend._call = fake_call

        await self.backend.refresh()
        self.assertEqual(self.calls, [("get_state", {})])
        self.assertEqual(self.backend._unread, 2)
        self.assertEqual(set(self.backend._users), {1})

        await self.backend.refresh()
        self.assertEqual(self.calls[1], ("get_state", {"since_version": 7}))
        # the minimal reply still moves the footer badge, and the feed it
        # already had is left untouched
        self.assertEqual(self.backend._unread, 5)
        self.assertEqual(set(self.backend._users), {1})
        self.assertEqual(self.backend._state_version, 7)

    async def test_a_new_session_never_inherits_the_old_stamp(self):
        self.backend._state_version = 41

        async def fake_call(action, **payload):
            if action == "login_or_register":
                return {"ok": True, "token": "tok", "user": dict(USER)}
            self.calls.append((action, payload))
            return {
                "ok": True,
                "version": 9,
                "users": [USER],
                "posts": [],
                "friendships": [],
                "unread_dm_count": 0,
            }

        self.backend._call = fake_call
        await self.backend._adopt_session({"token": "tok", "user": dict(USER)})

        self.assertEqual(self.calls[0], ("get_state", {}))
        self.assertEqual(self.backend._state_version, 9)


if __name__ == "__main__":
    unittest.main()
