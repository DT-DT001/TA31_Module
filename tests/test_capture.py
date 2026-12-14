"""Synthetic PCM2 messages, deterministic retry timing and in-memory WAV files."""
import io
import struct
import sys
import unittest
import wave
import zlib
from pathlib import Path
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import link
import recording


def pcm(seq, mode=1, session=99, data=None):
    if data is None:
        data = struct.pack("<hh", seq + 1, -123) * 160
    body = struct.pack("<HBBIIh", len(data), mode, 0, session, seq, -316) + data
    return b"PCM2" + body + struct.pack("<I", zlib.crc32(body)) + b"\n"


def report(tag, config):
    return f"ACB1 61 0 {tag} 0 0 0 0 {config} -300 -400 -500 0 1\n".encode()


class MessageTests(unittest.TestCase):
    def test_fragmentation_and_embedded_markers(self):
        line = report(32, 100)
        stream = line
        expected = [line.rstrip()]
        for mode, size in ((1, 640), (2, 1920), (3, 960)):
            data = (b"\nPCM2\nREG 07 FF 0\n" + line + bytes(range(256))) * 7
            stream += pcm(24, mode, data=data[:size])
            expected.append((99, mode, 24, -31.6, data[:size]))
        stream += b"REG 07 B0 0\nPCM"
        expected.append(b"REG 07 B0 0")
        for step in (1, 7, 18, 255, len(stream)):
            with self.subTest(step=step):
                buf, decoded = bytearray(), []
                for start in range(0, len(stream), step):
                    buf.extend(stream[start:start + step])
                    decoded.extend(link.messages(buf))
                self.assertEqual(decoded, expected)
                self.assertEqual(buf, b"PCM")

    def test_corrupt_frame_cannot_create_a_report(self):
        bad = bytearray(pcm(0, data=(b"\nREG 07 FF 0\n" + report(8, 9)).ljust(640, b"\0")))
        bad[-2] ^= 1
        decoded = list(link.messages(bad + b"REG 07 B0 0\n" + pcm(1)))
        reports = [m for m in decoded if isinstance(m, bytes) and m.startswith((b"REG ", b"ACB1 "))]
        self.assertEqual(reports, [b"REG 07 B0 0"])
        self.assertEqual([m[2] for m in decoded if isinstance(m, tuple)], [1])

    def test_recover_bad_mode_length_crc_and_truncation(self):
        for bad in (pcm(0, mode=9), pcm(0, data=b"bad"), pcm(0)[:-6] + b"oops!\n",
                    pcm(0)[:-30], pcm(0)[:-1], b"garbled boot bytes"):
            with self.subTest(size=len(bad)):
                buf = bytearray(bad + pcm(1) + pcm(2))
                seqs = [m[2] for m in link.messages(buf) if isinstance(m, tuple)]
                self.assertEqual(seqs, [1, 2])
                self.assertFalse(buf)


