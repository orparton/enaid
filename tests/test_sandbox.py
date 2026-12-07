"""The remote sandbox runner never runs post code locally.

Run with ``python -m unittest discover -s tests``.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from textual.app import App  # noqa: E402

import widgets  # noqa: E402
from widgets import SandboxRunnerModal  # noqa: E402


class FakeResponse:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class FakeClient:
    """Records the outgoing request; the real network is never touched."""

    last = None
    response = None
    error = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None):
        FakeClient.last = {"url": url, "json": json, "timeout": self.kwargs.get("timeout")}
        if FakeClient.error is not None:
            raise FakeClient.error
        return FakeResponse(FakeClient.response)


class SanitizeOutputTests(unittest.TestCase):
    def test_keeps_sgr_and_drops_every_other_escape(self):
        raw = "\x1b[31mred\x1b[0m\x1b[2J\x1b]0;title\x07plain\x1b[?25l"
        clean = widgets.sanitize_sandbox_output(raw)
        self.assertIn("\x1b[31mred\x1b[0m", clean)
        self.assertNotIn("\x1b[2J", clean)
        self.assertNotIn("\x1b]0;", clean)
        self.assertNotIn("\x1b[?25l", clean)
        self.assertIn("plain", clean)

    def test_caps_output_at_the_limit(self):
        clean = widgets.sanitize_sandbox_output("x" * 9000)
        self.assertEqual(len(clean), widgets.SANDBOX_OUTPUT_LIMIT)
        self.assertTrue(clean.endswith("[output truncated]"))

    def test_normalizes_carriage_returns(self):
        self.assertEqual(widgets.sanitize_sandbox_output("a\r\nb\rc"), "a\nb\nc")


class SandboxLanguageTests(unittest.TestCase):
    def test_supported_aliases(self):
        self.assertEqual(widgets.sandbox_language("cpp"), "c++")
        self.assertEqual(widgets.sandbox_language("JS"), "javascript")
        self.assertEqual(widgets.sandbox_language("[python]"), "python")
        self.assertIsNone(widgets.sandbox_language("haskell"))

    def test_runnable_post_needs_supported_language_and_code(self):
        self.assertTrue(
            widgets.runnable_post({"language": "rust", "code_snippet": "fn main(){}"})
        )
        self.assertFalse(
            widgets.runnable_post({"language": "ascii", "code_snippet": "art"})
        )
        self.assertFalse(
            widgets.runnable_post({"language": "python", "code_snippet": "   "})
        )
        self.assertFalse(widgets.runnable_post(None))


class KeybarTests(unittest.TestCase):
    def test_run_lives_in_settings_not_the_footer(self):
        from main import keybar_text
        from modals import SettingsModal

        self.assertNotIn("v:run", keybar_text().plain)
        self.assertIn("v:run", SettingsModal({})._hotkeys_text().plain)


class CooldownApp(App):
    """A bare app that opens the sandbox modal for one post."""

    def __init__(self, post):
        super().__init__()
        self.post = post

    def on_mount(self):
        self.push_screen(SandboxRunnerModal(self.post))


class FakePress:
    """The part of ActionLabel.Pressed that run_pressed uses."""

    def stop(self):
        return None


class CooldownTests(unittest.TestCase):
    def test_cooldown_blocks_immediate_back_to_back_runs(self):
        # Textual's test app needs its own loop; IsolatedAsyncioTestCase starts
        # a different runner and stalls before the modal mounts.
        asyncio.run(self._cooldown_scenario())

    async def _cooldown_scenario(self):
        calls = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_runner(language, code):
            calls.append((language, code))
            started.set()
            await release.wait()
            return {
                "ok": True,
                "stdout": "hi",
                "stderr": "",
                "code": 0,
                "signal": None,
            }

        with mock.patch.object(widgets, "run_in_sandbox", slow_runner):
            app = CooldownApp({"language": "python", "code_snippet": "print(1)"})
            async with app.run_test() as pilot:
                await pilot.pause()
                modal = app.screen
                button = modal.query_one("#sandbox-run", widgets.ActionLabel)
                self.assertEqual(button.label, widgets.SANDBOX_RUN_LABEL)

                first = asyncio.create_task(modal.run_pressed(FakePress()))
                await started.wait()
                self.assertTrue(button.disabled, "disabled while executing")
                self.assertEqual(button.label, widgets.SANDBOX_RUNNING_LABEL)

                release.set()
                await first
                self.assertEqual(len(calls), 1)
                self.assertTrue(button.disabled, "disabled through the cooldown")
                self.assertEqual(button.label, "[ wait 5s... ]")

                # a second click (or Enter) inside the window does nothing
                await modal.run_pressed(FakePress())
                self.assertEqual(len(calls), 1)

                # walk the visible countdown without waiting five real seconds
                labels = []
                for _ in range(widgets.SANDBOX_COOLDOWN_SECONDS):
                    modal._tick_cooldown()
                    labels.append(button.label)
                self.assertEqual(
                    labels,
                    [
                        "[ wait 4s... ]",
                        "[ wait 3s... ]",
                        "[ wait 2s... ]",
                        "[ wait 1s... ]",
                        widgets.SANDBOX_RUN_LABEL,
                    ],
                )
                self.assertFalse(button.disabled)

                await modal.run_pressed(FakePress())
                self.assertEqual(len(calls), 2, "runs again once the cooldown ends")
                modal._stop_cooldown()


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeClient.last = None
        FakeClient.error = None
        FakeClient.response = {
            "language": "python",
            "version": "3.12.0",
            "run": {
                "stdout": "\x1b[32mhi\x1b[0m\x1b[2J" + "x" * 5000,
                "stderr": "\x1b[31moops\x1b[0m",
                "code": 0,
                "signal": None,
            },
        }
        patcher = mock.patch.object(widgets.httpx, "AsyncClient", FakeClient)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_posts_piston_limits_and_sanitizes_output(self):
        result = await widgets.run_in_sandbox("cpp", "int main(){return 0;}")
        self.assertTrue(result["ok"])
        self.assertEqual(FakeClient.last["url"], widgets.SANDBOX_ENDPOINT)
        payload = FakeClient.last["json"]
        self.assertEqual(payload["language"], "c++")
        self.assertEqual(payload["version"], "*")
        self.assertEqual(payload["run_timeout"], 3000)
        self.assertEqual(payload["compile_timeout"], 5000)
        self.assertEqual(payload["run_memory_limit"], 128000000)
        self.assertEqual(payload["files"][0]["name"], "main.cpp")
        self.assertEqual(payload["files"][0]["content"], "int main(){return 0;}")
        self.assertIn("\x1b[32mhi\x1b[0m", result["stdout"])
        self.assertNotIn("\x1b[2J", result["stdout"])
        self.assertLessEqual(len(result["stdout"]), 4000)
        self.assertIn("\x1b[31moops\x1b[0m", result["stderr"])
        self.assertEqual(result["code"], 0)

    async def test_unsupported_language_never_opens_a_socket(self):
        class ExplodingClient:
            def __init__(self, **kwargs):
                raise AssertionError("network client created for a bad language")

        with mock.patch.object(widgets.httpx, "AsyncClient", ExplodingClient):
            result = await widgets.run_in_sandbox("haskell", "main = putStrLn \"hi\"")
        self.assertFalse(result["ok"])
        self.assertIn("unsupported language", result["error"])

    async def test_timeout_is_reported_not_raised(self):
        FakeClient.error = httpx.TimeoutException("slow")
        result = await widgets.run_in_sandbox("python", "print(1)")
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["error"])

    async def test_network_error_is_reported_not_raised(self):
        FakeClient.error = httpx.ConnectError("no route")
        result = await widgets.run_in_sandbox("python", "print(1)")
        self.assertFalse(result["ok"])
        self.assertIn("unavailable", result["error"])

    async def test_malformed_response_is_reported(self):
        FakeClient.response = {"language": "python"}
        result = await widgets.run_in_sandbox("python", "print(1)")
        self.assertFalse(result["ok"])
        self.assertIn("unexpected response", result["error"])

    async def test_a_post_without_code_is_not_sent(self):
        result = await widgets.run_in_sandbox("python", "   ")
        self.assertFalse(result["ok"])
        self.assertIsNone(FakeClient.last)

    def test_runner_source_has_no_local_execution_path(self):
        source = inspect.getsource(widgets.run_in_sandbox) + inspect.getsource(
            widgets.SandboxRunnerModal
        )
        for token in (
            "subprocess",
            "os.system",
            "os.popen",
            "Popen",
            "eval(",
            "exec(",
            "pty.spawn",
        ):
            self.assertNotIn(token, source, f"local execution token: {token}")
