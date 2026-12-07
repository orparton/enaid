"""v0.5: one build string and the local [ SETTINGS ] preferences.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from textual.app import App  # noqa: E402

import main  # noqa: E402
import modals  # noqa: E402
import widgets  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class VersionTests(unittest.TestCase):
    """`v0.5.0-beta` lives in exactly one place and every header reads it."""

    def test_one_shared_version_string(self):
        self.assertEqual(widgets.APP_VERSION, "0.5.0-beta")
        self.assertEqual(main.APP_VERSION, widgets.APP_VERSION)
        self.assertEqual(modals.APP_VERSION, widgets.APP_VERSION)

    def test_the_topbar_reads_the_version(self):
        self.assertEqual(main.brand_text().plain, "enaid v0.5.0-beta")

    def test_no_stale_header_string_survives(self):
        for name in ("main.py", "widgets.py", "modals.py"):
            source = (ROOT / name).read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"enaid v0\.1\b", source), f"{name} still prints v0.1"
            )

    def test_pyproject_carries_the_beta(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        match = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
        self.assertIsNotNone(match)
        version = match.group(1)
        self.assertIn(version, {"0.5.0b0", "0.5.0"})
        self.assertTrue(version.startswith("0.5.0"))


class SettingsConfigTests(unittest.TestCase):
    """config.json carries theme, animate_ascii and confirm_delete."""

    def test_defaults_when_no_file_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = main.load_settings(Path(tmp) / "config.json")
        self.assertEqual(
            settings,
            {"theme": "amber", "animate_ascii": True, "confirm_delete": True},
        )

    def test_all_three_preferences_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            saved = main.save_settings(
                {
                    "theme": "cyber",
                    "animate_ascii": False,
                    "confirm_delete": False,
                },
                path,
            )
            self.assertEqual(saved["theme"], "cyber")
            self.assertIs(saved["animate_ascii"], False)
            self.assertIs(saved["confirm_delete"], False)
            self.assertEqual(main.load_settings(path), saved)

            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["theme"], "cyber")
            self.assertIs(data["animate_ascii"], False)
            self.assertIs(data["confirm_delete"], False)

    def test_a_partial_save_keeps_the_other_preferences(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            main.save_settings(
                {"theme": "matrix", "animate_ascii": False, "confirm_delete": False},
                path,
            )
            saved = main.save_settings({"confirm_delete": True}, path)
            self.assertEqual(saved["theme"], "matrix")
            self.assertIs(saved["animate_ascii"], False)
            self.assertIs(saved["confirm_delete"], True)

    def test_booleans_and_themes_are_normalised(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "theme": "nope",
                        "animate_ascii": "off",
                        "confirm_delete": 0,
                    }
                ),
                encoding="utf-8",
            )
            settings = main.load_settings(path)
        self.assertEqual(settings["theme"], "amber")
        self.assertIs(settings["animate_ascii"], False)
        self.assertIs(settings["confirm_delete"], False)

    def test_a_corrupt_config_falls_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(
                main.load_settings(path),
                {"theme": "amber", "animate_ascii": True, "confirm_delete": True},
            )

    def test_unknown_keys_in_the_file_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps({"theme": "mono", "future_key": [1, 2]}),
                encoding="utf-8",
            )
            main.save_settings({"animate_ascii": False}, path)
            data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["future_key"], [1, 2])
        self.assertEqual(data["theme"], "mono")
        self.assertIs(data["animate_ascii"], False)

    def test_the_theme_helpers_keep_the_other_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            main.save_settings({"animate_ascii": False}, path)
            self.assertEqual(main.save_theme_preference("dracula", path), "dracula")
            self.assertEqual(main.load_theme_preference(path), "dracula")
            settings = main.load_settings(path)
        self.assertIs(settings["animate_ascii"], False)
        self.assertIs(settings["confirm_delete"], True)


class SettingsBehaviourTests(unittest.TestCase):
    """The `o` card, the animation switch and the delete confirmation."""

    def tearDown(self):
        widgets.set_animation_enabled(True)

    def test_the_settings_key_is_wired(self):
        self.assertIn(("o", "settings"), main.KEYBINDS)
        bindings = {binding.key: binding.action for binding in main.MainScreen.BINDINGS}
        self.assertEqual(bindings.get("o"), "settings")

    def test_animations_can_be_switched_off(self):
        self.assertIs(widgets.set_animation_enabled(False), False)
        self.assertIs(widgets.ANIMATION_ENABLED, False)
        self.assertIs(widgets.set_animation_enabled(True), True)
        self.assertIs(widgets.ANIMATION_ENABLED, True)

    def test_delete_confirmation_follows_the_preference(self):
        self.assertIs(main.delete_needs_confirmation({"confirm_delete": True}), True)
        self.assertIs(main.delete_needs_confirmation({"confirm_delete": False}), False)
        self.assertIs(main.delete_needs_confirmation(None), True)
        self.assertIs(main.delete_needs_confirmation({}), True)

    def test_the_app_persists_and_applies_preferences(self):
        enaid = main.EnaidApp()
        for name in main.THEME_ORDER:
            enaid.register_theme(main.build_theme(name))
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                merged = enaid.apply_user_settings(
                    {"theme": "matrix", "animate_ascii": False, "confirm_delete": False}
                )
                self.assertEqual(merged["theme"], "matrix")
                self.assertIs(merged["animate_ascii"], False)
                self.assertIs(widgets.ANIMATION_ENABLED, False)
                self.assertIs(enaid.user_settings()["confirm_delete"], False)
                self.assertIs(
                    main.delete_needs_confirmation(enaid.user_settings()), False
                )
                data = json.loads(main.config_path().read_text(encoding="utf-8"))
        self.assertIs(data["animate_ascii"], False)
        self.assertIs(data["confirm_delete"], False)
        self.assertEqual(data["theme"], "matrix")

    def test_the_modal_commits_every_toggle(self):
        applied: list[dict[str, object]] = []

        def on_apply(settings):
            applied.append(dict(settings))
            return dict(settings)

        card = modals.SettingsModal(
            {"theme": "amber", "animate_ascii": True, "confirm_delete": True},
            host="relay.test",
            themes=main.THEME_ORDER,
            on_apply=on_apply,
        )
        card.action_toggle_animate()
        self.assertIs(card.settings["animate_ascii"], False)
        card.action_toggle_confirm()
        self.assertIs(card.settings["confirm_delete"], False)
        card.action_cycle_theme()
        self.assertEqual(card.settings["theme"], "matrix")

        self.assertEqual(len(applied), 3)
        self.assertIs(applied[-1]["animate_ascii"], False)
        self.assertIs(applied[-1]["confirm_delete"], False)
        self.assertEqual(applied[-1]["theme"], "matrix")

    def test_the_modal_labels_read_the_switches_and_version(self):
        card = modals.SettingsModal(
            {"theme": "cyber", "animate_ascii": False, "confirm_delete": True},
            host="relay.test",
        )
        self.assertEqual(card._theme_label(), "[ theme: cyber ]")
        self.assertEqual(card._animate_label(), "[ animate ascii: off ]")
        self.assertEqual(card._confirm_label(), "[ confirm delete: on ]")
        info = card._info_text().plain
        self.assertIn("enaid v0.5.0-beta", info)
        self.assertIn("relay.test", info)


class SettingsCardApp(App):
    """A bare app that opens [ SETTINGS ] on mount, for the card's own UI."""

    CSS_PATH = str(ROOT / "enaid.tcss")

    def __init__(self, moderator: bool = False) -> None:
        super().__init__()
        self.moderator = moderator
        self.results: list[str | None] = []

    def on_mount(self) -> None:
        self.push_screen(
            modals.SettingsModal(
                {"theme": "amber", "animate_ascii": True, "confirm_delete": True},
                host="relay.test",
                themes=main.THEME_ORDER,
                moderator=self.moderator,
            ),
            self.results.append,
        )