class MemoryFile(io.BytesIO):
    """Capture the finalized RIFF header on close. os.fstat is stubbed."""
    def fileno(self):
        return -1

    def close(self):
        if not self.closed:
            self.saved = self.getvalue()
        super().close()


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.ctrl = link.Link()
        self.ctrl._state.update(connected=True, input_ready=True)
        # Use the actual Recording.write/close and wave writer without touching disk.
        folder = MagicMock()
        folder.expanduser.return_value.resolve.return_value = folder
        self.files = [MemoryFile(), MemoryFile()]
        folder.__truediv__.return_value.open.side_effect = iter(self.files)
        self.enterContext(patch.object(recording, "Path", return_value=folder))
        self.enterContext(patch.object(recording, "os"))
        self.enterContext(patch.object(link.secrets, "randbelow", side_effect=[98, 99]))
        self.addCleanup(self.ctrl.stop_record)

    def start(self):
        self.ctrl.start_record("memory", mic="mic2", compare=False, ref="mix", agc=True)

    def receive(self, *packets):
        for message in link.messages(bytearray(b"".join(packets))):
            if isinstance(message, tuple):
                self.ctrl._capture(*message)

    def assert_track(self, samples, index=0):
        self.assertTrue(self.files[index].closed)
        with wave.open(io.BytesIO(self.files[index].saved), "rb") as track:
            self.assertEqual(track.getnframes(), len(samples) * 160)
            expected = b"".join(struct.pack("<h", value) * 160 for value in samples)
            self.assertEqual(track.readframes(track.getnframes()), expected)

    def test_retries_are_bounded_and_repaired_frames_are_reordered(self):
        self.start()
        self.receive(pcm(1), pcm(4), pcm(6))

        def requests(*seqs):
            return b"".join(link.packet("N", offset=99, data=struct.pack("<I", n)) for n in seqs)

        self.assertEqual(self.ctrl._retries(1.0), requests(0, 2, 3))
        self.assertEqual(self.ctrl._retries(1.04), b"")
        self.receive(pcm(2), pcm(0), pcm(4, data=bytes(640)), pcm(1))
        self.assertEqual(self.ctrl._retries(1.05), requests(3, 5))
        self.receive(pcm(5), pcm(3))
        self.assertEqual(self.ctrl._retries(2.0), b"")
        self.ctrl.stop_record()
        take = self.ctrl.snapshot()["rec"]
        self.assertFalse(take["active"])
        self.assertEqual(take["lost"], 0)
        self.assertEqual(take["ref_level"], -31.6)
        self.assert_track(range(1, 8))

    def test_reorder_window_expiry_and_stop_fill_only_missing_audio(self):
        self.start()
        window = link.REORDER
        self.receive(pcm(0), *(pcm(i) for i in range(2, window + 1)))
        self.assertEqual(self.ctrl.snapshot()["rec"]["seconds"], .01)
        self.receive(pcm(window + 1), pcm(1), pcm(window + 3))
        self.assertEqual(self.ctrl.snapshot()["rec"]["lost"], 1)
        self.ctrl.stop_record()
        self.ctrl.stop_record()
        self.assertEqual(self.ctrl.snapshot()["rec"]["lost"], 2)
        self.assert_track([1, 0, *range(3, window + 3), 0, window + 4])

    def test_session_and_mode_isolation(self):
        self.start()
        with self.assertRaises(RuntimeError):
            self.start()
        self.receive(pcm(0))
        self.ctrl.stop_record()
        self.receive(pcm(1))
        self.start()
        self.receive(pcm(0, session=99), pcm(0, mode=3, session=100, data=bytes(960)))
        self.assertEqual(self.ctrl.snapshot()["rec"]["seconds"], 0)
        self.receive(pcm(0, session=100, data=struct.pack("<hh", -1234, 0) * 160))
        self.ctrl.disconnect()
        self.assert_track([1])
        self.assert_track([-1234], index=1)
        with self.assertRaises(RuntimeError):
            self.start()

    def test_recording_timeout_with_live_status_messages(self):
        # No sleeps or worker thread. Advance the simulated clock past the PCM watchdog.
        device = MagicMock(in_waiting=4096)
        clock = self.enterContext(patch.object(link, "time"))
        clock.monotonic.return_value = 100.0
        self.start()

        def replies():
            yield report(0, 0)
            yield report(1, 1)
            yield pcm(0) + pcm(2) + report(1, 1)
            clock.monotonic.return_value += 1.2
            yield report(1, 1)
            self.ctrl._quit.set()
            yield b""

        device.read.side_effect = replies()
        self.ctrl._transfer(device, "memory")
        take = self.ctrl.snapshot()["rec"]
        self.assertFalse(take["active"])
        self.assertTrue(take["error"])
        self.assertEqual(take["lost"], 1)
        self.assert_track([1, 0, 3])
        device.write.assert_has_calls([
            call(link.packet("M", offset=99, data=bytes((1, 2, 15)))),
            call(link.packet("N", offset=99, data=struct.pack("<I", 1))),
            call(link.packet("M", offset=99, data=bytes(3))),
        ])

    def test_disconnect_finalizes_pending_frames(self):
        self.start()
        device = MagicMock(in_waiting=4096)
        device.__enter__.return_value = device
        device.read.side_effect = [report(0, 0), report(1, 1), pcm(1), OSError("test unplug")]
        with patch.object(link, "open_serial", return_value=device):
            self.ctrl._run("memory")
        state = self.ctrl.snapshot()
        self.assertFalse(state["connected"])
        self.assertFalse(state["rec"]["active"])
        self.assertTrue(state["rec"]["error"])
        self.assertEqual(state["rec"]["lost"], 1)
        self.assertEqual(self.ctrl._retries(10), b"")
        self.assert_track([0, 2])


if __name__ == "__main__":
    unittest.main()
