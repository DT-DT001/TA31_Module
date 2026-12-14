"""Offline dual-reference regression. All playback and microphone data are synthetic."""
import math
import struct
import sys
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from echo import StereoAEC
from link import Link, PlaybackHistory, messages


RATE = 48000
HOP = 480


def spans(first, second):
    return struct.pack("<IBBIBB", *first, *second)


def scene(kind="independent", seconds=2):
    """Two speakers, two mics, four acoustic paths with a common ~31 ms TX lead."""
    n = RATE * seconds
    rng = np.random.default_rng(1848)

    def source():
        return np.rint(np.convolve(rng.normal(0, 3000, n), [.2, .6, .2], "same"))

    def tune(notes, period):
        beat = np.arange(n) / (RATE*period)
        freq = np.take(notes, beat.astype(int) % len(notes))
        phase = np.cumsum(freq) * (2*np.pi/RATE)
        envelope = np.sin(np.pi * (beat % 1))**.75
        return np.rint(7000*envelope*(.65*np.sin(phase) + .25*np.sin(2*phase) + .15*np.sin(3*phase)))

    if kind == "music":
        left = tune([270, 320, 420, 380, 315, 240], .20)
        right = tune([430, 670, 555, 730], .16)
    else:
        left, right = source(), source()
    if kind == "opposite":
        right = -left
    elif kind == "mono":
        right = left
    elif kind == "left":
        right.fill(0)
    elif kind == "right":
        left.fill(0)
    playback = np.column_stack((left, right))
    # Change the analog playback level without altering the sent PCM.
    volume = np.ones(n)
    if kind == "volume":
        volume[n//2:3*n//4] = .35
        volume[3*n//4:] = 1.5
    audible = playback * volume[:, None]
    mics = rng.normal(0, 5 if kind == "music" else 2, playback.shape)
    if kind == "music":
        audible *= .1  # Faint, changing notes near the ambient noise floor.
    for delay, matrix in (
        (1489, [[.09, .04], [.03, -.08]]),
        (1511, [[.03, -.04], [-.04, .01]]),
        (2069, [[.017, .01], [.004, -.012]]),
        (2680, [[-.007, .009], [.011, .006]]),
    ):
        mics[delay:] += np.einsum("ij,kj->ki", matrix, audible[:-delay])
    return playback.astype("<i2"), mics


def process(playback, mics, mode="stereo"):
    """Reconstruct the actual TDM reference from 4096-byte writes, then run AEC."""
    pcm = playback.tobytes()
    inputs = np.rint(mics).astype("<i2").tobytes()
    history = PlaybackHistory()
    processor = StereoAEC(mode, "mic1", False, False)
    sent = 0
    clean, raw = bytearray(), bytearray()
    for start in range(0, len(pcm), 4*HOP):
        while sent < start + 4*HOP:
            history.append(7, sent, pcm[sent:sent+4096])
            sent += 4096
        meta = spans((start, 7, 240), (start+960, 7, 240))
        ref, _ = history.reference(meta)
        block, original, _ = processor.process(inputs[start:start+4*HOP], ref)
        clean.extend(block)
        raw.extend(original)
    channels = 2 if mode == "stereo" else 1
    return tuple(np.frombuffer(data, "<i2").reshape(-1, channels).astype(float)
                 for data in (clean, raw))


def reduction(clean, raw):
    # A small floor keeps the result finite when even the last PCM bit is attenuated.
    return 10*np.log10(np.mean(raw**2, axis=0) / (np.mean(clean**2, axis=0) + 1e-6))


class EchoTests(unittest.TestCase):
    def test_both_echo_paths_and_channel_extremes(self):
        for kind in ("independent", "opposite", "left", "right", "mono", "music"):
            with self.subTest(kind=kind):
                playback, mics = scene(kind, seconds=1)
                clean, raw = process(playback, mics)
                np.testing.assert_array_equal(raw, np.rint(mics))
                # Judge each microphone separately after a half-second of adaptation.
                gain = reduction(clean[RATE//2:], raw[RATE//2:])
                self.assertGreater(gain.min(), 8 if kind == "music" else 18, gain)

    def test_voice_output_tracks_unreported_volume_steps(self):
        playback, mics = scene("volume")
        clean, raw = process(playback, mics, mode="voice")
        self.assertEqual(clean.shape, (32000, 1))
        self.assertEqual(clean.shape, raw.shape)
        for start in (16000, 24000):
            # After 200 ms, require at least a 4x RMS reduction at either volume.
            window = slice(start+3200, start+8000)
            self.assertGreater(reduction(clean[window], raw[window])[0], 12)

    def test_double_talk_preserves_independent_near_end(self):
        playback, room = scene()
        # A near-end source can be considerably quieter than either speaker.
        near = np.random.default_rng(2026).normal(size=(RATE//2, 2))
        talk = slice(RATE, RATE+len(near))
        for rms in (80, 175, 550):
            with self.subTest(rms=rms):
                mics = room.copy()
                speaker = rms*near
                mics[talk] += speaker
                clean, raw = process(playback, mics)
                # Reject an apparent echo reduction achieved by muting both sources.
                projection = np.sum(clean[talk]*speaker, axis=0) / np.sum(speaker*speaker, axis=0)
                self.assertGreater(projection.min(), .70, projection)
                self.assertLess(projection.max(), 1.10, projection)
                self.assertLess(np.mean((clean[talk]-speaker)**2), .35*np.mean((raw[talk]-speaker)**2))
                self.assertGreater(reduction(clean[-12000:], raw[-12000:]).min(), 15)

    def test_reset_and_no_playback_leave_mic_unchanged(self):
        aec = StereoAEC("stereo", "mix", False, False)
        block = np.arange(-480, 480, dtype="<i2").tobytes()
        for _ in range(25):
            aec.process(block, block)
        aec.reset()
        clean, raw, _ = aec.process(block, bytes(1920))
        self.assertEqual((clean, raw), (block, block))


class ReferenceTests(unittest.TestCase):
    def test_cross_block_tag_change_and_partial_silence(self):
        history = PlaybackHistory()
        first = np.arange(-2048, 2048, dtype="<i2").tobytes()
        last = struct.pack("<hh", -32768, 678) * 43
        history.append(255, 0, first[:4096])
        history.append(255, 4096, first[4096:])
        history.append(0, 0, last)
        ref, db = history.reference(spans((4012, 255, 240), (0, 0, 43)))
        self.assertEqual(ref, first[4012:4972] + last + bytes(960-len(last)))
        power = np.mean(np.frombuffer(ref, "<i2").astype(float)**2)
        self.assertAlmostEqual(db, 10*math.log10(power/32768**2))
        ref, db = history.reference(spans((0, 5, 0), (4096, 6, 0)))
        self.assertEqual(ref, bytes(1920))
        self.assertAlmostEqual(db, -96., places=2)

    def test_reject_missing_misaligned_or_invalid_spans(self):
        history = PlaybackHistory()
        history.append(4, 0, bytes(4096))
        for first in ((4056, 4, 240), (0, 7, 1), (3, 4, 1), (0, 4, 241)):
            with self.subTest(first=first), self.assertRaises(ValueError):
                history.reference(spans(first, (0, 0, 0)))

    def test_mode_four_link_rebuilds_reference_before_recording(self):
        ctrl = Link()
        ctrl._state.update(connected=True, input_ready=True)
        with patch("link.Recording") as writer:
            ctrl.start_record("memory", mode="voice", aec=True, ref="lr")
            self.addCleanup(ctrl.stop_record)
            self.assertEqual(ctrl._rec_args, bytes((4, 0, 0)))
            left_only = struct.pack("<hh", 16384, 0) * 240
            ctrl._history.append(8, 0, left_only)
            mic = bytes(1920)
            data = mic + spans((0, 8, 240), (0, 8, 0))
            body = struct.pack("<HBBIIh", len(data), 4, 0, ctrl._rec_id, 0, -960) + data
            packet = bytearray(b"PCM2" + body + struct.pack("<I", zlib.crc32(body)) + b"\n")
            for msg in messages(packet):
                ctrl._capture(*msg)
            writer.return_value.write.assert_called_once()
            seq, recorded, db, ref = writer.return_value.write.call_args.args
            self.assertEqual((seq, recorded, ref), (0, mic, left_only + bytes(960)))
            self.assertAlmostEqual(db, -12.0412, places=4)


if __name__ == "__main__":
    unittest.main()
