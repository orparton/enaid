"""Badge engine tests: thresholds, lowercase output, colors, grants and UI.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import (  # noqa: E402
    BADGE_ORDER,
    BADGE_PRIORITY,
    GITHUB_BADGE,
    OWNER_BADGE,
    SQLiteBackend,
    badge_progress,
    compute_badges,
    early_member_ids,
)


def operator(**fields):
    """A user row shaped the way the backends hand one to compute_badges."""
    row = {"id": 1, "is_owner": 0, "github_id": None, "extra_badges": ""}
    row.update(fields)
    return row


def stats(**fields):
    """Live counters, defaulting every one to zero."""
    row = {
        "program": 0,
        "ascii": 0,
        "animated": 0,
        "random": 0,
        "yanks_given": 0,
        "friends": 0,
        "yanks_received": 0,
    }
    row.update(fields)
    return row


class ThresholdTests(unittest.TestCase):
    def test_identity_and_early_badges(self):
        self.assertEqual(
            compute_badges(operator(id=1, is_owner=1, github_id=123)),
            ["owner", "gh"],
        )
        self.assertNotIn("early", compute_badges(operator(id=26, github_id=5)))
        self.assertIn("early", compute_badges(operator(id=25, github_id=5)))
        # a passcode-only row holds no slot however early it registered
        self.assertNotIn("early", compute_badges(operator(id=25)))

    def test_early_is_the_first_25_github_linked_accounts(self):
        accounts = [operator(id=1, is_owner=1, github_id=9)]
        accounts += [
            operator(id=user_id, github_id=100 + user_id)
            for user_id in range(2, 31)
        ]
        early_ids = early_member_ids(accounts)
        self.assertEqual(early_ids, set(range(2, 27)))
        self.assertNotIn(
            "early", compute_badges(operator(id=1, is_owner=1), early_ids=early_ids)
        )
        self.assertIn(
            "early",
            compute_badges(operator(id=26, github_id=126), early_ids=early_ids),
        )
        self.assertNotIn(
            "early",
            compute_badges(operator(id=27, github_id=127), early_ids=early_ids),
        )
        # an [owner] holding any id never collects the community badge
        self.assertNotIn(
            "early",
            compute_badges(
                operator(id=3, is_owner=1, github_id=103), early_ids=early_ids
            ),
        )
        # a passcode-only row takes no slot, so real operators still get one
        self.assertEqual(
            early_member_ids([operator(id=2), operator(id=3, github_id=33)]),
            {3},
        )

    def test_starter_badges_need_their_exact_threshold(self):
        self.assertNotIn("coder", compute_badges(operator(), stats(program=2)))
        self.assertIn("coder", compute_badges(operator(), stats(program=3)))
        self.assertNotIn("artist", compute_badges(operator(), stats(ascii=1)))
        self.assertIn("artist", compute_badges(operator(), stats(ascii=2)))
        self.assertNotIn("yanker", compute_badges(operator(), stats(yanks_given=9)))
        self.assertIn("yanker", compute_badges(operator(), stats(yanks_given=10)))
        self.assertNotIn("social", compute_badges(operator(), stats(friends=2)))
        self.assertIn("social", compute_badges(operator(), stats(friends=3)))
        self.assertNotIn("yanked", compute_badges(operator(), stats(yanks_received=4)))
        self.assertIn("yanked", compute_badges(operator(), stats(yanks_received=5)))

    def test_polymath_needs_all_three_post_types(self):
        self.assertNotIn(
            "polymath", compute_badges(operator(), stats(program=1, ascii=1))
        )
        self.assertIn(
            "polymath",
            compute_badges(operator(), stats(program=1, ascii=1, random=1)),
        )

    def test_hard_tiers_need_their_exact_threshold(self):
        self.assertNotIn("architect", compute_badges(operator(), stats(program=14)))
        self.assertIn("architect", compute_badges(operator(), stats(program=15)))
        self.assertNotIn("animator", compute_badges(operator(), stats(animated=4)))
        self.assertIn("animator", compute_badges(operator(), stats(animated=5)))
        self.assertNotIn("curator", compute_badges(operator(), stats(yanks_given=29)))
        self.assertIn("curator", compute_badges(operator(), stats(yanks_given=30)))

    def test_legend_at_one_thousand_yanks(self):
        self.assertNotIn("legend", compute_badges(operator(), stats(yanks_received=999)))
        earned = compute_badges(operator(), stats(yanks_received=1000))
        self.assertIn("legend", earned)
        self.assertIn("yanked", earned)

    def test_badges_come_back_in_canonical_lowercase_order(self):
        earned = compute_badges(
            operator(id=2, github_id=5, extra_badges="vip,bug-hunter"),
            stats(program=15, ascii=2, random=1, animated=5, yanks_given=30,
                  yanks_received=1000, friends=3),
            early_ids={2},
        )
        # appointment is not activity: only the [owner]/[mod] flags award those
        expected = [name for name in BADGE_ORDER if name not in ("owner", "mod")]
        self.assertEqual(earned, expected + ["vip", "bug-hunter"])
        self.assertTrue(all(name == name.lower() for name in earned))

    def test_extras_are_lowercased_validated_and_reserved_names_ignored(self):
        earned = compute_badges(
            operator(id=100, extra_badges="VIP, Bug-Hunter, legend, bad badge, ok_2")
        )
        self.assertEqual(earned, ["vip", "bug-hunter", "ok_2"])

    def test_priority_covers_every_builtin_and_starts_with_owner_mod(self):
        self.assertEqual(set(BADGE_PRIORITY), set(BADGE_ORDER))
        self.assertEqual(BADGE_PRIORITY[:2], ("owner", "mod"))

    def test_progress_counts_match_the_thresholds(self):
        progress = badge_progress(
            operator(id=7, github_id=5), stats(yanks_received=12)
        )
        self.assertEqual(progress["yanker"], (0, 10, "yanks given"))
        self.assertEqual(progress["legend"], (12, 1000, "yanks received"))
        self.assertEqual(
            progress["early"],
            (1, 1, "first 25 github-linked users (excludes owner)"),
        )
        self.assertEqual(badge_progress(operator(id=7))["early"][0], 0)
        owner_progress = badge_progress(operator(id=1, is_owner=1))
        self.assertEqual(owner_progress["early"][0], 0)


class LowercaseFormattingTests(unittest.TestCase):
    def test_badge_constants_are_lowercase(self):
        self.assertEqual(OWNER_BADGE, "[owner]")
        self.assertEqual(GITHUB_BADGE, "[gh]")
        for name in BADGE_ORDER:
            self.assertEqual(name, name.lower())

    def test_backend_error_text_uses_lowercase_badges(self):
        self.assertNotIn("[OWNER]", db.OWNER_BADGE)
        self.assertNotIn("[GH]", db.GITHUB_BADGE)


class ColorRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from widgets import (
            BADGE_COLORS,
            CUSTOM_BADGE_COLOR,
            badge_text,
            badges_body,
            badges_text,
        )

        cls.colors = BADGE_COLORS
        cls.custom_color = CUSTOM_BADGE_COLOR
        cls.badge_text = staticmethod(badge_text)
        cls.badges_text = staticmethod(badges_text)
        cls.badges_body = staticmethod(badges_body)

    def test_every_badge_has_its_own_documented_color(self):
        expected = {
            "owner": "#ffb000",
            "mod": "#10b981",
            "gh": "#c9d1d9",
            "early": "#ff8c69",
            "coder": "#38bdf8",
            "architect": "#00e5ff",
            "artist": "#e879f9",
            "animator": "#c084fc",
            "yanker": "#4ade80",
            "curator": "#22c55e",
            "social": "#2dd4bf",
            "yanked": "#facc15",
            "polymath": "#a3e635",
            "legend": "#ff4d6d",
        }
        for name, color in expected.items():
            self.assertEqual(self.colors[name], color)

    def test_badge_text_is_bracketed_lowercase_and_colored(self):
        rendered = self.badge_text("legend")
        self.assertEqual(rendered.plain, "[legend]")
        self.assertIn("#ff4d6d", str(rendered.style))
        self.assertIn("bold", str(rendered.style))
        self.assertEqual(self.badge_text("VIP").plain, "[vip]")
        self.assertIn(self.custom_color, str(self.badge_text("VIP").style))

    def test_compact_rows_keep_three_in_priority_order(self):
        user = {
            "badges": ["early", "coder", "gh", "legend", "owner", "architect", "vip"]
        }
        rendered = self.badges_text(user, limit=3)
        self.assertEqual(rendered.plain, " [owner] [legend] [gh]")

    def test_badges_body_shows_locked_unlocked_and_progress(self):
        user = {
            "username": "hexwitch",
            "id": 4,
            "github_id": 99,
            "badges": ["gh"],
            "badge_stats": stats(yanks_received=12),
        }
        body = self.badges_body(user)
        self.assertIn("[x] [gh]", body.plain)
        self.assertIn("[ ] [legend]", body.plain)
        self.assertIn("12/1000 yanks received", body.plain)
        self.assertIn("0/10 yanks given", body.plain)
        self.assertIn("first 25 github-linked users (excludes owner)", body.plain)


class GrantBadgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        # drop the offline seed so ids and grants are predictable
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM post_yanks")
            self.backend.conn.execute("DELETE FROM friendships")
            self.backend.conn.execute("DELETE FROM posts")
            self.backend.conn.execute("DELETE FROM users")
        self.owner = await self.backend.create_user(
            "orparton",
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            passcode="secret1",
        )
        self.target = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret2",
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def test_non_owner_cannot_grant(self):
        with self.assertRaises(db.EnaidError):
            await self.backend.grant_badge(
                self.target["id"], self.owner["id"], "vip"
            )

    async def test_owner_grants_a_lowercase_custom_badge(self):
        updated = await self.backend.grant_badge(
            self.owner["id"], self.target["id"], "VIP"
        )
        self.assertIn("vip", updated["badges"])
        self.assertEqual(updated["extra_badges"], "vip")
        self.assertIn("vip", (await self.backend.get_user("hexwitch"))["badges"])

    async def test_owner_cannot_grant_earned_or_malformed_badges(self):
        with self.assertRaises(db.EnaidError):
            await self.backend.grant_badge(self.owner["id"], self.target["id"], "legend")
        with self.assertRaises(db.EnaidError):
            await self.backend.grant_badge(
                self.owner["id"], self.target["id"], "Not A Badge!"
            )

    async def test_owner_never_takes_an_early_spot(self):
        owner = await self.backend.get_user("orparton")
        # [early] needs a verified github identity behind the row
        self.assertNotIn("early", (await self.backend.get_user("hexwitch"))["badges"])
        with self.backend.conn:
            self.backend.conn.execute(
                "UPDATE users SET github_id = 4242 WHERE id = ?",
                (self.target["id"],),
            )
        community = await self.backend.get_user("hexwitch")
        self.assertIn("owner", owner["badges"])
        self.assertNotIn("early", owner["badges"])
        self.assertIn("early", community["badges"])

    async def test_grants_survive_a_reload(self):
        await self.backend.grant_badge(self.owner["id"], self.target["id"], "bug-hunter")
        fresh = SQLiteBackend(self.backend.path)
        await fresh.initialize()
        try:
            again = await fresh.get_user_by_id(self.target["id"])
            self.assertIn("bug-hunter", again["badges"])
        finally:
            await fresh.close()


class LiveActivityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            self.backend.conn.execute("DELETE FROM post_yanks")
            self.backend.conn.execute("DELETE FROM friendships")
            self.backend.conn.execute("DELETE FROM posts")
            self.backend.conn.execute("DELETE FROM users")

        self.coder = await self.backend.create_user(
            "coder", bio="", ascii_avatar="", accent_color="#7bd88f", passcode="secret1"
        )
        self.fan = await self.backend.create_user(
            "fan", bio="", ascii_avatar="", accent_color="#7bd88f", passcode="secret2"
        )
        for index in range(3):
            await self.backend.add_post(
                self.coder["id"], f"p{index}", f"print({index})", "python"
            )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def test_computed_badges_are_attached_to_returned_users(self):
        user = await self.backend.get_user("coder")
        self.assertIn("coder", user["badges"])
        self.assertEqual(user["badge_stats"]["program"], 3)
        peers = await self.backend.list_users(self.fan["id"])
        self.assertTrue(all("badges" in peer for peer in peers))

    async def test_feed_posts_carry_their_authors_badges(self):
        posts = await self.backend.list_posts()
        self.assertEqual(len(posts), 3)
        self.assertTrue(all("coder" in post["author_badges"] for post in posts))

    async def test_yanker_awarded_from_the_live_yank_table(self):
        posts = []
        for index in range(10):
            posts.append(
                await self.backend.add_post(
                    self.fan["id"], f"f{index}", "x = 1", "python"
                )
            )
        for post_id in posts:
            await self.backend.yank_post(self.coder["id"], post_id)

        self.assertIn("yanker", (await self.backend.get_user("coder"))["badges"])
        fan_gain = await self.backend.get_user("fan")
        self.assertIn("yanked", fan_gain["badges"])
        self.assertEqual(fan_gain["badge_stats"]["yanks_received"], 10)

    async def test_animated_ascii_and_polymath_counts(self):
        for index in range(5):
            await self.backend.add_post(
                self.coder["id"], f"art{index}", "a\n---FRAME---\nb", "ascii"
            )
        await self.backend.add_post(self.coder["id"], "notes", "hello", "random")
        user = await self.backend.get_user("coder")
        self.assertIn("animator", user["badges"])
        self.assertIn("polymath", user["badges"])
        self.assertIn("artist", user["badges"])


class UiSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_badges_modal_renders_the_card_headlessly(self):
        from textual.app import App, ComposeResult
        from textual.widgets import Static

        from widgets import BadgesModal

        user = {
            "username": "hexwitch",
            "id": 4,
            "github_id": 99,
            "badges": ["gh"],
            "badge_stats": stats(yanks_received=12),
        }

        class ModalTestApp(App):
            def compose(self) -> ComposeResult:
                yield Static("host")

            def on_mount(self) -> None:
                self.push_screen(BadgesModal(user, 2))

        app = ModalTestApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            body = app.screen.query_one("#badges-body", Static)
            rendered = body.render()
            self.assertIn("[x] [gh]", rendered.plain)
            self.assertIn("[ ] [legend]", rendered.plain)
            self.assertIn("12/1000 yanks received", rendered.plain)

    def test_b_keybinding_is_wired(self):
        from main import SETTINGS_ACTIONS, MainScreen
        from modals import SettingsModal

        # `b` left the footer for the [ SETTINGS ] quick actions
        targets = [target for target, _label in SettingsModal({})._quick_actions()]
        self.assertIn("badges", targets)
        self.assertEqual(SETTINGS_ACTIONS["badges"], "badges")
        actions = {binding.action for binding in MainScreen.BINDINGS}
        self.assertIn("badges", actions)


if __name__ == "__main__":
    unittest.main()
