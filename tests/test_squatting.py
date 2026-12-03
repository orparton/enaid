"""Anti-squatting guardrails: reserved handles, per-IP cap and [early] proof.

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
from db import (  # noqa: E402
    REGISTRATION_LIMIT_ERROR,
    REGISTRATION_WINDOW_SECONDS,
    REGISTRATIONS_PER_IP,
    RESERVED_HANDLES,
    RESERVED_USERNAME_ERROR,
    SQLiteBackend,
    compute_badges,
    early_member_ids,
)

IP = "203.0.113.42"


def account(**fields):
    """A user row shaped the way the backends hand one to compute_badges."""
    row = {"id": 1, "is_owner": 0, "github_id": None, "extra_badges": ""}
    row.update(fields)
    return row


class ReservedHandleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db.reset_registration_limits()
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()
        db.reset_registration_limits()

    def test_every_impersonation_handle_is_reserved(self):
        self.assertEqual(
            set(RESERVED_HANDLES),
            {
                "admin",
                "administrator",
                "mod",
                "moderator",
                "owner",
                "staff",
                "system",
                "root",
                "support",
                "enaid",
                "official",
                "bot",
                "null",
                "undefined",
            },
        )
        # the guard strips the sign-in prefix and ignores casing
        self.assertTrue(db.is_reserved_handle("@Admin"))
        self.assertFalse(db.is_reserved_handle("alice"))

    async def test_passcode_registration_refuses_every_reserved_handle(self):
        for handle in sorted(RESERVED_HANDLES):
            with self.assertRaises(db.EnaidError) as caught:
                await self.backend.login_or_register(handle, "secret1")
            self.assertEqual(str(caught.exception), RESERVED_USERNAME_ERROR)
            self.assertIsNone(await self.backend.get_user(handle))

    async def test_an_existing_reserved_row_can_still_sign_in(self):
        # only registration is refused: a row that already exists keeps working
        await self.backend.create_user(
            "admin",
            bio="",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret1",
        )
        user = await self.backend.login_or_register("admin", "secret1")
        self.assertEqual(user["username"], "admin")

    async def test_github_registration_refuses_a_reserved_handle(self):
        with patch(
            "db.github_profile", new=AsyncMock(return_value=(555, "support"))
        ):
            with self.assertRaises(db.EnaidError) as caught:
                await self.backend.github_login("gho_test_token")
        self.assertEqual(str(caught.exception), RESERVED_USERNAME_ERROR)
        self.assertIsNone(await self.backend.get_user("support"))

    async def test_the_owner_github_account_may_hold_a_reserved_handle(self):
        with patch(
            "db.github_profile", new=AsyncMock(return_value=(999, "admin"))
        ), patch("db.owner_github_id", return_value=999):
            user = await self.backend.github_login("gho_test_token")
        self.assertEqual(user["username"], "admin")
        self.assertEqual(int(user["is_owner"]), 1)


class RegistrationCapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db.reset_registration_limits()
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()
        db.reset_registration_limits()

    async def test_three_accounts_per_ip_and_the_fourth_is_refused(self):
        for index in range(REGISTRATIONS_PER_IP):
            await self.backend.login_or_register(
                f"user{index}", "secret1", client_ip=IP
            )

        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.login_or_register("user3", "secret1", client_ip=IP)
        self.assertEqual(str(caught.exception), REGISTRATION_LIMIT_ERROR)
        self.assertIsNone(await self.backend.get_user("user3"))

    async def test_existing_accounts_and_other_networks_are_not_capped(self):
        for index in range(REGISTRATIONS_PER_IP):
            await self.backend.login_or_register(
                f"user{index}", "secret1", client_ip=IP
            )

        # signing back in is not creating an account, even at the cap
        again = await self.backend.login_or_register(
            "user0", "secret1", client_ip=IP
        )
        self.assertEqual(again["username"], "user0")

        await self.backend.login_or_register(
            "other", "secret1", client_ip="198.51.100.7"
        )
        self.assertIsNotNone(await self.backend.get_user("other"))

    async def test_local_calls_without_an_address_are_never_capped(self):
        # the offline client has no peer address; the relay is the enforcer
        for index in range(REGISTRATIONS_PER_IP + 2):
            await self.backend.login_or_register(f"local{index}", "secret1")


class RegistrationWindowTests(unittest.TestCase):
    def setUp(self):
        db.reset_registration_limits()

    def tearDown(self):
        db.reset_registration_limits()

    def test_the_window_rolls_after_twenty_four_hours(self):
        start = 1_700_000_000.0
        for _ in range(REGISTRATIONS_PER_IP):
            db.record_registration(IP, now=start)

        self.assertIsNotNone(db.registration_wait(IP, now=start + 60))
        self.assertIsNone(
            db.registration_wait(
                IP, now=start + REGISTRATION_WINDOW_SECONDS + 1
            )
        )

    def test_an_unattributable_call_is_never_capped(self):
        for _ in range(REGISTRATIONS_PER_IP * 4):
            db.record_registration("", now=1)
        self.assertIsNone(db.registration_wait(""))


class EarlyBadgeProofTests(unittest.TestCase):
    def test_early_needs_a_linked_github_account(self):
        self.assertNotIn("early", compute_badges(account(id=2)))
        self.assertIn("early", compute_badges(account(id=2, github_id=7)))

    def test_slots_belong_to_the_first_github_links_only(self):
        rows = [account(id=index) for index in range(1, 6)]
        rows.append(account(id=6, github_id=66))
        early = early_member_ids(rows)

        self.assertEqual(early, {6})
        self.assertNotIn("early", compute_badges(account(id=2), early_ids=early))
        self.assertIn(
            "early",
            compute_badges(account(id=6, github_id=66), early_ids=early),
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
