"""Optional TOTP two-factor: RFC 6238 vectors, replay, backups and gating.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import SQLiteBackend  # noqa: E402

# The Appendix B seed from RFC 6238, base32 without padding.
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
# A fixed wall clock keeps every code in a test inside one 30-second step.
FIXED_NOW = 1_700_000_000
FIXED_STEP = FIXED_NOW // db.TOTP_STEP_SECONDS


def code_at(secret: str, offset: int = 0) -> str:
    return db.totp_code_at(secret, FIXED_STEP + offset)


class TotpVectorTests(unittest.TestCase):
    """RFC 6238 section 4.2, truncated to the six digits enaid issues."""

    def test_rfc6238_test_vectors(self):
        vectors = {
            59: "287082",
            1111111109: "081804",
            1111111111: "050471",
            1234567890: "005924",
            2000000000: "279037",
            20000000000: "353130",
        }
        for moment, expected in vectors.items():
            step = moment // db.TOTP_STEP_SECONDS
            self.assertEqual(db.totp_code_at(RFC_SECRET, step), expected, moment)

    def test_one_step_of_drift_each_way_and_no_more(self):
        for offset in (-1, 0, 1):
            self.assertEqual(
                db.verify_totp(RFC_SECRET, code_at(RFC_SECRET, offset), step=FIXED_STEP),
                FIXED_STEP + offset,
            )
        for offset in (-2, 2):
            self.assertIsNone(
                db.verify_totp(RFC_SECRET, code_at(RFC_SECRET, offset), step=FIXED_STEP)
            )

    def test_used_step_can_never_be_replayed(self):
        current = code_at(RFC_SECRET)
        self.assertEqual(
            db.verify_totp(RFC_SECRET, current, step=FIXED_STEP), FIXED_STEP
        )
        self.assertIsNone(
            db.verify_totp(
                RFC_SECRET, current, last_step=FIXED_STEP, step=FIXED_STEP
            )
        )

    def test_malformed_codes_and_secrets_are_refused(self):
        for bad in ("", "12345", "1234567", "abcdef", "  "):
            self.assertIsNone(db.verify_totp(RFC_SECRET, bad, step=FIXED_STEP))
        self.assertIsNone(db.verify_totp("", code_at(RFC_SECRET), step=FIXED_STEP))

    def test_codes_may_carry_the_spaces_an_app_prints(self):
        current = code_at(RFC_SECRET)
        spaced = f"{current[:3]} {current[3:]}"
        self.assertEqual(
            db.verify_totp(RFC_SECRET, spaced, step=FIXED_STEP), FIXED_STEP
        )

    def test_generated_secret_and_uri_shape(self):
        secret = db.generate_totp_secret()
        self.assertEqual(len(secret), 32)
        self.assertTrue(secret.isalnum() and secret.isupper())
        self.assertEqual(len(db._totp_key(secret)), db.TOTP_SECRET_BYTES)
        uri = db.totp_otpauth_uri("hexwitch", secret)
        self.assertTrue(uri.startswith("otpauth://totp/enaid:@hexwitch?secret="))
        self.assertIn("issuer=enaid", uri)

    def test_backup_codes_are_unique_and_hash_without_the_plaintext(self):
        codes = db.generate_backup_codes()
        self.assertEqual(len(codes), db.TOTP_BACKUP_CODES)
        self.assertEqual(len(set(codes)), db.TOTP_BACKUP_CODES)
        for item in codes:
            self.assertEqual(len(item), db.TOTP_BACKUP_CODE_LENGTH)
            self.assertTrue(set(item) <= set(db.TOTP_BACKUP_ALPHABET))
            hashed = db.hash_backup_code(item)
            self.assertEqual(len(hashed), 64)
            self.assertNotIn(item, hashed)

    def test_backup_code_is_consumed_exactly_once(self):
        codes = db.generate_backup_codes(2)
        stored = ",".join(db.hash_backup_code(item) for item in codes)
        left = db.consume_backup_code(stored, codes[0])
        self.assertEqual(left, db.hash_backup_code(codes[1]))
        self.assertIsNone(db.consume_backup_code(left, codes[0]))
        self.assertEqual(db.consume_backup_code(left, codes[1].upper()), "")


class TotpAccountTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        db._two_factor_attempts.clear()
        # a fresh database seeds demo operators; this row must be the only one
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM post_yanks")
            self.backend.conn.execute("DELETE FROM posts")
            self.backend.conn.execute("DELETE FROM users")
        self.user = await self.backend.create_user(
            "hexwitch",
            bio="art",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret1",
        )
        self.user_id = int(self.user["id"])

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()
        db._two_factor_attempts.clear()

    def _row(self) -> dict:
        row = self.backend.conn.execute(
            """SELECT totp_secret, totp_enabled, totp_backup_hashes,
                      totp_last_step
               FROM users WHERE id = ?""",
            (self.user_id,),
        ).fetchone()
        return dict(row)

    async def _enable(self) -> list[str]:
        """Run the setup the way the [ SETUP 2FA ] card does."""
        setup = await self.backend.begin_totp_setup(self.user_id)
        with patch("db.time.time", return_value=FIXED_NOW):
            enabled = await self.backend.confirm_totp_setup(
                self.user_id, code_at(setup["secret"])
            )
        return enabled["backup_codes"]

    async def test_setup_returns_a_secret_and_its_uri_while_staying_off(self):
        setup = await self.backend.begin_totp_setup(self.user_id)
        self.assertEqual(len(setup["secret"]), 32)
        self.assertIn(f"secret={setup['secret']}", setup["otpauth_uri"])
        row = self._row()
        self.assertEqual(row["totp_enabled"], 0)
        self.assertEqual(row["totp_secret"], setup["secret"])
        self.assertEqual(row["totp_backup_hashes"], "")

    async def test_confirm_activates_and_stores_only_hashes(self):
        secret = (await self.backend.begin_totp_setup(self.user_id))["secret"]
        with patch("db.time.time", return_value=FIXED_NOW):
            result = await self.backend.confirm_totp_setup(
                self.user_id, code_at(secret)
            )
        codes = result["backup_codes"]
        self.assertEqual(len(codes), 5)
        row = self._row()
        self.assertEqual(row["totp_enabled"], 1)
        # the confirming code is not burned: it may sign in inside the window
        self.assertEqual(row["totp_last_step"], 0)
        stored = row["totp_backup_hashes"]
        for item in codes:
            self.assertNotIn(item, stored)
        self.assertEqual(len(db.parse_backup_hashes(stored)), 5)

    def _version(self) -> int:
        """The session generation the row is on; older tokens stop matching."""
        return int(
            self.backend.conn.execute(
                "SELECT token_version FROM users WHERE id = ?", (self.user_id,)
            ).fetchone()[0]
        )

    async def test_enabling_2fa_revokes_the_sessions_that_came_before(self):
        before = self._version()
        await self._enable()
        self.assertEqual(self._version(), before + 1)

    async def test_a_wrong_code_does_not_activate(self):
        await self.backend.begin_totp_setup(self.user_id)
        with patch("db.time.time", return_value=FIXED_NOW):
            with self.assertRaises(db.AuthError):
                await self.backend.confirm_totp_setup(self.user_id, "000000")
        self.assertEqual(self._row()["totp_enabled"], 0)

    async def test_login_asks_for_the_second_factor_before_a_session(self):
        await self._enable()
        with patch("db.time.time", return_value=FIXED_NOW):
            gate = await self.backend.login_or_register("hexwitch", "secret1")
        self.assertEqual(gate, {"requires_2fa": True})

    async def test_login_with_a_current_code_succeeds_and_burns_its_step(self):
        secret = (await self.backend.begin_totp_setup(self.user_id))["secret"]
        with patch("db.time.time", return_value=FIXED_NOW):
            await self.backend.confirm_totp_setup(self.user_id, code_at(secret))
            current = code_at(secret)
            signed = await self.backend.login_or_register(
                "hexwitch", "secret1", totp_code=current
            )
            self.assertEqual(int(signed["id"]), self.user_id)
            self.assertNotIn("totp_secret", signed)
            self.assertEqual(int(signed["totp_enabled"]), 1)
            self.assertEqual(self._row()["totp_last_step"], FIXED_STEP)

            # the very same code can never sign in a second time
            with self.assertRaises(db.AuthError):
                await self.backend.login_or_register(
                    "hexwitch", "secret1", totp_code=current
                )

    async def test_a_wrong_code_is_refused_without_touching_the_rows(self):
        await self._enable()
        before = self._row()
        with patch("db.time.time", return_value=FIXED_NOW):
            with self.assertRaises(db.AuthError) as caught:
                await self.backend.login_or_register(
                    "hexwitch", "secret1", totp_code="000000"
                )
        self.assertEqual(str(caught.exception), db.TOTP_INVALID_ERROR)
        self.assertEqual(self._row(), before)

    async def test_a_previous_step_still_signs_in_once(self):
        secret = (await self.backend.begin_totp_setup(self.user_id))["secret"]
        with patch("db.time.time", return_value=FIXED_NOW):
            await self.backend.confirm_totp_setup(self.user_id, code_at(secret))
            # an app whose clock is one step behind still gets in, once
            signed = await self.backend.login_or_register(
                "hexwitch", "secret1", totp_code=code_at(secret, -1)
            )
            self.assertEqual(int(signed["id"]), self.user_id)
            self.assertEqual(self._row()["totp_last_step"], FIXED_STEP - 1)

            with self.assertRaises(db.AuthError):
                await self.backend.login_or_register(
                    "hexwitch", "secret1", totp_code=code_at(secret, -1)
                )

    async def test_backup_codes_sign_in_once_each(self):
        codes = await self._enable()
        with patch("db.time.time", return_value=FIXED_NOW):
            first = await self.backend.login_or_register(
                "hexwitch", "secret1", totp_code=codes[0]
            )
        self.assertEqual(int(first["id"]), self.user_id)
        self.assertEqual(len(db.parse_backup_hashes(self._row()["totp_backup_hashes"])), 4)

        with patch("db.time.time", return_value=FIXED_NOW), self.assertRaises(db.AuthError):
            await self.backend.login_or_register(
                "hexwitch", "secret1", totp_code=codes[0]
            )

        with patch("db.time.time", return_value=FIXED_NOW):
            second = await self.backend.login_or_register(
                "hexwitch", "secret1", totp_code=codes[1]
            )
        self.assertEqual(int(second["id"]), self.user_id)
        self.assertEqual(len(db.parse_backup_hashes(self._row()["totp_backup_hashes"])), 3)

    async def test_backup_codes_are_typed_without_case_or_dashes(self):
        codes = await self._enable()
        typed = codes[2].upper()
        typed = f"{typed[:4]}-{typed[4:]}"
        with patch("db.time.time", return_value=FIXED_NOW):
            signed = await self.backend.login_or_register(
                "hexwitch", "secret1", totp_code=typed
            )
        self.assertEqual(int(signed["id"]), self.user_id)

    async def test_disabling_needs_a_current_code(self):
        await self._enable()
        with patch("db.time.time", return_value=FIXED_NOW):
            with self.assertRaises(db.AuthError):
                await self.backend.disable_totp(self.user_id, "000000")
        self.assertEqual(self._row()["totp_enabled"], 1)

    async def test_disabling_clears_the_secret_and_the_backups(self):
        secret = (await self.backend.begin_totp_setup(self.user_id))["secret"]
        with patch("db.time.time", return_value=FIXED_NOW):
            await self.backend.confirm_totp_setup(self.user_id, code_at(secret))
            await self.backend.disable_totp(self.user_id, code_at(secret))

        row = self._row()
        self.assertEqual(row["totp_enabled"], 0)
        self.assertEqual(row["totp_secret"], "")
        self.assertEqual(row["totp_backup_hashes"], "")
        self.assertEqual(row["totp_last_step"], 0)

        with patch("db.time.time", return_value=FIXED_NOW):
            signed = await self.backend.login_or_register("hexwitch", "secret1")
        self.assertEqual(int(signed["id"]), self.user_id)

    async def test_a_backup_code_can_disable_it_too(self):
        codes = await self._enable()
        with patch("db.time.time", return_value=FIXED_NOW):
            await self.backend.disable_totp(self.user_id, codes[4])
        self.assertEqual(self._row()["totp_enabled"], 0)

    async def test_setup_cannot_rotate_a_live_second_factor(self):
        await self._enable()
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.begin_totp_setup(self.user_id)
        self.assertEqual(str(caught.exception), db.TOTP_ALREADY_ON_ERROR)

    async def test_confirm_without_a_secret_is_refused(self):
        with self.assertRaises(db.EnaidError):
            await self.backend.confirm_totp_setup(self.user_id, "123456")


if __name__ == "__main__":
    unittest.main()


class TwoFactorUiTests(unittest.IsolatedAsyncioTestCase):
    """The two surfaces 2fa touches: the login card and [ EDIT PROFILE ]."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        db._two_factor_attempts.clear()
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM post_yanks")
            self.backend.conn.execute("DELETE FROM posts")
            self.backend.conn.execute("DELETE FROM users")
        self.user = await self.backend.create_user(
            "hexwitch",
            bio="art",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret1",
        )
        self.secret = (await self.backend.begin_totp_setup(int(self.user["id"])))[
            "secret"
        ]
        with patch("db.time.time", return_value=FIXED_NOW):
            await self.backend.confirm_totp_setup(
                int(self.user["id"]), code_at(self.secret)
            )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()
        db._two_factor_attempts.clear()

    def test_the_card_offers_the_right_button_for_the_state(self):
        from widgets import two_factor_button_label

        self.assertEqual(two_factor_button_label(False), "[ enable 2fa ]")
        self.assertEqual(two_factor_button_label(True), "[ disable 2fa ]")

    async def test_login_reveals_the_2fa_field_before_any_session(self):
        from textual.app import App
        from textual.widgets import Input

        import main

        backend = self.backend

        class FakeDb:
            async def all_users(self):
                return []

            async def login_or_register(self, username, passcode, *, totp_code=None):
                return await backend.login_or_register(
                    username, passcode, totp_code=totp_code
                )

        class LoginApp(App):
            CSS_PATH = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

            def __init__(self):
                super().__init__()
                self.db = FakeDb()
                self.startup_error = None
                self.signed_in = None
                self.switched = None

            def set_operator(self, user):
                self.signed_in = user

            def switch_screen(self, screen):
                self.switched = screen

            def on_mount(self):
                self.push_screen(main.LoginScreen())

        app = LoginApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(app.screen.query_one("#login-2fa").styles.display, "none")

            app.screen.query_one("#login-handle", Input).value = "hexwitch"
            app.screen.query_one("#login-passcode", Input).value = "secret1"
            await app.screen._submit()
            await pilot.pause()

            self.assertEqual(app.screen.query_one("#login-2fa").styles.display, "block")
            self.assertIsNone(app.signed_in)
            self.assertIn(
                "2fa is on", app.screen.query_one("#login-error").content.plain
            )

    async def test_the_profile_card_opens_the_setup_with_its_key(self):
        from textual.app import App
        from textual.widgets import Input

        import main

        backend = self.backend

        class FakeDb:
            async def begin_totp_setup(
                self, user_id, *, passcode=None, totp_code=None
            ):
                return await backend.begin_totp_setup(
                    user_id, passcode=passcode, totp_code=totp_code
                )

        class ProfileApp(App):
            CSS_PATH = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

            def __init__(self, user):
                super().__init__()
                self.db = FakeDb()
                self.user = user

            def on_mount(self):
                self.push_screen(main.EditProfileModal(self.user))

        fresh = await self.backend.create_user(
            "newcomer",
            bio="",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret2",
        )
        app = ProfileApp(fresh)
        async with app.run_test() as pilot:
            await pilot.pause()
            modal = app.screen
            button = modal.query_one("#edit-totp")
            self.assertEqual(str(button.label), "[ enable 2fa ]")

            from modals import SetupTotpModal

            # starting 2fa is a step-up change: the card asks for the passcode
            await modal._begin_totp(SetupTotpModal)
            await pilot.pause()
            self.assertNotIsInstance(app.screen, SetupTotpModal)

            modal.query_one("#edit-link-passcode", Input).value = "secret2"
            await modal._begin_totp(SetupTotpModal)
            await pilot.pause()

            self.assertIsInstance(app.screen, SetupTotpModal)
            key = app.screen.query_one("#totp-key").content.plain
            self.assertEqual(key.replace(" ", "").replace("\n", ""), str(app.screen.secret))


if __name__ == "__main__":
    unittest.main()
