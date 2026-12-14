"""Regression tests for quiet speech, shared gain and untouched reference files."""
import sys
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from recording import OutputGain, Recording
import speech_benchmark as bench


class VoiceLevelTests(unittest.TestCase):
    def test_speech_is_preserved_when_music_is_louder(self):
        # Reverse only the simulated near-end voice to separate the
        # independent speech from common music and nonlinear artifacts.
        rng = np.random.default_rng(1268)
        tx = bench.playback(rng)
        far = bench.room(tx, rng, 205)
        near = bench.near_voice(rng) * 34
        section = slice(2*48000, 4*48000)
        near[:section.start] = 0
        near[section.stop:] = 0
        plus = bench.process(tx, far+near, False)[section]
        minus = bench.process(tx, far-near, False)[section]
        voice = near[section]
        response = (plus-minus)/2
        gain = (response*voice).sum(0)/(voice*voice).sum(0)
        error = np.hypot(bench.rms((plus+minus)/2), bench.rms(response-gain*voice))
        snr_improvement = bench.db(gain*bench.rms(far[section])/error)
        self.assertGreater(bench.db(gain).min(), -1.5, gain)
        self.assertGreater(snr_improvement.min(), 6, snr_improvement)

    def test_record_gain_does_not_modify_raw(self):
        with tempfile.TemporaryDirectory() as folder:
            rec = Recording(folder, "stereo", "mic1", True, False, False,
                            True, "lr", record_db=24)
            signal = np.arange(-480, 480, dtype="<i2").reshape(-1, 2)
            try:
                rec.write(0, signal.tobytes(), -96., bytes(1920))
            finally:
                rec.close()
            state = rec.snapshot()
            self.assertEqual(state["record_db"], 24)
            for key, gain in (("path", 10**1.2), ("raw_path", 1)):
                with wave.open(state[key]) as wav:
                    expected = np.rint(signal*gain).astype("<i2")
                    self.assertEqual(wav.readframes(480), expected.tobytes())
                    peak = state["main_peak" if key=="path" else "raw_peak"]
                    self.assertEqual(peak, int(np.max(abs(expected))))

    def test_linked_gain_prevents_clipping(self):
        processor = OutputGain(36)
        data = np.full((2, 480), -40.)
        data[0, 255] = -32768.
        data[1] = data[0] * -.25
        limited = processor(data)
        self.assertLessEqual(abs(limited).max(), 26000.001)
        np.testing.assert_allclose(limited[1], -.25*limited[0])
        self.assertTrue(np.isfinite(limited).all())

    def test_summary_uses_actual_file_including_gaps_and_quiet_end(self):
        with tempfile.TemporaryDirectory() as folder:
            rec = Recording(folder, "stereo", "mic1", True, False, False,
                            True, "lr", record_db=36)
            data = np.tile(np.array([350, -370], dtype="<i2"), (480, 1))
            try:
                rec.write(0, data.tobytes(), -96., bytes(1920))
                rec.write(2, bytes(1920), -96., bytes(1920))
            finally:
                rec.close()
            state = rec.snapshot()
            self.assertEqual(state["level"], -96.)
            self.assertEqual(state["lost"], 1)
            with wave.open(state["path"]) as wav:
                track = np.frombuffer(wav.readframes(1440), dtype="<i2").astype(float)
            self.assertAlmostEqual(state["file_level"], 10*np.log10(np.mean(track**2)/32768**2))
            self.assertEqual(state["main_peak"], max(abs(track)))
            self.assertEqual(state["raw_peak"], 370)

    def test_gain_exclusions(self):
        for mode, aec, agc in (("voice", True, True), ("stereo", False, False),
                               ("triple", False, False)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                rec = Recording(folder, mode, "mic1", aec, False, agc,
                                True, "lr", record_db=24)
                rec.close()
                self.assertEqual(rec.snapshot()["record_db"], 0)


if __name__ == "__main__":
    unittest.main()
