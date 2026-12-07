"""Long posts: collapsed feed cards, the full-post viewer, and payload caps.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
import widgets  # noqa: E402
from db import SQLiteBackend  # noqa: E402
from textual.app import App  # noqa: E402
from textual.widgets import Static  # noqa: E402
from widgets import PostCard, preview_post_code  # noqa: E402

LONG = "\n".join(f"print({index})  # line {index}" for index in range(1, 31))
SHORT = "print('one')\nprint('two')"


def make_post(**fields):
    """One feed row, shaped the way both backends deliver it."""
    post = {
        "id": 1,
        "user_id": 2,
        "username": "hexwitch",
        "caption": "long one",
        "code_snippet": LONG,
        "language": "python",
        "created_at": "2026-01-01 10:00",
        "yanks": 0,
        "reply_count": 0,
        "is_pinned": 0,
        "accent_color": "#ff5f5f",
        "author_badges": ["coder"],
    }
    post.update(fields)
    return post


class PreviewTests(unittest.TestCase):
    """The collapse rule itself: twelve lines or 700 characters."""

    def test_a_short_post_is_shown_whole(self):
        self.assertEqual(preview_post_code(SHORT), (SHORT, 0))

    def test_a_post_over_twelve_lines_keeps_its_first_twelve(self):
        preview, hidden = preview_post_code(LONG)
        self.assertEqual(preview.splitlines(), LONG.splitlines()[:12])
        self.assertEqual(hidden, 18)

    def test_a_post_over_the_char_cap_collapses_even_when_short_in_lines(self):
        wide = "\n".join("x" * 200 for _ in range(5))  # 1004 chars, 5 lines
        preview, hidden = preview_post_code(wide)
        self.assertLessEqual(len(preview), widgets.FEED_PREVIEW_CHARS)
        self.assertGreater(hidden, 0)

    def test_one_enormous_line_keeps_a_head_not_an_empty_card(self):
        preview, hidden = preview_post_code("z" * 5000)
        self.assertEqual(preview, "z" * widgets.FEED_PREVIEW_CHARS)
        self.assertEqual(hidden, 1)

    def test_the_hint_names_the_way_in(self):
        hint = widgets.preview_hint(18).plain
        self.assertIn("(+18 more lines", hint)
        self.assertIn("press Enter to inspect full post", hint)


class CardApp(App):
    """A bare app holding one feed card, so its children can be queried."""

    def __init__(self, post):
        super().__init__()
        self.post = post

    def compose(self):
        yield PostCard(self.post)


class CardCollapseTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_card_shows_twelve_lines_and_a_hint(self):
        app = CardApp(make_post())
        async with app.run_test() as pilot:
            await pilot.pause()
            card = app.query_one(PostCard)
            code = card.query_one(".post-code", Static).content
            self.assertNotIn("line 13", code.code)
            self.assertIn("line 12", code.code)
            hint = card.query_one(".post-more", Static).content.plain
            self.assertIn("(+18 more lines", hint)
            # the stored post is untouched: y/s/v read the whole body
            self.assertEqual(card.post["code_snippet"], LONG)

    async def test_a_short_card_has_no_hint(self):
        app = CardApp(make_post(code_snippet=SHORT))
        async with app.run_test() as pilot:
            await pilot.pause()
            card = app.query_one(PostCard)
            self.assertEqual(len(card.query(".post-more")), 0)
            code = card.query_one(".post-code", Static).content
            self.assertIn("print('two')", code.code)


class ScreenCase(unittest.IsolatedAsyncioTestCase):
    """A signed-in main screen over a throwaway SQLite database."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            for table in ("post_yanks", "friendships", "posts", "users"):
                self.backend.conn.execute(f"DELETE FROM {table}")
        self.me = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret1",
        )
        self.other = await self.backend.create_user(
            "crt_kid",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret2",
        )
        self.post_id = await self.backend.add_post(
            self.other["id"], "long one", LONG, "python"
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    def _app(self):
        from main import MainScreen

        backend = self.backend
        operator = self.me
        css = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

        class PayloadApp(App):
            CSS_PATH = css

            def __init__(self):
                super().__init__()
                self.db = db.Database(backend)
                self.operator = operator

            def set_operator(self, user):
                self.operator = user

            def on_mount(self):
                self.push_screen(MainScreen())

        return PayloadApp()

    def _export_dir(self):
        return Path(self._tmp.name) / "exports"


class ViewerTests(ScreenCase):
    async def test_enter_opens_the_whole_post(self):
        from main import MainScreen
        from modals import PostViewerModal

        app = self._app()
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(app.screen.feed.current_post()["id"], self.post_id)

            await pilot.press("enter")
            await pilot.pause()
            viewer = app.screen
            self.assertIsInstance(viewer, PostViewerModal)
            self.assertEqual(viewer.code, LONG)
            body = viewer.query_one("#viewer-code", Static).content
            self.assertIn("line 30", body.code)
            self.assertTrue(body.word_wrap, "the viewer wraps so nothing is cropped")

            await pilot.press("escape")
            await pilot.pause()
            self.assertIsInstance(app.screen, MainScreen)

    async def test_yank_inside_the_viewer_copies_the_whole_body(self):
        clipboard = []
        app = self._app()
        app.copy_to_clipboard = clipboard.append
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause()
        self.assertEqual(clipboard, [LONG])

    async def test_save_inside_the_viewer_writes_the_whole_body(self):
        target = self._export_dir()
        with mock.patch.dict(os.environ, {"ENAID_EXPORT_DIR": str(target)}):
            app = self._app()
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("s")
                await pilot.pause()
        written = list(target.iterdir())
        self.assertEqual(len(written), 1)
        self.assertIn("line 30", written[0].read_text(encoding="utf-8"))

    async def test_run_inside_the_viewer_hands_over_the_whole_snippet(self):
        app = self._app()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("v")
            await pilot.pause()
            runner = app.screen
            self.assertIsInstance(runner, widgets.SandboxRunnerModal)
            self.assertEqual(runner.post["code_snippet"], LONG)


class FeedKeyTests(ScreenCase):
    async def test_the_feed_keys_use_the_untruncated_body(self):
        clipboard = []
        target = self._export_dir()
        with mock.patch.dict(os.environ, {"ENAID_EXPORT_DIR": str(target)}):
            app = self._app()
            app.copy_to_clipboard = clipboard.append
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("y")
                await pilot.pause()
                await pilot.press("s")
                await pilot.pause()
                await pilot.press("v")
                await pilot.pause()
                self.assertEqual(app.screen.post["code_snippet"], LONG)

        self.assertEqual(clipboard, [LONG])
        written = list(target.iterdir())
        self.assertEqual(len(written), 1)
        self.assertIn("line 30", written[0].read_text(encoding="utf-8"))


class PayloadCapTests(unittest.IsolatedAsyncioTestCase):
    """`relay/worker.js` and the local backends share these two ceilings."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            for table in ("post_yanks", "friendships", "posts", "users"):
                self.backend.conn.execute(f"DELETE FROM {table}")
        self.me = await self.backend.create_user(
            "hexwitch",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret1",
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    def test_the_limits_are_per_kind(self):
        self.assertEqual(db.post_length_limit("python"), 16_000)
        self.assertEqual(db.post_length_limit("ascii"), 16_000)
        self.assertEqual(db.post_length_limit("random"), 2_000)

    async def test_a_program_post_at_the_cap_is_stored(self):
        post_id = await self.backend.add_post(
            self.me["id"], "one file", "x" * 16_000, "python"
        )
        self.assertTrue(post_id)

    async def test_an_oversized_program_post_is_refused(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.add_post(
                self.me["id"], "too big", "x" * 16_001, "python"
            )
        self.assertEqual(
            str(caught.exception), "Post exceeds maximum length (16,000 chars)"
        )

    async def test_an_oversized_ascii_post_is_refused(self):
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.add_post(
                self.me["id"], "too big", "x" * 16_001, "ascii"
            )
        self.assertIn("16,000 chars", str(caught.exception))

    async def test_a_random_post_keeps_the_shorter_ceiling(self):
        post_id = await self.backend.add_post(
            self.me["id"], "note", "y" * 2_000, "random"
        )
        self.assertTrue(post_id)
        with self.assertRaises(db.EnaidError) as caught:
            await self.backend.add_post(
                self.me["id"], "note", "y" * 2_001, "random"
            )
        self.assertEqual(
            str(caught.exception), "Post exceeds maximum length (2,000 chars)"
        )


if __name__ == "__main__":
    unittest.main()
