"""v0.4: live heartbeat presence, @mention alerts and retro themes.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
import main  # noqa: E402
import widgets  # noqa: E402
from db import SQLiteBackend  # noqa: E402


class PresenceTests(unittest.TestCase):
    """The 45s / 5m thresholds behind the online / idle / offline glyphs."""

    NOW = 1_700_000_000

    def test_thresholds_are_45_seconds_and_five_minutes(self):
        now = self.NOW
        self.assertEqual(db.PRESENCE_ONLINE_SECONDS, 45)
        self.assertEqual(db.PRESENCE_IDLE_SECONDS, 300)
        self.assertEqual(db.presence_state(now - 1, now), "online")
        self.assertEqual(db.presence_state(now - 44, now), "online")
        self.assertEqual(db.presence_state(now - 45, now), "idle")
        self.assertEqual(db.presence_state(now - 299, now), "idle")
        self.assertEqual(db.presence_state(now - 300, now), "offline")
        self.assertEqual(db.presence_state(now - 10_000, now), "offline")

    def test_a_row_that_never_beat_is_offline(self):
        self.assertEqual(db.presence_state(0, self.NOW), "offline")
        self.assertEqual(db.presence_state(None, self.NOW), "offline")

    def test_glyph_per_state(self):
        self.assertEqual(db.presence_glyph("online"), "\u25cf")
        self.assertEqual(db.presence_glyph("idle"), "\u25d0")
        self.assertEqual(db.presence_glyph("offline"), "\u25cb")
        self.assertFalse(hasattr(db, "presence_label"))

    def test_presence_text_is_a_coloured_dot_with_no_word(self):
        now = time.time()
        online = widgets.presence_text({"last_seen_at": int(now - 3)}, now)
        self.assertEqual(online.plain.strip(), "\u25cf")
        self.assertIn(widgets.PRESENCE_GREEN, str(online.style))

        idle = widgets.presence_text({"last_seen_at": int(now - 120)}, now)
        self.assertEqual(idle.plain.strip(), "\u25d0")

        offline = widgets.presence_text({"last_seen_at": 0}, now)
        self.assertEqual(offline.plain.strip(), "\u25cb")

    def test_profile_and_peer_rows_print_no_bracketed_state_word(self):
        now = time.time()
        user = {
            "id": 7,
            "username": "alice",
            "status": "building a bucket",
            "tag": "[+]",
            "badges": ["coder"],
            "accent_color": "#7bd88f",
            "last_seen_at": int(now - 3),
            "activity": "posting",
        }
        row = widgets.peer_line(user).plain
        self.assertIn("\u25cf", row)
        for word in ("ONLINE", "IDLE", "OFFLINE"):
            self.assertNotIn(word, row)

    def test_the_topbar_prints_handle_and_badges_only(self):
        now = time.time()
        user = {
            "id": 1,
            "username": "orparton",
            "status": "ONLINE",
            "badges": ["owner", "gh"],
            "last_seen_at": int(now - 3),
        }
        who = main.MainScreen._who_text(None, user).plain
        self.assertTrue(who.startswith("@orparton "), who)
        self.assertIn("[owner]", who)
        self.assertIn("[gh]", who)
        for word in ("ONLINE", "IDLE", "OFFLINE", "\u25cf"):
            self.assertNotIn(word, who)

    def test_profile_meta_prints_no_empty_status_brackets(self):
        user = {
            "username": "orparton",
            "status": "",
            "bio": "",
            "badges": [],
            "last_seen_at": int(time.time()),
            "activity": "",
        }
        line = widgets.profile_meta_text(
            user,
            {"posts": 0, "followers": 0, "following": 0},
            "#ffb000",
        ).plain
        self.assertNotIn("[ ", line)
        self.assertIn("POSTS 0", line)
        self.assertIn("FOLLOWERS 0", line)
        self.assertIn("FOLLOWING 0", line)
        self.assertNotIn("FRIENDS", line)
        self.assertNotIn("ROLE", line)
        self.assertNotIn("RELAY", line)

    def test_profile_meta_brackets_a_real_status(self):
        user = {
            "username": "orparton",
            "status": "building a bucket",
            "bio": "",
            "badges": [],
            "last_seen_at": int(time.time()),
            "activity": "",
        }
        line = widgets.profile_meta_text(
            user,
            {"posts": 2, "followers": 3, "following": 4},
            "#ffb000",
        ).plain
        self.assertIn("[ building a bucket ]", line)
        self.assertIn("POSTS 2", line)
        self.assertIn("FOLLOWERS 3", line)
        self.assertIn("FOLLOWING 4", line)
        self.assertNotIn("FRIENDS", line)
        self.assertNotIn("ROLE", line)

    def test_peer_row_shows_presence_activity_and_custom_status(self):
        now = time.time()
        peer = {
            "id": 2,
            "username": "alice",
            "status": "building a bucket",
            "tag": "[+]",
            "badges": [],
            "last_seen_at": int(now - 5),
            "activity": "posting",
        }
        line = widgets.peer_line(peer).plain
        self.assertIn("\u25cf @alice", line)
        self.assertIn("[posting...]", line)
        self.assertIn("building", line)
        self.assertIn("[+]", line)

    def test_activity_is_hidden_once_the_row_is_offline(self):
        peer = {
            "id": 2,
            "username": "alice",
            "status": "",
            "tag": "[+]",
            "badges": [],
            "last_seen_at": 0,
            "activity": "posting",
        }
        line = widgets.peer_line(peer).plain
        self.assertIn("\u25cb", line)
        self.assertNotIn("[posting...]", line)

    def test_presence_words_are_never_custom_status_labels(self):
        now = time.time()
        for word in ("online", "idle", "offline", "away", "Online"):
            self.assertEqual(widgets.display_status(word), "")
            user = {
                "id": 2,
                "username": "alice",
                "status": word,
                "tag": "[+]",
                "badges": [],
                "accent_color": "#7bd88f",
                "last_seen_at": int(now - 5),
                "activity": "",
            }
            profile = widgets.profile_meta_text(
                user,
                {"posts": 0, "followers": 0, "following": 0},
                "#ffb000",
            ).plain.lower()
            self.assertNotIn(f"[ {word.lower()} ]", profile)
            row = widgets.peer_line(user).plain.lower()
            self.assertNotIn(word.lower(), row)

    def test_mentions_are_lowercased_deduplicated_and_not_mid_word(self):
        found = db.mention_handles(
            "hey @Alice and @alice, cc @crt_kid",
            "@crt_kid again",
        )
        self.assertEqual(found, ["alice", "crt_kid"])
        self.assertEqual(db.mention_handles("mail me at bob@alice.dev"), [])
        self.assertEqual(db.mention_handles("no handle here"), [])


class LoginPresenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_newest_users_hides_presence_words(self):
        from textual.app import App

        class FakeDb:
            async def all_users(self):
                return [
                    {
                        "id": 2,
                        "username": "alice",
                        "status": "online",
                        "accent_color": "#ffb000",
                        "last_seen_at": int(time.time()),
                    },
                    {
                        "id": 1,
                        "username": "bob",
                        "status": "offline",
                        "accent_color": "#5fafff",
                        "last_seen_at": 0,
                    },
                ]

        class LoginApp(App):
            CSS_PATH = str(Path(__file__).resolve().parent.parent / "enaid.tcss")

            def __init__(self):
                super().__init__()
                self.db = FakeDb()
                self.startup_error = None

            def on_mount(self):
                self.push_screen(main.LoginScreen())

        app = LoginApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            text = app.screen.query_one("#login-seeds").content.plain.lower()
            self.assertIn("@alice", text)
            self.assertIn("@bob", text)
            self.assertNotIn("online", text)
            self.assertNotIn("offline", text)


class AlertBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.backend = SQLiteBackend(Path(self._tmp.name) / "enaid.db")
        self.addAsyncCleanup(self.backend.close)
        await self.backend.initialize()
        with self.backend.conn:
            for table in (
                "notifications",
                "post_replies",
                "post_yanks",
                "direct_messages",
                "friendships",
                "posts",
                "banned_usernames",
                "users",
            ):
                self.backend.conn.execute(f"DELETE FROM {table}")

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
            accent_color="#5fafff",
            passcode="secret2",
        )
        self.carol = await self.backend.create_user(
            "carol",
            bio="",
            ascii_avatar="",
            accent_color="#ff5f5f",
            passcode="secret3",
        )
        # a heartbeat, so presence in the list is live rather than offline
        await self.backend.touch_presence(self.alice["id"], "posting")
        self.post = await self.backend.add_post(
            self.alice["id"], "token bucket", "pub struct Bucket;", "rust"
        )

    async def alert_rows(self, user):
        return await self.backend.list_alerts(user["id"])


class HeartbeatTests(AlertBase):
    async def test_a_heartbeat_records_time_and_activity(self):
        row = self.backend.conn.execute(
            "SELECT last_seen_at, activity FROM users WHERE id = ?",
            (self.alice["id"],),
        ).fetchone()
        self.assertGreater(int(row["last_seen_at"]), 0)
        self.assertEqual(row["activity"], "posting")
        self.assertEqual(
            db.presence_state(row["last_seen_at"]), "online"
        )

    async def test_repeat_heartbeats_are_throttled(self):
        first = await self.backend.touch_presence(self.bob["id"])
        self.assertTrue(first)
        second = await self.backend.touch_presence(self.bob["id"])
        self.assertFalse(second, "a second poll inside the window must not write")

    async def test_a_changed_activity_writes_immediately(self):
        await self.backend.touch_presence(self.carol["id"], "posting")
        self.assertTrue(
            await self.backend.touch_presence(self.carol["id"], "in sandbox")
        )
        row = self.backend.conn.execute(
            "SELECT activity FROM users WHERE id = ?", (self.carol["id"],)
        ).fetchone()
        self.assertEqual(row["activity"], "in sandbox")

    async def test_presence_reaches_the_user_rows(self):
        user = await self.backend.get_user_by_id(self.alice["id"])
        self.assertEqual(db.presence_state(user["last_seen_at"]), "online")
        peers = await self.backend.list_users(self.bob["id"])
        alice = next(peer for peer in peers if peer["id"] == self.alice["id"])
        self.assertEqual(db.presence_state(alice["last_seen_at"]), "online")


class AlertCreationTests(AlertBase):
    async def test_a_reply_alerts_the_post_author(self):
        await self.backend.create_reply(self.bob["id"], self.post, "nice bucket")
        rows = await self.alert_rows(self.alice)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "reply")
        self.assertEqual(int(rows[0]["actor_id"]), int(self.bob["id"]))
        self.assertEqual(int(rows[0]["post_id"]), self.post)
        self.assertEqual(rows[0]["actor_username"], "bob")
        self.assertIn("nice bucket", rows[0]["snippet"])
        self.assertEqual(await self.backend.unread_alert_count(self.alice["id"]), 1)

    async def test_a_self_reply_never_alerts_you(self):
        await self.backend.create_reply(self.alice["id"], self.post, "mine")
        self.assertEqual(await self.alert_rows(self.alice), [])

    async def test_an_at_mention_in_a_post_alerts_that_operator(self):
        await self.backend.add_post(
            self.bob["id"], "hey @alice, look at this", "print(1)", "python"
        )
        rows = await self.alert_rows(self.alice)
        self.assertEqual([row["kind"] for row in rows], ["mention"])
        self.assertIn("@alice", rows[0]["snippet"])

    async def test_an_at_mention_in_a_reply_alerts_both_parties(self):
        await self.backend.create_reply(
            self.bob["id"], self.post, "@carol see @alice's bucket"
        )
        alice_kinds = [row["kind"] for row in await self.alert_rows(self.alice)]
        carol_kinds = [row["kind"] for row in await self.alert_rows(self.carol)]
        # newest first: the mention was written after the reply
        self.assertEqual(alice_kinds, ["mention", "reply"])
        self.assertEqual(carol_kinds, ["mention"])

    async def test_a_mention_of_yourself_is_ignored(self):
        await self.backend.add_post(
            self.bob["id"], "@bob notes to self", "print(1)", "python"
        )
        self.assertEqual(await self.alert_rows(self.bob), [])

    async def test_a_yank_alerts_the_author_once(self):
        await self.backend.yank_post(self.bob["id"], self.post)
        await self.backend.yank_post(self.bob["id"], self.post)
        rows = await self.alert_rows(self.alice)
        self.assertEqual([row["kind"] for row in rows], ["yank"])
        self.assertEqual(int(rows[0]["post_id"]), self.post)

    async def test_a_friend_request_and_its_acceptance_alert(self):
        await self.backend.friend_action(self.bob["id"], self.carol["id"])
        carol_rows = await self.alert_rows(self.carol)
        self.assertEqual([row["kind"] for row in carol_rows], ["friend"])
        self.assertIn("sent you", carol_rows[0]["snippet"])

        await self.backend.friend_action(self.carol["id"], self.bob["id"])
        bob_rows = await self.alert_rows(self.bob)
        self.assertEqual([row["kind"] for row in bob_rows], ["friend"])
        self.assertIn("accepted", bob_rows[0]["snippet"])

    async def test_alerts_are_capped_at_the_latest_fifty(self):
        for index in range(60):
            await self.backend.create_reply(
                self.bob["id"], self.post, f"reply {index}"
            )
        stored = self.backend.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ?",
            (self.alice["id"],),
        ).fetchone()[0]
        self.assertEqual(int(stored), db.ALERT_LIMIT)
        rows = await self.backend.list_alerts(
            self.alice["id"], limit=db.ALERT_LIMIT
        )
        self.assertEqual(len(rows), db.ALERT_LIMIT)
        # newest first, and the oldest trimmed away
        self.assertIn("reply 59", rows[0]["snippet"])
        self.assertNotIn("reply 0", [row["snippet"] for row in rows])

    async def test_mark_alerts_read_clears_the_unread_count(self):
        await self.backend.create_reply(self.bob["id"], self.post, "one")
        await self.backend.create_reply(self.carol["id"], self.post, "two")
        self.assertEqual(await self.backend.unread_alert_count(self.alice["id"]), 2)

        marked = await self.backend.mark_alerts_read(self.alice["id"])
        self.assertEqual(marked, 2)
        self.assertEqual(await self.backend.unread_alert_count(self.alice["id"]), 0)
        rows = await self.alert_rows(self.alice)
        self.assertTrue(all(int(row["is_read"]) == 1 for row in rows))
        # a second mark is a no-op, not an error
        self.assertEqual(await self.backend.mark_alerts_read(self.alice["id"]), 0)


class RelayAlertTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if db.httpx is None:  # pragma: no cover - httpx is a hard dependency
            self.skipTest("httpx is not installed")
        self.backend = db.RelayBackend("https://relay.test/api")
        self.addAsyncCleanup(self.backend.close)
        self.payloads: list[dict] = []

    async def test_alerts_and_unread_count_land_in_the_snapshot(self):
        alerts = [
            {
                "id": 9,
                "user_id": 1,
                "actor_id": 2,
                "kind": "mention",
                "post_id": 4,
                "snippet": "@ada look",
                "is_read": 0,
                "created_at": "2026-01-01 10:00",
                "actor_username": "bob",
                "actor_accent": "#5fafff",
            }
        ]

        async def fake_call(action, **payload):
            self.payloads.append({"action": action, **payload})
            if action == "mark_alerts_read":
                return {"ok": True, "marked": 1}
            return {
                "ok": True,
                "version": 3,
                "users": [{"id": 1, "username": "ada", "badges": []}],
                "posts": [],
                "friendships": [],
                "unread_dm_count": 0,
                "unread_alert_count": 1,
                "alerts": alerts,
            }

        self.backend._call = fake_call
        await self.backend.refresh()

        self.assertEqual(await self.backend.unread_alert_count(1), 1)
        rows = await self.backend.list_alerts(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor_username"], "bob")

        marked = await self.backend.mark_alerts_read(1)
        self.assertEqual(marked, 1)
        self.assertEqual(await self.backend.unread_alert_count(1), 1)
        self.assertEqual(
            [call["action"] for call in self.payloads],
            ["get_state", "mark_alerts_read", "get_state"],
        )

    async def test_the_unchanged_reply_still_carries_the_alert_count(self):
        async def fake_call(action, **payload):
            return {
                "ok": True,
                "unchanged": True,
                "version": 3,
                "unread_dm_count": 0,
                "unread_alert_count": 4,
            }

        self.backend._call = fake_call
        self.backend._state_version = 3
        await self.backend.refresh()
        self.assertEqual(await self.backend.unread_alert_count(1), 4)


class ThemeTests(unittest.TestCase):
    def test_five_builtin_retro_themes(self):
        self.assertEqual(
            main.THEME_ORDER, ("amber", "matrix", "cyber", "dracula", "mono")
        )
        self.assertEqual(main.DEFAULT_THEME, "amber")
        self.assertEqual(len(main.THEMES), 5)
        for name in main.THEME_ORDER:
            palette = main.THEMES[name]
            for slot in (
                "background",
                "surface",
                "text",
                "muted",
                "primary",
                "accent",
            ):
                self.assertRegex(palette[slot], r"^#[0-9a-fA-F]{6}$")
            # every panel keeps a pure-black canvas in every phosphor
            self.assertEqual(palette["background"], "#000000")
            # borders and titles are two distinct slots
            self.assertNotEqual(palette["primary"], palette["accent"])

    def test_every_palette_stays_legible_on_its_background(self):
        def luminance(colour: str) -> float:
            red, green, blue = (
                int(colour[offset : offset + 2], 16) / 255 for offset in (1, 3, 5)
            )
            return 0.2126 * red + 0.7152 * green + 0.0722 * blue

        for name in main.THEME_ORDER:
            palette = main.THEMES[name]
            background = luminance(palette["background"])
            for slot in ("text", "muted", "primary", "accent"):
                self.assertGreaterEqual(
                    luminance(palette[slot]) - background,
                    0.25,
                    f"{name}.{slot} is too dark for its background",
                )

    def test_cycling_wraps_after_mono(self):
        self.assertEqual(main.next_theme("amber"), "matrix")
        self.assertEqual(main.next_theme("matrix"), "cyber")
        self.assertEqual(main.next_theme("cyber"), "dracula")
        self.assertEqual(main.next_theme("dracula"), "mono")
        self.assertEqual(main.next_theme("mono"), "amber")
        self.assertEqual(main.next_theme("nonsense"), "matrix")

    def test_an_unknown_theme_falls_back_to_amber(self):
        self.assertEqual(main.theme_key("nope"), "amber")
        self.assertEqual(main.theme_key(None), "amber")
        self.assertEqual(main.theme_key("CYBER"), "cyber")

    def test_each_palette_builds_a_textual_theme(self):
        theme = main.build_theme("matrix")
        self.assertEqual(theme.name, "enaid-matrix")
        self.assertTrue(theme.dark)
        self.assertEqual(main.build_theme("nope").name, "enaid-amber")

    def test_theme_preference_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            self.assertEqual(main.load_theme_preference(path), "amber")
            self.assertEqual(main.save_theme_preference("cyber", path), "cyber")
            self.assertEqual(main.load_theme_preference(path), "cyber")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["theme"], "cyber")
            # an invalid value is normalised before it is written
            self.assertEqual(main.save_theme_preference("bogus", path), "amber")
            self.assertEqual(main.load_theme_preference(path), "amber")

    def test_a_corrupt_config_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(main.load_theme_preference(path), "amber")

    def test_the_xdg_config_home_is_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                self.assertEqual(
                    main.config_path(), Path(tmp) / "enaid" / "config.json"
                )
                self.assertEqual(main.save_theme_preference("mono"), "mono")
                self.assertEqual(main.load_theme_preference(), "mono")

    def test_switching_repaints_both_colour_sources(self):
        import modals

        enaid = main.EnaidApp()
        for name in main.THEME_ORDER:
            enaid.register_theme(main.build_theme(name))
        try:
            self.assertEqual(enaid.apply_theme("cyber"), "cyber")
            self.assertEqual(enaid.theme, "enaid-cyber")
            for slot in ("primary", "accent"):
                self.assertEqual(
                    getattr(widgets, slot.upper()), main.THEMES["cyber"][slot]
                )
                self.assertEqual(
                    getattr(main, slot.upper()), main.THEMES["cyber"][slot]
                )
            # modals reads the live widgets globals, not an import snapshot
            self.assertEqual(modals.widgets.ACCENT, main.THEMES["cyber"]["accent"])
            # markup rendered after the switch wears the new primary
            active = str(widgets.FeedTabs("all").render().spans[0].style)
            self.assertIn(main.THEMES["cyber"]["primary"], active)
        finally:
            enaid.apply_theme("amber")
        self.assertEqual(widgets.PRIMARY, main.THEMES["amber"]["primary"])
        self.assertEqual(widgets.ACCENT, main.THEMES["amber"]["accent"])

    def test_cycle_theme_persists_the_next_palette(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                app = main.EnaidApp()
                for name in main.THEME_ORDER:
                    app.register_theme(main.build_theme(name))
                self.assertEqual(app._theme_name, "amber")
                self.assertEqual(app.cycle_theme(), "matrix")
                self.assertEqual(app.theme, "enaid-matrix")
                # it is written to the XDG location, not a caller path
                self.assertEqual(main.load_theme_preference(), "matrix")
                self.assertTrue(main.config_path().is_file())


class KeybarTests(unittest.TestCase):
    """The footer keeps the daily keys; the rest live inside [ SETTINGS ]."""

    def test_the_footer_shows_only_the_daily_shortcuts(self):
        self.assertEqual(
            main.keybar_text().plain,
            "j/k:scroll  tab:filter  /:search  n:post  r:reply  y:yank  "
            "i:inbox  c:chat  a:alerts  w:shame  o:settings  q:quit",
        )

    def test_the_footer_never_outgrows_a_narrow_terminal(self):
        # 113 columns for the daily set; only the live counts can widen it
        self.assertLessEqual(len(main.keybar_text().plain), 113)
        self.assertLessEqual(
            len(main.keybar_text(9, 9, 9).plain), main.COMPACT_WIDTH
        )
        self.assertLessEqual(
            len(main.keybar_text(99, 99, 99).plain), main.COMPACT_WIDTH
        )

    def test_unread_alerts_are_highlighted(self):
        bar = main.keybar_text(alerts=3)
        self.assertIn("a:alerts (3)", bar.plain)
        self.assertNotIn("a:alerts (", main.keybar_text().plain)

    def test_banned_handles_are_counted_in_the_footer(self):
        bar = main.keybar_text(banned=2)
        self.assertIn("w:shame (2)", bar.plain)
        self.assertNotIn("w:shame (", main.keybar_text().plain)


class AlertsScreenTests(AlertBase):
    def _app(self, operator):
        from textual.app import App

        from main import MainScreen

        backend = self.backend
        config = Path(self._tmp.name) / "theme.json"

        class WaveApp(App):
            def __init__(self):
                super().__init__()
                self.db = db.Database(backend)
                self.operator = operator
                self._theme_name = "amber"

            def cycle_theme(self):
                key = main.next_theme(self._theme_name)
                main.save_theme_preference(key, config)
                self._theme_name = key
                return key

            def set_operator(self, user):
                self.operator = user

            def on_mount(self):
                self.push_screen(MainScreen())

        return WaveApp()

    async def test_pressing_a_opens_alerts_and_marks_them_read(self):
        from modals import AlertsModal

        await self.backend.create_reply(self.bob["id"], self.post, "nice bucket")
        alice = await self.backend.get_user_by_id(self.alice["id"])
        app = self._app(alice)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            await pilot.pause()
            self.assertIsInstance(app.screen, AlertsModal)
            await pilot.press("escape")
            await pilot.pause()
        self.assertEqual(await self.backend.unread_alert_count(self.alice["id"]), 0)

    async def test_pressing_t_cycles_and_persists_the_theme(self):
        alice = await self.backend.get_user_by_id(self.alice["id"])
        app = self._app(alice)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("t")
            await pilot.pause()
            self.assertEqual(app._theme_name, "matrix")
        self.assertEqual(
            main.load_theme_preference(Path(self._tmp.name) / "theme.json"),
            "matrix",
        )


if __name__ == "__main__":
    unittest.main()
