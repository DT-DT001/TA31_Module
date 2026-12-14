"""Playback comparisons from synthetic recording metadata. No GUI or hardware."""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from recording import monitor_gain


class MonitorGainTests(unittest.TestCase):
    def test_automatic_preserves_nominal_difference_even_when_peak_limited(self):
        for db in (12, 18, 24, 30, 36):
            for peak in (0, 1, 1024, 4096, 16384, 32768):
                with self.subTest(record_db=db, raw_peak=peak):
                    rec = dict(record_db=db, raw_path="raw.wav", raw_peak=peak, main_peak=26000)
                    main = monitor_gain(rec, False, "auto")
                    raw = monitor_gain(rec, True, "auto")
                    self.assertAlmostEqual(20 * math.log10(raw / main), db)
                    self.assertGreaterEqual(main, 1 / 64)
                    self.assertLessEqual(main, 1)
                    self.assertGreaterEqual(raw, 1)
                    self.assertLessEqual(raw * peak, max(16384, peak) + 1e-8)
                    if peak * 10 ** (db / 20) <= 16384:
                        self.assertEqual(main, 1)
                    elif peak < 16384:
                        self.assertAlmostEqual(raw * peak, 16384)
                    else:
                        self.assertEqual(raw, 1)

    def test_auto_no_pair_or_no_fixed_gain(self):
        for rec in (dict(record_db=36, raw_path="", raw_peak=32768),
                    dict(record_db=0, raw_path="raw.wav", raw_peak=2048)):
            with self.subTest(rec=rec):
                self.assertEqual(monitor_gain(rec, False, "auto"), 1)
                self.assertEqual(monitor_gain(rec, True, "auto"), 1)

    def test_manual_boosts_remain_independent(self):
        rec = dict(record_db=24, raw_path="raw.wav", raw_peak=8192, main_peak=4096)
        self.assertEqual(monitor_gain(rec, True, 0), 1)
        self.assertEqual(monitor_gain(rec, False, 0), 1)
        self.assertEqual(monitor_gain(rec, True, 36), 2)
        self.assertEqual(monitor_gain(rec, False, 36), 4)
        self.assertAlmostEqual(monitor_gain(rec, False, 12), 10 ** .6)
        self.assertEqual(monitor_gain(dict(raw_peak=0), True, 24), 1)


if __name__ == "__main__":
    unittest.main()
