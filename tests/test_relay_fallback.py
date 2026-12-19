"""Relay fallback: move to the mirror only when the primary cannot connect."""

from __future__ import annotations

import asyncio
import unittest
from urllib.parse import urlsplit

import db


class FakeResponse:
    def __init__(self, payload, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class FakeClient:
    """A relay that answers from a script and records the URLs it was asked."""

    def __init__(self, replies) -> None:
        self.replies = list(replies)
        self.urls: list[str] = []
        self.timeouts: list[float | None] = []

    async def post(self, url, json=None, timeout=None):
        self.urls.append(url)
        self.timeouts.append(None if timeout is None else timeout.connect)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def aclose(self) -> None:
        return None


class RelayFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if db.httpx is None:  # pragma: no cover - httpx is a hard dependency
            self.skipTest("httpx is not installed")

    def _backend(self, fallback="https://mirror.test"):
        backend = db.RelayBackend("https://primary.test", fallback_url=fallback)
        self.addAsyncCleanup(backend.close)
        return backend

    def _use(self, backend, *replies):
        client = FakeClient(replies)
        backend._client = client
        return client

    async def test_a_blocked_primary_moves_the_session_to_the_mirror(self):
        backend = self._backend()
        client = self._use(
            backend,
            db.httpx.ConnectError("blocked"),
            FakeResponse({"ok": True, "value": 1}),
            FakeResponse({"ok": True, "value": 2}),
        )

        self.assertEqual(await backend._call("ping"), {"ok": True, "value": 1})
        self.assertEqual(await backend._call("ping"), {"ok": True, "value": 2})
        self.assertEqual(
            client.urls,
            ["https://primary.test", "https://mirror.test", "https://mirror.test"],
        )
        self.assertTrue(backend.using_fallback)
        self.assertIn("mirror.test", backend.label)

    async def test_a_tls_failure_also_uses_the_mirror(self):
        backend = self._backend()
        client = self._use(
            backend,
            db.httpx.ConnectError("certificate verify failed"),
            FakeResponse({"ok": True}),
        )

        await backend._call("ping")
        self.assertEqual(client.urls[-1], "https://mirror.test")

    async def test_an_error_status_never_diverts_to_the_mirror(self):
        backend = self._backend()
        client = self._use(
            backend, FakeResponse({"ok": False, "error": "nope"}, status_code=400)
        )

        with self.assertRaises(db.EnaidError) as caught:
            await backend._call("ping")
        self.assertIn("nope", str(caught.exception))
        self.assertEqual(client.urls, ["https://primary.test"])
        self.assertFalse(backend.using_fallback)
        self.assertEqual(backend.label, "relay primary.test")

    async def test_both_hosts_down_is_one_clean_error(self):
        backend = self._backend()
        client = self._use(
            backend,
            db.httpx.ConnectTimeout("blocked"),
            db.httpx.ConnectTimeout("mirror blocked"),
        )

        with self.assertRaises(db.EnaidError) as caught:
            await backend._call("ping")
        self.assertIn("relay unreachable", str(caught.exception))
        self.assertEqual(
            len(client.urls), 2, "one failed attempt per host, no repeats"
        )

    async def test_a_mirror_that_dies_hands_the_session_back(self):
        backend = self._backend()
        client = self._use(
            backend,
            db.httpx.ConnectError("blocked"),
            FakeResponse({"ok": True}),
            db.httpx.ConnectTimeout("mirror gone"),
            FakeResponse({"ok": True}),
        )

        await backend._call("ping")
        self.assertTrue(backend.using_fallback)
        await backend._call("ping")
        self.assertFalse(backend.using_fallback)
        self.assertEqual(
            client.urls,
            [
                "https://primary.test",
                "https://mirror.test",
                "https://mirror.test",
                "https://primary.test",
            ],
        )

    async def test_a_mirror_that_matches_the_primary_is_ignored(self):
        backend = self._backend(fallback="https://primary.test/")
        self.assertEqual(backend.fallback_urls, [])
        client = self._use(backend, db.httpx.ConnectError("blocked"))

        with self.assertRaises(db.EnaidError):
            await backend._call("ping")
        self.assertEqual(client.urls, ["https://primary.test"])

    async def test_a_filtered_default_relay_reaches_the_built_in_mirror(self):
        backend = db.RelayBackend(
            db.DEFAULT_API_URL, fallback_url=list(db.DEFAULT_FALLBACK_URLS)
        )
        self.addAsyncCleanup(backend.close)
        client = self._use(
            backend,
            db.httpx.ConnectError("blocked"),
            FakeResponse({"ok": True}),
        )

        self.assertEqual(await backend._call("ping"), {"ok": True})
        self.assertEqual(
            client.urls, [db.DEFAULT_API_URL, db.DEFAULT_FALLBACK_URLS[0]]
        )
        self.assertTrue(backend.using_fallback)
        self.assertEqual(backend.label, "relay enaid-vercel.vercel.app (mirror)")

    async def test_mirrors_are_tried_in_order_and_the_working_one_is_cached(self):
        primary = "https://primary.test"
        first = "https://first.test"
        second = "https://second.test/api/relay"
        backend = db.RelayBackend(primary, fallback_url=[first, second])
        self.addAsyncCleanup(backend.close)
        client = self._use(
            backend,
            db.httpx.ConnectError("blocked"),
            db.httpx.ConnectTimeout("first mirror blocked"),
            FakeResponse({"ok": True}),
            FakeResponse({"ok": True}),
        )

        self.assertEqual(await backend._call("ping"), {"ok": True})
        self.assertEqual(await backend._call("ping"), {"ok": True})
        self.assertEqual(client.urls, [primary, first, second, second])
        self.assertTrue(backend.using_fallback)
        self.assertEqual(backend.label, "relay second.test (mirror)")

    async def test_a_blocked_host_is_given_up_after_three_seconds(self):
        backend = self._backend()
        self.assertEqual(db.RELAY_CONNECT_TIMEOUT, 3.0)
        self.assertEqual(
            backend._client.timeout.connect, db.RELAY_CONNECT_TIMEOUT
        )

    async def test_a_sleeping_mirror_gets_longer_to_wake_than_the_primary(self):
        backend = db.RelayBackend(
            db.DEFAULT_API_URL, fallback_url=list(db.DEFAULT_FALLBACK_URLS)
        )
        self.addAsyncCleanup(backend.close)
        client = self._use(
            backend,
            db.httpx.ConnectError("blocked"),
            db.httpx.ConnectTimeout("vercel blocked"),
            db.httpx.ConnectTimeout("netlify blocked"),
            FakeResponse({"ok": True}),
        )

        self.assertEqual(await backend._call("ping"), {"ok": True})
        self.assertEqual(
            client.timeouts,
            [
                db.RELAY_CONNECT_TIMEOUT,
                db.RELAY_CONNECT_TIMEOUT,
                db.RELAY_CONNECT_TIMEOUT,
                db.RELAY_WAKE_CONNECT_TIMEOUT,
            ],
        )
        self.assertGreater(db.RELAY_WAKE_CONNECT_TIMEOUT, db.RELAY_CONNECT_TIMEOUT)
        self.assertEqual(backend.label, "relay enaid.onrender.com (mirror)")

    async def test_no_mirror_configured_behaves_exactly_as_before(self):
        backend = self._backend(fallback=None)
        client = self._use(backend, db.httpx.ConnectError("blocked"))

        with self.assertRaises(db.EnaidError) as caught:
            await backend._call("ping")
        self.assertIn("ConnectError", str(caught.exception))
        self.assertEqual(client.urls, ["https://primary.test"])


class ConfigureFallbackTests(unittest.TestCase):
    def _configure(self, env):
        database = db.configure(env)
        self.addCleanup(asyncio.run, database.close())
        return database

    def test_the_fallback_url_reaches_the_relay_backend(self):
        database = self._configure(
            {
                "ENAID_API_URL": "https://relay.example.test",
                db.RELAY_FALLBACK_ENV: "https://mirror.example.test/",
            }
        )
        self.assertEqual(database.mode, "relay")
        self.assertEqual(
            database.backend.fallback_urls, ["https://mirror.example.test"]
        )

    def test_the_fallback_rides_along_with_the_default_relay(self):
        database = self._configure(
            {db.RELAY_FALLBACK_ENV: "https://mirror.example.test"}
        )
        self.assertEqual(database.backend.api_url, db.DEFAULT_API_URL)
        self.assertEqual(
            database.backend.fallback_urls, ["https://mirror.example.test"]
        )

    def test_the_default_relay_carries_every_built_in_mirror_in_order(self):
        database = self._configure({})
        self.assertEqual(database.backend.api_url, db.DEFAULT_API_URL)
        self.assertEqual(
            database.backend.fallback_urls, list(db.DEFAULT_FALLBACK_URLS)
        )
        vercel, netlify, render = (
            urlsplit(url) for url in database.backend.fallback_urls
        )
        self.assertEqual((vercel.scheme, vercel.netloc), ("https", "enaid-vercel.vercel.app"))
        self.assertEqual(vercel.path, "")
        self.assertEqual((netlify.scheme, netlify.netloc), ("https", "enaid-bbs.netlify.app"))
        self.assertEqual(netlify.path, "/api/relay")
        self.assertEqual((render.scheme, render.netloc), ("https", "enaid.onrender.com"))
        self.assertEqual(render.path, "/api/relay")

    def test_a_comma_separated_override_replaces_the_built_in_mirrors(self):
        database = self._configure(
            {
                db.RELAY_FALLBACK_ENV:
                    "https://first.example.test, https://second.example.test/api/relay,"
            }
        )
        self.assertEqual(
            database.backend.fallback_urls,
            ["https://first.example.test", "https://second.example.test/api/relay"],
        )

    def test_a_named_relay_gets_no_mirror_unless_asked(self):
        database = self._configure({"ENAID_API_URL": "https://relay.example.test"})
        self.assertEqual(database.backend.fallback_urls, [])

    def test_no_built_in_mirror_uses_plain_http(self):
        for url in db.DEFAULT_FALLBACK_URLS:
            self.assertEqual(urlsplit(url).scheme, "https", url)

    def test_a_private_ip_plain_http_mirror_is_refused(self):
        with self.assertRaises(db.EnaidError) as caught:
            db.configure({db.RELAY_FALLBACK_ENV: "http://10.217.4.231/enaid"})
        self.assertIn("https://", str(caught.exception))

    def test_a_plain_http_mirror_is_refused_off_localhost(self):
        with self.assertRaises(db.EnaidError) as caught:
            db.configure({db.RELAY_FALLBACK_ENV: "http://mirror.example.test"})
        self.assertIn("https://", str(caught.exception))

    def test_one_plain_http_mirror_in_a_list_is_refused(self):
        with self.assertRaises(db.EnaidError) as caught:
            db.configure(
                {
                    db.RELAY_FALLBACK_ENV:
                        "https://good.example.test, http://bad.example.test"
                }
            )
        self.assertIn("https://", str(caught.exception))

    def test_an_empty_fallback_leaves_the_primary_alone(self):
        database = self._configure(
            {"ENAID_API_URL": "https://relay.example.test", db.RELAY_FALLBACK_ENV: " "}
        )
        self.assertEqual(database.backend.fallback_urls, [])


if __name__ == "__main__":
    unittest.main()
