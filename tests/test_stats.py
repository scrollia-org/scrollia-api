"""Reads are stored and queried by UTC day, whatever the server's time zone."""
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import stats


class UtcDayTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patch in (mock.patch.object(stats, "STATS_PATH", Path(folder.name) / "stats.db"),
                      mock.patch.object(stats, "_ready", False)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_todays_reads_count_on_either_side_of_utc(self):
        self.addCleanup(time.tzset)
        # One of these zones is always on a different calendar day than UTC.
        for zone in ("Etc/GMT-14", "Etc/GMT+12"):
            with self.subTest(zone=zone), mock.patch.dict(os.environ, TZ=zone):
                time.tzset()
                stats.record_read(10)
                self.assertIn(10, stats.reads_since(1))

    def test_yesterday_is_outside_a_one_day_window(self):
        self.addCleanup(time.tzset)
        now = datetime(2026, 1, 2, 1, tzinfo=timezone.utc)
        clock = mock.Mock(wraps=datetime)
        clock.now.side_effect = lambda tz=None: now.astimezone(tz)
        with mock.patch.dict(os.environ, TZ="America/Bogota"), mock.patch.object(stats, "datetime", clock):
            time.tzset()
            stats.record_read(10)
            now = datetime(2026, 1, 3, 1, tzinfo=timezone.utc)
            self.assertEqual(stats.reads_since(1), {})
            self.assertEqual(stats.reads_since(2), {10: 1})


if __name__ == "__main__":
    unittest.main()
