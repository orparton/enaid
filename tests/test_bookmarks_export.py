"""Local post exports (`s`) and private bookmarks (`*`).

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
import widgets  # noqa: E402
from db import EnaidError, SQLiteBackend  # noqa: E402


def sample_post(**overrides):
    data = {
        "id": 12,
        "user_id": 3,
        "username": "orparton",
        "language": "python",
        "caption": "hello",
        "code_snippet": "print('hi')",
    }
    data.update(overrides)
    return data


class ExportTests(unittest.TestCase):
    def test_program_extensions_follow_the_language(self):
        expected = {
            "python": "py",
            "py": "py",
            "javascript": "js",
            "js": "js",
            "typescript": "ts",
            "rust": "rs",
            "go": "go",
            "c": "c",
            "cpp": "cpp",
            "c++": "cpp",
            "bash": "sh",
            "sh": "sh",
            "html": "html",
            "css": "css",
            "ruby": "txt",
        }
        for language, extension in expected.items():
            with self.subTest(language=language):
                self.assertEqual(
                    main.export_extension(sample_post(language=language)), extension
                )

    def test_ascii_extension_depends_on_the_body(self):
        self.assertEqual(
            main.export_extension(
                sample_post(
                    language="ascii",
                    code_snippet="window.frames = [\n  ['x'],\n];",
                )
            ),
            "js",
        )
        self.assertEqual(
            main.export_extension(
                sample_post(language="ascii", code_snippet="\x1b[31mred\x1b[0m")
            ),
            "ans",
        )
        self.assertEqual(
            main.export_extension(
                sample_post(language="ascii", code_snippet="\x1b[2Jcursor art")
            ),
            "ans",
        )
        self.assertEqual(
            main.export_extension(
                sample_post(language="ascii", code_snippet="plain art")
            ),
            "txt",
        )

    def test_random_posts_are_plain_text(self):
        self.assertEqual(
            main.export_extension(
                sample_post(language="random", code_snippet="\x1b[31mwords")
            ),
            "txt",
        )

    def test_filename_is_sanitized_and_names_the_post(self):
        post = sample_post(username="../../Bad Name!", id=7)
        self.assertEqual(main.export_filename(post), "bad_name_post_7.py")

    def test_export_writes_clean_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = main.export_post(
                sample_post(code_snippet="\x1b[31mprint(1)\x1b[0m"), Path(tmp)
            )
            self.assertEqual(path.parent, Path(tmp))
            self.assertEqual(path.name, "orparton_post_12.py")
            self.assertEqual(path.read_text(encoding="utf-8"), "print(1)\n")

            art = main.export_post(
                sample_post(language="ascii", code_snippet="\x1b[31m@\x1b[0m"),
                Path(tmp),
            )
            self.assertEqual(art.name, "orparton_post_12.ans")
            self.assertEqual(art.read_text(encoding="utf-8"), "\x1b[31m@\x1b[0m\n")

    def test_export_creates_its_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "enaid_exports"
            path = main.export_post(sample_post(), nested)
            self.assertTrue(nested.is_dir())
            self.assertTrue(path.is_file())

    def test_display_path_uses_a_tilde(self):
        path = Path.home() / "enaid_exports" / "orparton_post_12.py"
        self.assertEqual(
            main.export_display(path), "~/enaid_exports/orparton_post_12.py"
        )

    def test_both_new_keys_stay_discoverable_in_settings(self):
        from modals import SettingsModal

        bar = main.keybar_text().plain
        self.assertNotIn("s:save", bar)
        self.assertNotIn("*:bookmark", bar)
        hotkeys = SettingsModal({})._hotkeys_text().plain
        self.assertIn("s:save", hotkeys)
        self.assertIn("*:bookmark", hotkeys)


class SavedFilterTests(unittest.TestCase):
    def test_filters_include_saved_and_the_tabs_render_it(self):
        self.assertIn("saved", widgets.FILTERS)
        self.assertIn("[saved]", widgets.FeedTabs().render().plain)

    def test_saved_filter_only_shows_bookmarked_posts(self):
        posts = [sample_post(id=1), sample_post(id=2), sample_post(id=3)]
        shown = widgets.filter_posts(posts, "saved", 3, (), {2, 3})
        self.assertEqual([post["id"] for post in shown], [2, 3])

    def test_an_empty_saved_list_shows_nothing(self):
        posts = [sample_post(id=1)]
        self.assertEqual(widgets.filter_posts(posts, "saved"), [])


class BookmarkBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        with self.backend.conn:
            for table in (
                "post_bookmarks",
                "post_replies",
                "direct_messages",
                "post_yanks",
                "friendships",
                "notifications",
                "posts",
                "banned_usernames",
                "users",
            ):
                self.backend.conn.execute(f"DELETE FROM {table}")
        self.alice = await self.backend.create_user(
            "alice",
            bio="",
            ascii_avatar="",
            accent_color="#7bd88f",
            passcode="secret1",
        )
        self.bob = await self.backend.create_user(
            "bob",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret2",
        )
        self.post_id = await self.backend.add_post(
            self.alice["id"], "one", "print(1)", "python"
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def test_toggle_adds_then_removes_one_bookmark(self):
        self.assertTrue(
            await self.backend.toggle_bookmark(self.alice["id"], self.post_id)
        )
        saved = await self.backend.get_user_by_id(self.alice["id"])
        self.assertEqual(saved["bookmarked_post_ids"], [self.post_id])

        self.assertFalse(
            await self.backend.toggle_bookmark(self.alice["id"], self.post_id)
        )
        saved = await self.backend.get_user_by_id(self.alice["id"])
        self.assertEqual(saved["bookmarked_post_ids"], [])

    async def test_bookmarks_are_private_to_one_operator(self):
        await self.backend.toggle_bookmark(self.alice["id"], self.post_id)
        alice = await self.backend.get_user_by_id(self.alice["id"])
        bob = await self.backend.get_user_by_id(self.bob["id"])
        self.assertEqual(alice["bookmarked_post_ids"], [self.post_id])
        self.assertEqual(bob["bookmarked_post_ids"], [])

    async def test_a_missing_post_cannot_be_bookmarked(self):
        with self.assertRaises(EnaidError):
            await self.backend.toggle_bookmark(self.alice["id"], 999)


if __name__ == "__main__":
    unittest.main()
