"""Adaptive sync cadence: 8s active, 30s after a minute, 60s after five."""

import unittest

from main import (
    DEEP_IDLE_AFTER_SECONDS,
    DEEP_IDLE_SYNC_SECONDS,
    IDLE_AFTER_SECONDS,
    IDLE_SYNC_SECONDS,
    SYNC_SECONDS,
    sync_delay,
)


class SyncDelayTests(unittest.TestCase):
    def test_active_clients_poll_every_eight_seconds(self):
        self.assertEqual(SYNC_SECONDS, 8)
        self.assertEqual(sync_delay(0), 8)
        self.assertEqual(sync_delay(IDLE_AFTER_SECONDS - 0.01), 8)

    def test_one_idle_minute_backs_off_to_thirty_seconds(self):
        self.assertEqual(IDLE_SYNC_SECONDS, 30)
        self.assertEqual(sync_delay(IDLE_AFTER_SECONDS), 30)
        self.assertEqual(sync_delay(DEEP_IDLE_AFTER_SECONDS - 0.01), 30)

    def test_five_idle_minutes_slow_to_a_minute(self):
        self.assertEqual(DEEP_IDLE_SYNC_SECONDS, 60)
        self.assertEqual(sync_delay(DEEP_IDLE_AFTER_SECONDS), 60)
        self.assertEqual(sync_delay(3600), 60)

    def test_activity_restores_the_fast_cadence_immediately(self):
        self.assertEqual(sync_delay(DEEP_IDLE_AFTER_SECONDS + 1), 60)
        self.assertEqual(sync_delay(0), 8)


if __name__ == "__main__":
    unittest.main()
