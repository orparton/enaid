"""v0.3 wave 1: owner pins, the interactive [ USERS ] directory, live `/` search.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from db import SQLiteBackend  # noqa: E402
from widgets import PostCard, filter_posts, search_posts  # noqa: E402


def make_post(**fields):
    """One feed row, shaped the way both backends deliver it."""
    post = {
        "id": 1,
        "user_id": 2,
        "username": "hexwitch",
        "caption": "",
        "code_snippet": "",
        "language": "python",
        "created_at": "2026-01-01 10:00",
        "yanks": 0,
        "is_pinned": 0,
        "accent_color": "#ff5f5f",
        "author_badges": [],
    }
    post.update(fields)
    return post


class PinPostTests(unittest.IsolatedAsyncioTestCase):
    """`pin_post` is owner-only and keeps at most one pinned row."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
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
        self.member = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret2",
        )
        self.first = await self.backend.add_post(
            self.member["id"], "first", "print(1)", "python"
        )
        self.second = await self.backend.add_post(
            self.member["id"], "second", "print(2)", "python"
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def _pinned_ids(self):
        rows = await self.backend.list_posts()
        return [int(post["id"]) for post in rows if int(post["is_pinned"] or 0) == 1]

    async def test_a_regular_operator_cannot_pin(self):
        self.assertEqual(int(self.owner["is_owner"]), 1)
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.pin_post(self.member["id"], self.first)
        self.assertEqual(
            str(caught.exception), "only an [owner] or [mod] can pin a post"
        )
        self.assertEqual(await self._pinned_ids(), [])

    async def test_the_owner_pins_a_post(self):
        pinned = await self.backend.pin_post(self.owner["id"], self.first)
        self.assertTrue(pinned)
        self.assertEqual(await self._pinned_ids(), [self.first])

    async def test_pinning_another_post_unpins_the_previous_one(self):
        await self.backend.pin_post(self.owner["id"], self.first)
        await self.backend.pin_post(self.owner["id"], self.second)
        self.assertEqual(await self._pinned_ids(), [self.second])

    async def test_pressing_again_unpins_the_post(self):
        await self.backend.pin_post(self.owner["id"], self.first)
        pinned = await self.backend.pin_post(self.owner["id"], self.first)
        self.assertFalse(pinned)
        self.assertEqual(await self._pinned_ids(), [])

    async def test_pinning_a_missing_post_fails(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.pin_post(self.owner["id"], 999999)
        self.assertIn("already gone", str(caught.exception))

    async def test_old_tables_gain_the_pin_column(self):
        columns = {
            row["name"]
            for row in self.backend.conn.execute("PRAGMA table_info(posts)")
        }
        self.assertIn("is_pinned", columns)


class PinnedSortingTests(unittest.TestCase):
    def test_pinned_sits_on_top_of_all(self):
        posts = [
            make_post(id=3, caption="newest"),
            make_post(id=1, caption="pinned", is_pinned=1),
            make_post(id=2, caption="older"),
        ]
        visible = filter_posts(posts, "all")
        self.assertEqual([post["id"] for post in visible], [1, 3, 2])

    def test_pinned_survives_the_top_filter(self):
        posts = [
            make_post(id=3, yanks=50),
            make_post(id=1, yanks=0, is_pinned=1),
            make_post(id=2, yanks=10),
        ]
        visible = filter_posts(posts, "top")
        self.assertEqual([post["id"] for post in visible], [1, 3, 2])

    def test_pinned_category_post_leads_that_filter(self):
        posts = [
            make_post(id=3, language="python"),
            make_post(id=1, language="python", is_pinned=1),
            make_post(id=2, language="rust"),
        ]
        visible = filter_posts(posts, "program")
        self.assertEqual([post["id"] for post in visible], [1, 3, 2])

    def test_a_pinned_post_that_does_not_match_the_filter_is_absent(self):
        posts = [
            make_post(id=1, language="ascii", is_pinned=1),
            make_post(id=2, language="python"),
        ]
        self.assertEqual(
            [post["id"] for post in filter_posts(posts, "program")], [2]
        )
        self.assertEqual(
            [post["id"] for post in filter_posts(posts, "ascii")], [1]
        )

    def test_feed_header_shows_the_amber_pinned_badge(self):
        card = PostCard(make_post(id=1, is_pinned=1))
        self.assertIn("[pinned]", card._header().plain)
        plain = PostCard(make_post(id=2))._header().plain
        self.assertNotIn("[pinned]", plain)


class LiveSearchTests(unittest.TestCase):
    def setUp(self):
        self.posts = [
            make_post(
                id=1,
                username="hexwitch",
                language="rust",
                caption="token bucket",
                code_snippet="pub struct Bucket {",
            ),
            make_post(
                id=2,
                username="crt_kid",
                language="python",
                caption="retry with jitter",
                code_snippet="time.sleep(delay)",
            ),
            make_post(
                id=3,
                username="tty_wizard",
                language="ascii",
                caption="trefoil knot",
                code_snippet="@3d:knot",
            ),
        ]

    def test_empty_query_keeps_every_post(self):
        self.assertEqual(len(search_posts(self.posts, "")), 3)
        self.assertEqual(len(search_posts(self.posts, "   ")), 3)

    def test_keyword_matches_caption_and_snippet(self):
        self.assertEqual([p["id"] for p in search_posts(self.posts, "bucket")], [1])
        self.assertEqual([p["id"] for p in search_posts(self.posts, "sleep")], [2])

    def test_language_tag_matches(self):
        self.assertEqual(
            [p["id"] for p in search_posts(self.posts, "rust")], [1]
        )
        self.assertEqual(
            [p["id"] for p in search_posts(self.posts, "ascii")], [3]
        )

    def test_at_handle_only_looks_at_the_author(self):
        self.assertEqual(
            [p["id"] for p in search_posts(self.posts, "@crt")], [2]
        )
        # a caption mentioning the handle is not an author match
        posts = [make_post(id=9, username="hexwitch", caption="thanks @crt_kid")]
        self.assertEqual(search_posts(posts, "@crt"), [])

    def test_terms_are_combined(self):
        self.assertEqual(
            [p["id"] for p in search_posts(self.posts, "python jitter")], [2]
        )
        self.assertEqual(search_posts(self.posts, "python bucket"), [])

    def test_search_filters_the_visible_feed(self):
        visible = filter_posts(self.posts, "all")
        self.assertEqual(
            [p["id"] for p in search_posts(visible, "retry")], [2]
        )


class MainScreenWaveTests(unittest.IsolatedAsyncioTestCase):
    """The screen itself: `/` search, `u` focus, enter, and owner `p`."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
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
        self.me = await self.backend.create_user(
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
        self.rust = await self.backend.add_post(
            self.me["id"], "token bucket", "pub struct Bucket {", "rust"
        )
        self.python = await self.backend.add_post(
            self.other["id"], "retry with jitter", "time.sleep(delay)", "python"
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    def _app(self, as_owner=False):
        from textual.app import App

        from main import MainScreen

        operator = self.owner if as_owner else self.me
        backend = self.backend
        css = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

        class WaveApp(App):
            CSS_PATH = css

            def __init__(self):
                super().__init__()
                self.db = db.Database(backend)
                self.operator = operator

            def set_operator(self, user):
                self.operator = user

            def on_mount(self):
                self.push_screen(MainScreen())

        return WaveApp()

    async def test_slash_opens_a_live_search_bar(self):
        from textual.widgets import Input

        from widgets import FeedPanel, PostCard

        app = self._app()
        async with app.run_test() as pilot:
            await pilot.pause()
            feed = app.screen.query_one(FeedPanel)
            self.assertEqual(len(feed.query(PostCard)), 2)

            await pilot.press("/")
            await pilot.pause()
            search = app.screen.query_one("#feed-search", Input)
            self.assertTrue(search.display)
            self.assertTrue(search.has_focus)

            for key in ("r", "u", "s", "t"):
                await pilot.press(key)
            await pilot.pause()
            self.assertEqual(len(feed.query(PostCard)), 1)
            self.assertEqual(feed.current_post()["id"], self.rust)

    async def test_escape_clears_the_search(self):
        from textual.widgets import Input

        from widgets import FeedPanel, PostCard

        app = self._app()
        async with app.run_test() as pilot:
            await pilot.pause()
            feed = app.screen.query_one(FeedPanel)
            await pilot.press("/")
            for key in ("r", "u", "s", "t"):
                await pilot.press(key)
            await pilot.pause()
            self.assertEqual(len(feed.query(PostCard)), 1)

            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(len(feed.query(PostCard)), 2)
            self.assertFalse(app.screen.query_one("#feed-search", Input).display)
            self.assertEqual(app.screen._search, "")

    async def test_u_focuses_the_directory_and_j_walks_it(self):
        app = self._app()
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            panel = screen._peer_panel()
            self.assertFalse(panel.has_focus)

            await pilot.press("u")
            await pilot.pause()
            self.assertTrue(panel.has_focus)
            first = panel.current_peer()
            self.assertIsNotNone(first)

            await pilot.press("j")
            await pilot.pause()
            second = panel.current_peer()
            self.assertNotEqual(first["id"], second["id"])

    async def test_enter_loads_the_directory_selection_into_profile(self):
        app = self._app()
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            await pilot.press("u")
            await pilot.pause()
            panel = screen._peer_panel()
            peer = panel.current_peer()

            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(screen._profile_user_id, peer["id"])
            self.assertIn(f"@{peer['username']}", screen.profile.border_title)

            await pilot.press("m")
            await pilot.pause()
            self.assertIsNone(screen._profile_user_id)
            self.assertTrue(screen._pinned_self)

    async def test_owner_p_pins_the_selected_post(self):
        app = self._app(as_owner=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            selected = app.screen.feed.current_post()
            await pilot.press("p")
            await pilot.pause()

            rows = await self.backend.list_posts()
            pinned = [row for row in rows if int(row["is_pinned"] or 0) == 1]
            self.assertEqual([row["id"] for row in pinned], [selected["id"]])
            self.assertEqual(app.screen.feed.current_post()["id"], selected["id"])

    async def test_owner_keybar_stays_streamlined(self):
        app = self._app(as_owner=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertIn("/:search", bar)
            self.assertIn("o:settings", bar)
            self.assertNotIn("p:pin", bar)
            self.assertNotIn("u:users", bar)

    async def test_member_keybar_has_no_pin(self):
        app = self._app()
        async with app.run_test() as pilot:
            await pilot.pause()
            bar = app.screen.query_one("#keybar").content.plain
            self.assertNotIn("p:pin", bar)


if __name__ == "__main__":
    unittest.main()
