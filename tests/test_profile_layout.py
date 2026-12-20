"""The two-column [ PROFILE ] header: emblem, banner, badges, metadata."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
import widgets  # noqa: E402
from db import SQLiteBackend  # noqa: E402

BLOCKS = ("\u2580", "\u2584", "\u2588")


def user(**fields):
    row = {
        "id": 1,
        "username": "crt_kid",
        "status": "",
        "bio": "",
        "badges": [],
        "accent_color": "#ffb000",
        "ascii_avatar": "",
        "last_seen_at": 0,
        "activity": "",
    }
    row.update(fields)
    return row


def has_blocks(plain: str) -> bool:
    return any(block in plain for block in BLOCKS)


class DotMatrixBannerTests(unittest.IsolatedAsyncioTestCase):
    def test_casing_is_preserved(self):
        lower = widgets.username_banner("abc", "#ffb000", 100).plain
        upper = widgets.username_banner("ABC", "#ffb000", 100).plain
        self.assertNotEqual(lower, upper)
        self.assertEqual(len(lower.splitlines()), 4)

    def test_digits_and_handle_characters_have_glyphs(self):
        for char in "09@_-.":
            self.assertIn(char, widgets.DOT_FONT)
            self.assertIn(char, widgets.DOT_COMPACT_FONT)
            self.assertIsNotNone(widgets.dot_matrix_rows(char))
            self.assertIsNotNone(widgets.compact_dot_matrix_rows(char))

    def test_upper_and_lower_letters_and_digits_render_tall(self):
        for text in ("aZ", "AZ", "09", "@crt_kid", "a.b-c_d"):
            rows = widgets.dot_matrix_rows(text)
            self.assertIsNotNone(rows, text)
            self.assertEqual(len(rows), 4)

    def test_compact_font_renders_three_rows(self):
        for text in ("aZ", "09", "crt_kid"):
            rows = widgets.compact_dot_matrix_rows(text)
            self.assertIsNotNone(rows, text)
            self.assertEqual(len(rows), 3)

    def test_narrow_panel_falls_back_to_styled_plain_text(self):
        banner = widgets.username_banner("crt_kid", "#ffb000", 5)
        self.assertEqual(banner.plain, "crt_kid")
        self.assertIn("#ffb000", str(banner.style))

    def test_wide_panel_uses_tall_dot_matrix(self):
        banner = widgets.username_banner("crt_kid", "#ffb000", 80)
        plain = banner.plain
        self.assertTrue(has_blocks(plain))
        self.assertEqual(len(plain.splitlines()), 4)

    def test_medium_panel_steps_down_to_compact_dot_matrix(self):
        # tall needs 7 * 5 - 1 = 34, compact fits at 7 * 4 - 1 = 27
        banner = widgets.username_banner("crt_kid", "#ffb000", 30)
        plain = banner.plain
        self.assertTrue(has_blocks(plain))
        self.assertEqual(len(plain.splitlines()), 3)
        self.assertEqual(len(plain.splitlines()[0]), 27)

    def test_banner_drops_leading_at_sign(self):
        rows = widgets.dot_matrix_rows("crt_kid")
        joined = "\n".join(rows)
        self.assertTrue(has_blocks(joined))
        self.assertEqual(len(rows[0]), widgets.dot_matrix_width("crt_kid"))
        self.assertEqual(len(rows[0]), 7 * 5 - 1)

    def test_art_width_strips_ansi_escape_codes(self):
        lines = (
            "\x1b[31m#####\x1b[0m",
            "\x1b[1;33m########\x1b[0m",
        )
        self.assertEqual(widgets.visible_cell_width(lines), 8)

    def test_art_width_is_capped(self):
        wide = ("#" * 60,)
        self.assertEqual(
            widgets.profile_art_width((wide,)),
            widgets.PROFILE_ART_MAX_WIDTH,
        )
        self.assertEqual(widgets.PROFILE_ART_MAX_WIDTH, 28)

    def test_default_emblem_width_matches_its_widest_row(self):
        animation = widgets.profile_avatar_animation(user(ascii_avatar=""))
        cells = max(len(row) for row in widgets.DEFAULT_EMBLEM)
        self.assertEqual(widgets.profile_art_width(animation.frames), cells)
        self.assertEqual(
            widgets.profile_art_box_width(animation.frames), cells + 2
        )

    def test_default_emblem_is_a_full_width_skull(self):
        rows = widgets.DEFAULT_EMBLEM
        self.assertTrue(18 <= max(len(row) for row in rows) <= 22)
        self.assertTrue(7 <= len(rows) <= 9)
        self.assertEqual(widgets.PROFILE_ART_WIDTH, max(len(row) for row in rows))

    def test_3d_preset_gets_the_full_emblem_width_viewport(self):
        animation = widgets.profile_avatar_animation(
            user(ascii_avatar="@3d:skull")
        )
        self.assertEqual(animation.frames, ())
        self.assertEqual(
            widgets.profile_art_width(animation.frames),
            widgets.PROFILE_ART_WIDTH,
        )
        self.assertGreaterEqual(widgets.PROFILE_ART_WIDTH, 18)

    def test_art_box_width_is_visible_cells_plus_two(self):
        frames = (("\x1b[31m" + "#" * 24 + "\x1b[0m",),)
        self.assertEqual(widgets.profile_art_box_width(frames), 26)
        self.assertEqual(
            widgets.profile_art_box_width((("#" * 60,),)),
            widgets.PROFILE_ART_MAX_WIDTH + 2,
        )

    async def test_profile_art_holds_its_full_width(self):
        from textual.app import App

        class ProfileApp(App):
            def compose(self):
                yield widgets.ProfilePanel()

        app = ProfileApp()
        async with app.run_test(size=(120, 40)) as pilot:
            panel = app.query_one(widgets.ProfilePanel)
            panel.show(user(ascii_avatar=""), 0)
            await pilot.pause()
            art = panel.query_one("#profile-art")
            cells = widgets.profile_art_width(panel._animation.frames)
            self.assertEqual(art.styles.width.value, cells + 2)
            self.assertEqual(art.styles.min_width.value, cells + 2)
            self.assertGreaterEqual(art.size.width, cells + 2)


class BadgeShowcaseTests(unittest.TestCase):
    def test_all_badges_show_with_mid_dot_separators(self):
        showcase = widgets.profile_badges_text(
            user(badges=["owner", "coder", "customtag"])
        )
        self.assertEqual(
            showcase.plain, "[owner] \u00b7 [coder] \u00b7 [customtag]"
        )

    def test_no_badges_shows_dotted_divider(self):
        showcase = widgets.profile_badges_text(user(badges=[]))
        self.assertIn("\u00b7", showcase.plain)
        self.assertNotIn("[", showcase.plain)


class ProfileMetadataTests(unittest.TestCase):
    def test_stat_bar_and_rows_drop_friends_and_role(self):
        meta = widgets.profile_meta_text(
            user(status="building a bucket", bio="hello"),
            {"posts": 4, "followers": 7, "following": 2},
            "#ffb000",
        ).plain
        lines = meta.splitlines()
        self.assertIn(
            "POSTS 4   FOLLOWERS 7   FOLLOWING 2", lines[0]
        )
        keys = [line[: widgets.PROFILE_KEY_WIDTH].strip() for line in lines[1:]]
        self.assertEqual(keys, ["STATUS", "BIO"])
        self.assertNotIn("FRIENDS", meta)
        self.assertNotIn("ROLE", meta)
        self.assertIn("building a bucket", meta)
        self.assertNotIn("RELAY", meta)
        for word in ("ONLINE", "IDLE", "OFFLINE", "online", "idle", "offline"):
            self.assertNotIn(word, meta)

    def test_presence_words_are_not_shown_as_status(self):
        meta = widgets.profile_meta_text(
            user(status="online"),
            {"posts": 1, "followers": 0, "following": 0},
            "#ffb000",
        ).plain
        self.assertNotIn("STATUS", meta)
        self.assertNotIn("ROLE", meta)
        self.assertNotIn("FRIENDS", meta)
        self.assertIn("POSTS 1", meta)
        self.assertIn("FOLLOWERS 0", meta)
        self.assertIn("FOLLOWING 0", meta)

    def test_missing_stats_fall_back_to_zero(self):
        meta = widgets.profile_meta_text(user(), None, "#ffb000").plain
        self.assertEqual(
            meta, "POSTS 0   FOLLOWERS 0   FOLLOWING 0"
        )


class ProfileIdCardRenderTests(unittest.IsolatedAsyncioTestCase):
    def _make_app(self):
        from textual.app import App

        class ProfileApp(App):
            CSS_PATH = str(
                Path(__file__).resolve().parent.parent / "enaid.tcss"
            )

            def compose(self):
                yield widgets.ProfilePanel()

        return ProfileApp()

    def _assert_art_unclipped(self, panel):
        art = panel.query_one("#profile-art", widgets.AnimatedArtView)
        cells = widgets.profile_art_width(panel._animation.frames)
        self.assertEqual(art.styles.width.value, cells + 2)
        self.assertEqual(art.styles.min_width.value, cells + 2)
        self.assertGreaterEqual(art.region.width, cells + 2)
        self.assertGreaterEqual(art.content_size.width, cells)
        self.assertTrue(art.last_frame)
        self.assertLessEqual(
            widgets.visible_cell_width(art.last_frame), cells
        )

    def _assert_id_card(self, panel):
        self.assertFalse(panel.query("#profile-split"))
        top = panel.query_one("#profile-top")
        self.assertEqual(top.parent.id, "profile-header")
        info = panel.query_one("#profile-info")
        self.assertEqual(info.parent.id, "profile-top")
        self.assertEqual(panel.query_one("#profile-name").parent.id, "profile-info")
        self.assertEqual(
            panel.query_one("#profile-badges").parent.id, "profile-info"
        )
        self.assertEqual(
            panel.query_one("#profile-art").parent.id, "profile-top"
        )
        self.assertEqual(
            panel.query_one("#profile-sep").parent.id, "profile-top"
        )
        self.assertEqual(
            panel.query_one("#profile-rule").parent.id, "profile-header"
        )
        self.assertEqual(
            panel.query_one("#profile-meta").parent.id, "profile-header"
        )
        meta = panel.query_one("#profile-meta").render().plain
        self.assertIn("POSTS", meta)
        self.assertIn("FOLLOWERS", meta)
        self.assertIn("FOLLOWING", meta)
        self.assertNotIn("ROLE", meta)
        self.assertNotIn("FRIENDS", meta)
        self._assert_art_unclipped(panel)

    async def test_id_card_puts_banner_left_and_art_right(self):
        app = self._make_app()
        async with app.run_test(size=(120, 40)) as pilot:
            panel = app.query_one(widgets.ProfilePanel)
            panel.show(
                user(ascii_avatar="@3d:skull", badges=["owner", "gh"]),
                {"posts": 2, "followers": 1, "following": 3},
            )
            await pilot.pause()
            self._assert_id_card(panel)
            meta = panel.query_one("#profile-meta").render().plain
            self.assertIn("POSTS 2", meta)
            self.assertIn("FOLLOWERS 1", meta)
            self.assertIn("FOLLOWING 3", meta)

    async def test_showing_another_users_profile_keeps_id_card(self):
        app = self._make_app()
        async with app.run_test(size=(120, 40)) as pilot:
            panel = app.query_one(widgets.ProfilePanel)
            panel.show(
                user(ascii_avatar="@3d:skull"),
                {"posts": 5, "followers": 6, "following": 7},
            )
            await pilot.pause()
            panel.show(
                user(
                    id=2,
                    username="other_operator",
                    ascii_avatar="@3d:skull",
                ),
                {"posts": 0, "followers": 2, "following": 1},
            )
            await pilot.pause()
            self._assert_id_card(panel)
            meta = panel.query_one("#profile-meta").render().plain
            self.assertIn("POSTS 0", meta)
            self.assertIn("FOLLOWERS 2", meta)
            self.assertIn("FOLLOWING 1", meta)

    async def test_edit_profile_modal_has_no_layout_selector(self):
        app = self._make_app()
        async with app.run_test(size=(120, 40)) as pilot:
            app.push_screen(widgets.EditProfileModal(user(ascii_avatar="@3d:skull")))
            await pilot.pause()
            self.assertFalse(app.screen.query("#edit-layout"))


class ProfileStatsDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        self.alice = await self.backend.create_user(
            "alice",
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            passcode="secret1",
        )
        self.bob = await self.backend.create_user(
            "bob",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret2",
        )
        self.carol = await self.backend.create_user(
            "carol",
            bio="",
            ascii_avatar="",
            accent_color="#5fafff",
            passcode="secret3",
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def test_counts_track_posts_and_accepted_friendships(self):
        first = await self.backend.add_post(
            self.alice["id"], "one", "print(1)", "python"
        )
        await self.backend.add_post(
            self.alice["id"], "two", "print(2)", "python"
        )
        await self.backend.add_post(
            self.bob["id"], "bob one", "print(3)", "python"
        )
        # bob sends a request (pending): neither side has a follow yet
        self.assertEqual(
            await self.backend.friend_action(
                self.bob["id"], self.alice["id"]
            ),
            "sent",
        )
        stats = await self.backend.profile_stats(self.alice["id"])
        self.assertEqual(
            stats, {"posts": 2, "followers": 0, "following": 0}
        )
        # alice accepts bob: both follow each other
        self.assertEqual(
            await self.backend.friend_action(
                self.alice["id"], self.bob["id"]
            ),
            "accepted",
        )
        self.assertEqual(
            await self.backend.profile_stats(self.alice["id"]),
            {"posts": 2, "followers": 1, "following": 1},
        )
        self.assertEqual(
            await self.backend.profile_stats(self.bob["id"]),
            {"posts": 1, "followers": 1, "following": 1},
        )
        self.assertEqual(
            await self.backend.profile_stats(self.carol["id"]),
            {"posts": 0, "followers": 0, "following": 0},
        )
        # deleting a post lowers the count for that author at once
        await self.backend.delete_post(self.alice["id"], first)
        self.assertEqual(
            (await self.backend.profile_stats(self.alice["id"]))["posts"],
            1,
        )

    async def test_database_wrapper_forwards_profile_stats(self):
        wrapper = db.Database(self.backend)
        self.assertEqual(
            await wrapper.profile_stats(self.carol["id"]),
            {"posts": 0, "followers": 0, "following": 0},
        )


class CustomStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        await self.backend.initialize()
        self.user = await self.backend.create_user(
            "status_user",
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            passcode="secret1",
        )

    async def asyncTearDown(self):
        await self.backend.close()
        self._tmp.cleanup()

    async def _save(self, status):
        return await self.backend.update_profile(
            self.user["id"],
            bio="",
            ascii_avatar="",
            accent_color="#ffb000",
            status=status,
        )

    async def test_new_account_defaults_to_an_empty_status(self):
        stored = await self.backend.get_user_by_id(self.user["id"])
        self.assertEqual(stored["status"], "")
        meta = widgets.profile_meta_text(
            stored, {"posts": 0, "followers": 0, "following": 0}, "#ffb000"
        ).plain
        self.assertNotIn("STATUS", meta)

    async def test_custom_status_saves_and_renders(self):
        await self._save("building a bucket")
        stored = await self.backend.get_user_by_id(self.user["id"])
        self.assertEqual(stored["status"], "building a bucket")
        meta = widgets.profile_meta_text(
            stored, {"posts": 0, "followers": 0, "following": 0}, "#ffb000"
        ).plain
        lines = meta.splitlines()
        self.assertIn("POSTS 0", lines[0])
        self.assertIn("STATUS", lines[1])
        self.assertIn("building a bucket", lines[1])

    async def test_status_strips_control_characters_and_newlines(self):
        await self._save(
            "  shipping" + chr(0x9B) + "2J" + chr(10) + "fixes  " + chr(13) + chr(10) + "now "
        )
        stored = await self.backend.get_user_by_id(self.user["id"])
        self.assertEqual(stored["status"], "shipping2J fixes now")

    async def test_empty_status_clears_a_saved_one(self):
        await self._save("busy")
        await self._save("")
        stored = await self.backend.get_user_by_id(self.user["id"])
        self.assertEqual(stored["status"], "")
        meta = widgets.profile_meta_text(
            stored, {"posts": 0, "followers": 0, "following": 0}, "#ffb000"
        ).plain
        self.assertNotIn("STATUS", meta)

    async def test_too_long_status_is_refused_cleanly(self):
        await self._save("short")
        with self.assertRaises(db.EnaidError) as caught:
            await self._save("x" * 81)
        self.assertIn("80", str(caught.exception))
        stored = await self.backend.get_user_by_id(self.user["id"])
        self.assertEqual(stored["status"], "short")

    async def test_extra_status_length_is_accepted_up_to_the_limit(self):
        await self._save("y" * 80)
        stored = await self.backend.get_user_by_id(self.user["id"])
        self.assertEqual(stored["status"], "y" * 80)


class EditStatusFieldTests(unittest.IsolatedAsyncioTestCase):
    async def test_edit_modal_invites_a_custom_status(self):
        from textual.app import App

        class ModalApp(App):
            def on_mount(self):
                self.push_screen(widgets.EditProfileModal(user()))

        app = ModalApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            labels = [
                static.render().plain
                for static in app.screen.query(".field-label")
            ]
            self.assertIn("Custom status (optional, max 80 chars)", labels)
            field = app.screen.query_one("#edit-status", widgets.Input)
            self.assertEqual(field.max_length, 80)
            placeholder = field.placeholder.lower()
            for word in ("online", "away", "offline"):
                self.assertNotIn(word, placeholder)


class EmblemFallbackTests(unittest.TestCase):
    def test_empty_avatar_uses_default_emblem(self):
        animation = widgets.profile_avatar_animation(user(ascii_avatar=""))
        self.assertEqual(animation.frames, (widgets.DEFAULT_EMBLEM,))
        self.assertEqual(animation.label, "emblem")

    def test_custom_avatar_is_used_when_set(self):
        animation = widgets.profile_avatar_animation(
            user(ascii_avatar="hello art")
        )
        self.assertEqual(animation.frames[0][0], "hello art")


if __name__ == "__main__":
    unittest.main()