class SettingsCardTests(unittest.IsolatedAsyncioTestCase):
    """The card carries the quick actions and keys the footer gave up."""

    async def test_the_card_lists_the_post_and_feed_hotkeys(self):
        app = SettingsCardApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            hotkeys = app.screen.query_one("#settings-hotkeys").content.plain
            for entry in (
                "f:friend",
                "s:save",
                "*:bookmark",
                "d:delete",
                "v:run",
                "t:theme",
            ):
                self.assertIn(entry, hotkeys)
            self.assertNotIn("p:pin", hotkeys)

    async def test_a_plain_member_gets_no_mod_console(self):
        app = SettingsCardApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(len(app.screen.query("#settings-go-edit")), 1)
            self.assertEqual(len(app.screen.query("#settings-go-mod")), 0)

    async def test_a_moderator_gets_the_mod_console_and_pin(self):
        app = SettingsCardApp(moderator=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(len(app.screen.query("#settings-go-mod")), 1)
            hotkeys = app.screen.query_one("#settings-hotkeys").content.plain
            self.assertIn("p:pin", hotkeys)

    async def test_a_quick_action_closes_the_card_with_its_target(self):
        app = SettingsCardApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            self.assertEqual(app.results, ["edit"])
            self.assertNotIsInstance(app.screen, modals.SettingsModal)


class QuickActionTests(unittest.TestCase):
    def test_every_quick_action_names_a_real_screen_hotkey(self):
        card = modals.SettingsModal({}, moderator=True)
        for target, label in card._quick_actions():
            self.assertIn(target, main.SETTINGS_ACTIONS)
            method = main.SETTINGS_ACTIONS[target]
            self.assertTrue(
                callable(getattr(main.MainScreen, f"action_{method}", None)),
                f"{target} -> action_{method}",
            )
            self.assertTrue(label.startswith("[ ") and label.endswith(" ]"))

    def test_only_the_mod_console_is_role_gated(self):
        plain = [target for target, _label in modals.SettingsModal({})._quick_actions()]
        self.assertEqual(plain, ["edit", "badges", "users", "profile"])


if __name__ == "__main__":
    unittest.main()
