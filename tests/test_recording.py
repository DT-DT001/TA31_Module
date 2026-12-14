"""Exercise the audio file writer with in-memory PCM packets and temporary files."""
import struct
import sys
import tempfile
import unittest
import wave
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import recording


class RecordingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "录音"

    def start(self, mode="voice", compare=True, ref="pa", aec=True):
        rec = recording.Recording(self.folder, mode, "mic1", aec, True, True, compare, ref)
        self.addCleanup(rec.close)
        return rec

    def assert_wav(self, path, channels, rate, pcm):
        self.assertTrue(Path(path).is_absolute())
        with wave.open(path, "rb") as f:
            self.assertEqual(f.getnchannels(), channels)
            self.assertEqual(f.getsampwidth(), 2)
            self.assertEqual(f.getframerate(), rate)
            self.assertEqual(f.getnframes(), len(pcm) // (2 * channels))
            self.assertEqual(f.readframes(f.getnframes()), pcm)

    def test_voice_pair_timing_and_disconnect(self):
        rec = self.start()
        state = rec.snapshot()
        self.assertEqual(set(state), set(recording.idle_snapshot()))
        self.assertTrue(state["active"])
        self.assertFalse(recording.idle_snapshot()["active"])
        # Drop packet zero and packet two, then resend packet three and a stale packet.
        rec.write(1, struct.pack("<hh", 123, -456) * 160, -70.0)
        rec.write(3, struct.pack("<hh", -16384, 32767) * 160, -31.5)
        rec.write(3, bytes(640), -96)
        rec.write(2, bytes(640), -96)
        rec.close("设备已断开")
        rec.close()
        self.assertEqual(state["seconds"], 0)
        done = rec.snapshot()
        self.assertFalse(done["active"])
        self.assertEqual(done["error"], "设备已断开")
        self.assertEqual(done["seconds"], 0.04)
        self.assertEqual(done["lost"], 2)
        self.assertEqual(done["peak"], 32767)  # shared peak includes the saved raw track
        self.assertEqual(done["ref_level"], -31.5)
        self.assertAlmostEqual(done["level"], -6.0206, places=4)
        for key, first, second in (("path", 123, -16384), ("raw_path", -456, 32767)):
            expected = b"".join(struct.pack("<h", x) * 160 for x in (0, first, 0, second))
            self.assert_wav(done[key], 1, 16000, expected)

    def test_voice_without_comparison(self):
        rec = self.start(compare=False)
        rec.write(0, struct.pack("<hh", 0, -32768) * 160, -85)
        rec.close()
        done = rec.snapshot()
        self.assertEqual(done["level"], -96.0)
        self.assertEqual(done["peak"], 0)  # unsaved comparison data should not limit gain
        self.assertEqual(done["raw_path"], "")
        self.assertEqual(done["error"], "")
        self.assert_wav(done["path"], 1, 16000, bytes(320))
        self.assertEqual(len(list(self.folder.iterdir())), 1)

    def test_raw_formats_and_mic_rms(self):
        # Alternating half-scale and zero gives -9.03 dBFS RMS on the louder mic.
        for mode, rate, channels, pair in (
            ("stereo", 48000, 2, (16384, 3, 0, 3)),
            ("triple", 16000, 3, (3, -16384, 32767, 3, 0, -32768)),
        ):
            with self.subTest(mode=mode):
                rec = self.start(mode)
                data = struct.pack(f"<{len(pair)}h", *pair) * (rate // 200)
                rec.write(0, data, -23)
                rec.write(2, data, -23)
                rec.close()
                done = rec.snapshot()
                self.assertEqual(done["lost"], 1)
                self.assertAlmostEqual(done["level"], -9.0309, places=4)
                self.assertEqual(done["raw_path"], "")
                self.assert_wav(done["path"], channels, rate, data + bytes(len(data)) + data)

    def test_dual_reference_output_and_recovery(self):
        mics = struct.pack("<hh", -7, 900) * 480
        ref = struct.pack("<hh", 777, -777) * 480
        for mode, rate, channels, clean, raw in (
            ("stereo", 48000, 2, struct.pack("<hh", 8, -16384) * 480, struct.pack("<hh", -32768, 1) * 480),
            ("voice", 16000, 1, struct.pack("<h", -16384) * 160, struct.pack("<h", -32768) * 160),
        ):
            echo = Mock()
            processor = echo.StereoAEC.return_value
            processor.process.side_effect = [(clean, raw, "适应中"), (clean, raw, "参考静音")]
            with self.subTest(mode=mode), patch.dict(sys.modules, echo=echo):
                rec = self.start(mode, ref="lr")
                echo.StereoAEC.assert_called_once_with(mode, "mic1", True, True)
                self.assertEqual(rec.snapshot()["aec_state"], "")
                rec.write(0, mics, -12.3, reference=ref)
                self.assertEqual(rec.snapshot()["aec_state"], "适应中")
                rec.write(0, mics, -12.3, ref)  # Retransmission must not train the filter.
                rec.write(2, mics, -96, bytes(1920))
                self.assertEqual(processor.method_calls, [
                    call.process(mics, ref), call.reset(), call.process(mics, bytes(1920))
                ])
                rec.close()
                done = rec.snapshot()
                self.assertEqual(done["seconds"], .03)
                self.assertEqual(done["lost"], 1)
                self.assertEqual(done["peak"], 32768)
                self.assertAlmostEqual(done["level"], -6.0206, places=4)
                self.assertEqual(done["ref_level"], -96)
                self.assertEqual(done["aec_state"], "参考静音")
                for key, audio in (("path", clean), ("raw_path", raw)):
                    self.assertIn("_aec-lr", Path(done[key]).name)
                    self.assert_wav(done[key], channels, rate, audio + bytes(len(audio)) + audio)

    def test_dual_reference_validates_packets_and_limits_only_saved_audio(self):
        echo = Mock()
        processor = echo.StereoAEC.return_value
        mics = struct.pack("<hh", 4, 12) * 480
        ref = bytes(1920)
        with patch.dict(sys.modules, echo=echo):
            rec = self.start("stereo", compare=False, ref="lr")
            for data, reference in ((mics, None), (mics, ref[1:]), (mics[:-1], ref)):
                with self.assertRaises(ValueError):
                    rec.write(2, data, -96, reference)
            processor.reset.assert_not_called()
            processor.process.assert_not_called()
            processor.process.return_value = (mics, struct.pack("<h", -32768) * 960, "就绪")
            rec.write(0, mics, -60, ref)
            processor.process.return_value = (bytes(320), bytes(320), "长度错误")
            with self.assertRaises(ValueError):
                rec.write(1, mics, -96, ref)
            rec.close()
            done = rec.snapshot()
            self.assertEqual(done["peak"], 12)
            self.assertEqual(done["raw_path"], "")
            self.assertEqual(done["aec_state"], "就绪")
            self.assertEqual(done["ref_level"], -60)
            self.assert_wav(done["path"], 2, 48000, mics)

    def test_non_aec_and_diagnostic_formats_do_not_require_host_processor(self):
        with patch.dict(sys.modules, echo=None):
            for mode, aec, size in (("voice", False, 640), ("stereo", False, 1920), ("triple", True, 960)):
                with self.subTest(mode=mode):
                    rec = self.start(mode, ref="lr", aec=aec)
                    rec.write(0, bytes(size), -96)
                    rec.close()
                    done = rec.snapshot()
                    self.assertEqual(done["aec_state"], "")
                    self.assertNotIn("_aec-lr", Path(done["path"]).name)
                    self.assertEqual(bool(done["raw_path"]), mode == "voice")
            with self.assertRaisesRegex(ValueError, "双参考"):
                self.start("voice", ref="lr")

    def test_bad_packet_does_not_change_timeline(self):
        rec = self.start("stereo")
        data = bytes(1920)
        rec.write(0, data, -10)
        for seq, payload in ((1, data[:-1]), (1, data * 2), (-1, data), (0xffffffff, data)):
            with self.assertRaises(ValueError):
                rec.write(seq, payload, -10)
        with patch.object(recording, "MAX_DATA", len(data)):
            with self.assertRaises(ValueError):
                rec.write(1, data, -10)
        rec.close()
        self.assert_wav(rec.snapshot()["path"], 2, 48000, data)
        with self.assertRaises(ValueError):
            rec.write(1, data, -10)

    def test_existing_names_are_untouched_on_cancel(self):
        with patch.object(recording, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 14)
            rec = self.start()
            main = Path(rec.snapshot()["path"])
            raw = Path(rec.snapshot()["raw_path"])
            rec.close()
            self.assertEqual(list(self.folder.iterdir()), [])
            raw.write_bytes(b"existing comparison")
            rec = self.start()
            self.assertNotEqual(Path(rec.snapshot()["path"]), main)
            rec.close()
            main.write_bytes(b"existing recording")
            self.start().close()
            self.assertEqual(raw.read_bytes(), b"existing comparison")
            self.assertEqual(main.read_bytes(), b"existing recording")
            self.assertEqual(set(self.folder.iterdir()), {main, raw})

    def test_partial_creation_and_write_failure(self):
        with self.assertRaises(ValueError):
            self.start("unsupported")
        with patch.object(recording.wave, "open", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.start()
        self.assertEqual(list(self.folder.iterdir()), [])
        rec = self.start()
        rec.write(0, bytes(640), -96)
        with patch.object(wave.Wave_write, "writeframesraw", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                rec.write(1, bytes(640), -96)
        done = rec.snapshot()
        self.assertFalse(done["active"])
        self.assertIn("disk full", done["error"])
        self.assert_wav(done["path"], 1, 16000, bytes(320))
        self.assert_wav(done["raw_path"], 1, 16000, bytes(320))


if __name__ == "__main__":
    unittest.main()
