"""Full-duplex desktop AEC. Generated samples only, no serial or sound device."""
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from echo import DEFAULT_LAG, HOP, DelayTracker, StereoAEC
from recording import Recording
from saved_pair import inspect_pair

if __package__:
    from .test_echo import scene, reduction, RATE
else:
    from test_echo import scene, reduction, RATE


class FullDuplexTests(unittest.TestCase):
    def test_block_slip_realigns_in_both_directions(self):
        tx, mic = scene("independent", seconds=3)
        for shift in (-240, 480):
            with self.subTest(shift=shift):
                aec = StereoAEC("stereo", "mic1", False, False)
                shifted = mic.copy()
                shifted[RATE:2*RATE+RATE//2] = mic[RATE-shift:2*RATE+RATE//2-shift]
                raw = np.rint(shifted).astype("<i2")
                output = bytearray()
                for i in range(0, RATE*2+RATE//2, HOP):
                    packet = raw[i:i+HOP].tobytes()
                    clean, original, _ = aec.process(packet, tx[i:i+HOP].tobytes())
                    self.assertEqual(original, packet)
                    output.extend(clean)
                self.assertTrue(aec.tracker.measured)
                self.assertLessEqual(abs(aec.tracker.lag - (1489+shift)), 25)
                out = np.frombuffer(output, "<i2").reshape(-1, 2).astype(float)
                window = slice(2*RATE, 2*RATE+RATE//2)
                cut = reduction(out[window], shifted[window])
                self.assertGreater(cut.min(), 17, cut)
                aec.reset()
                self.assertEqual(aec.tracker.lag, DEFAULT_LAG)
                self.assertFalse(aec.tracker.measured)
                self.assertIsNone(aec.tracker.candidate)

    def test_no_false_lock_for_unrelated_speech_or_steady_tone(self):
        rng = np.random.default_rng(619)
        for tone in (False, True):
            tracker = DelayTracker(1)
            for i in range(160):
                t = np.arange(HOP) + i*HOP
                speaker = 7500*np.sin(t*np.pi/24) if tone else rng.normal(0, 3000, HOP)
                mic = 75*np.sin(t*np.pi/24+.4) if tone else rng.normal(0, 40, HOP)
                self.assertFalse(tracker.push(mic[None, :], np.stack((speaker, -speaker))))
            self.assertEqual(tracker.lag, DEFAULT_LAG)

    def test_levels_and_history_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            for mode in ("voice", "stereo"):
                for level in ("voice", "balanced", "music"):
                    with self.subTest(mode=mode, level=level):
                        rec = Recording(folder, mode, "mic2", True, False, False, True, "lr",
                                        headset=True, record_db=36, nlp=level)
                        try:
                            self.assertEqual(rec._echo.nlp, level)
                            block = np.arange(-480, 480, dtype="<i2").tobytes()
                            rec.write(0, block, -96, bytes(1920))
                        finally:
                            rec.close()
                        summary = rec.snapshot()
                        suffix = "_aec-lr" + ("" if level == "voice" else "_" + level)
                        self.assertIn(suffix+"_gain36", summary["path"])
                        self.assertEqual(inspect_pair(summary["raw_path"])["path"], summary["path"])
            with self.assertRaises(ValueError):
                Recording(folder, "voice", "mic1", True, False, False, True, "lr", nlp="invalid")

    def test_music_suppression_is_ordered_and_raw_unchanged(self):
        tx, mic = scene("music", seconds=1)
        data = np.rint(mic).astype("<i2")
        totals = []
        for level in ("voice", "balanced", "music"):
            aec = StereoAEC("stereo", "mic1", False, False)
            aec.nlp = level
            blocks = []
            for i in range(0, len(data), HOP):
                packet = data[i:i+HOP].tobytes()
                clean, raw, _ = aec.process(packet, tx[i:i+HOP].tobytes())
                self.assertEqual(raw, packet)
                blocks.append(clean)
            samples = np.frombuffer(b"".join(blocks[50:]), "<i2").astype(float)
            totals.append(np.mean(samples**2))
        self.assertGreater(totals[0], totals[1])
        self.assertGreater(totals[1], totals[2])

    def test_no_reference_and_no_processing_same_mic_for_all_levels(self):
        block = np.arange(-480, 480, dtype="<i2").tobytes()
        for level in ("voice", "balanced", "music"):
            aec = StereoAEC("stereo", "mic1", False, False)
            aec.nlp = level
            for _ in range(16):
                clean, original, state = aec.process(block, bytes(1920))
                self.assertEqual((clean, original), (block, block))
                self.assertIn("等待", state)


if __name__ == "__main__":
    unittest.main()
