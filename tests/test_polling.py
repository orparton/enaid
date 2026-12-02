"""Adaptive sync cadence: 10s while active, 30s after two idle minutes."""

import unittest

from main import IDLE_AFTER_SECONDS, IDLE_SYNC_SECONDS, SYNC_SECONDS, sync_delay


class SyncDelayTests(unittest.TestCase):
    def test_default_cadence_is_ten_seconds(self):
        self.assertEqual(SYNC_SECONDS, 10)
        self.assertEqual(sync_delay(0), 10)
        self.assertEqual(sync_delay(IDLE_AFTER_SECONDS - 0.01), 10)

    def test_two_idle_minutes_back_off_to_thirty_seconds(self):
        self.assertEqual(IDLE_SYNC_SECONDS, 30)
        self.assertEqual(sync_delay(IDLE_AFTER_SECONDS), 30)
        self.assertEqual(sync_delay(3600), 30)

    def test_activity_restores_the_fast_cadence(self):
        self.assertEqual(sync_delay(IDLE_AFTER_SECONDS + 1), 30)
        self.assertEqual(sync_delay(0), 10)


if __name__ == "__main__":
    unittest.main()
