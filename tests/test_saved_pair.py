"""Exercise saved-pair selection exclusively on temporary synthetic recordings."""

import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from recording import Recording
from saved_pair import inspect_pair


def write_wav(path, data, channels=1, rate=16000, width=2):
    with wave.open(str(path), "wb") as track:
        track.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        track.writeframes(data)


class SavedPairTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve() / "配对录音"
        self.folder.mkdir()
        self.prefix = "20261214_094803_012345_"
        self.main, self.raw = self.paths("voice_mix")

    def paths(self, name):
        return tuple(self.folder / (self.prefix + name + suffix)
                     for suffix in (".wav", "_raw.wav"))

    def test_actual_voice_writer_and_either_selection(self):
        for gain in (0, 12, 18, 24, 30, 36):
            with self.subTest(gain=gain):
                rec = Recording(self.folder, "voice", "mic2", True, True, False, True,
                                "pa", record_db=gain)
                self.addCleanup(rec.close)
                rec.write(0, struct.pack("<hh", 125, -32768) * 160, -96)
                rec.close()
                state = rec.snapshot()
                expected = {key: state[key] for key in
                            ("path", "raw_path", "record_db", "main_peak", "raw_peak", "seconds")}
                self.assertEqual(inspect_pair(state["path"]), expected)
                self.assertEqual(inspect_pair(state["raw_path"]), expected)

    def test_stereo_suffix_and_peaks_across_chunks(self):
        name = "stereo_aec-lr_music_ns_agc_gain24"
        main, raw = self.paths(name + "_12")
        write_wav(main, bytes(65536 * 4) + struct.pack("<hh", 21, -32768), 2, 48000)
        write_wav(raw, struct.pack("<hh", 32767, -12) + bytes(65536 * 4), 2, 48000)
        original = (main.read_bytes(), raw.read_bytes())
        self.assertEqual(inspect_pair(raw), dict(path=str(main), raw_path=str(raw),
                         record_db=24, main_peak=32768, raw_peak=32767, seconds=65537 / 48000))
        self.assertEqual((main.read_bytes(), raw.read_bytes()), original)
        other, _ = self.paths(name)
        write_wav(other, original[0][44:], 2, 48000)
        with self.assertRaisesRegex(OSError, "未找到"):
            inspect_pair(other)

    def test_without_gain_and_silent(self):
        for name in ("voice_mix", "voice_mic1_aec-mix_agc", "voice_mix_aec-lr_music_ns_1"):
            main, raw = self.paths(name)
            for path in (main, raw):
                write_wav(path, bytes(320))
            result = inspect_pair(main)
            self.assertEqual((result["record_db"], result["main_peak"], result["raw_peak"]),
                             (0, 0, 0))

    def test_invalid_names(self):
        for name in ("triple", "voice", "voice_mic3", "stereo_aec-pa", "voice_mix_gain42",
                     "voice_mix_agc_gain12", "voice_mix_0", "voice_mix_extra", "voice_mix_raw_raw"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "录音"):
                inspect_pair(self.paths(name)[0])
        with self.assertRaisesRegex(ValueError, "日期"):
            inspect_pair(self.folder / "20260230_120000_012345_voice_mix.wav")

    def test_mismatched_and_unsupported_formats(self):
        write_wav(self.main, bytes(320))
        for options in ({"channels": 2}, {"rate": 48000}, {"width": 1}, {"width": 4}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "PCM16"):
                write_wav(self.raw, bytes(320), **options)
                inspect_pair(self.raw)
        write_wav(self.raw, bytes(318))
        with self.assertRaisesRegex(ValueError, "帧数"):
            inspect_pair(self.raw)
        for path in self.paths("stereo_aec-lr"):
            write_wav(path, bytes(320))
        with self.assertRaisesRegex(ValueError, "PCM16"):
            inspect_pair(path)

    def test_duration_limits_before_reading(self):
        for frames in (0, 16000 * 1200 + 1):
            for path in (self.main, self.raw):
                write_wav(path, b"")
                # Declare the duration without allocating 20 minutes of PCM.
                header = bytearray(path.read_bytes())
                struct.pack_into("<I", header, 4, 36 + frames * 2)
                struct.pack_into("<I", header, 40, frames * 2)
                path.write_bytes(header)
            with self.assertRaisesRegex(ValueError, "20 分钟"):
                inspect_pair(self.main)

    def test_missing_or_corrupt_track(self):
        write_wav(self.raw, bytes(320))
        with self.assertRaisesRegex(OSError, "未找到"):
            inspect_pair(self.raw)
        for data in (b"", b"bad header", self.raw.read_bytes()[:-2]):
            self.main.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "损坏|不完整"):
                inspect_pair(self.main)


if __name__ == "__main__":
    unittest.main()
