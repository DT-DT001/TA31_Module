"""Offline tests. No serial port is opened."""
import struct
import sys
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import link


class Bridge:
    """Exercise mismatched tags, one lost packet, partial lines and register reads."""
    def __init__(self):
        self.tag = 42
        self.config = 0
        self.content = bytearray()
        self.rx = bytearray(b"boot log\n")
        self.end = 0
        self.errors = 0
        self.done = threading.Event()
        self.sent_audio = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.done.set()

    @property
    def in_waiting(self):
        return min(len(self.rx), 32)

    def read(self, n):
        if not self.rx:
            time.sleep(.002)
            size = len(self.content)
            self.rx.extend(f"ACB1 61 0 {self.tag} {size} {size} 0 {self.errors} "
                           f"{self.config} -300 -400 -500 {self.end} 1\n".encode())
        data = self.rx[:n]
        del self.rx[:n]
        return bytes(data)

    def write(self, data):
        while data:
            magic, size, op, tag, offset = struct.unpack_from("<4sHcBI", data)
            assert magic == b"ACB1"
            crc, = struct.unpack_from("<I", data, size + 12)
            assert zlib.crc32(data[4:size + 12]) == crc
            payload, data = data[12:size + 12], data[size + 16:]
            if op == b"S":
                self.tag = tag
                self.content.clear()
                self.end = 0
            if op == b"C":
                assert len(payload) == 17
                self.config = offset
            if op == b"R":
                self.rx.extend(f"REG {payload[0]:02X} 17 0\n".encode())
            if op in (b"D", b"E") and tag == self.tag and offset == len(self.content):
                if op == b"E":
                    self.end = 1
                    self.sent_audio.append(bytes(self.content))
                elif offset == 4096 and not self.errors:
                    self.errors += 1
                else:
                    self.content.extend(payload)


def until(condition):
    end = time.monotonic() + 3
    while not condition():
        if time.monotonic() > end:
            raise TimeoutError("Bridge state not reached")
        time.sleep(.005)


class LinkTests(unittest.TestCase):
    def test_recording_replay_attenuation(self):
        bridge = Bridge()
        ctrl = link.Link()
        original = struct.pack("<hhhh", 12, -20, 20000, -30000) * 2048
        quieter = struct.pack("<hhhh", 3, -5, 5000, -7500) * 2048
        with patch.object(link, "open_serial", return_value=bridge):
            ctrl.connect("test")
            try:
                until(lambda: ctrl.snapshot()["config_ok"])
                ctrl.load(original, .25)
                ctrl.play()
                until(lambda: not ctrl.snapshot()["playing"])
                ctrl.load(original)
                ctrl.play()
                until(lambda: not ctrl.snapshot()["playing"])
                self.assertEqual(bridge.sent_audio, [quieter, original])
            finally:
                ctrl.disconnect()

    def test_recording_replay_gain(self):
        bridge = Bridge()
        ctrl = link.Link()
        original = struct.pack("<hhhh", 10, -20, 20000, -30000) * 2048
        louder = struct.pack("<hhhh", 40, -80, 32767, -32768) * 2048
        with patch.object(link, "open_serial", return_value=bridge):
            ctrl.connect("test")
            try:
                until(lambda: ctrl.snapshot()["config_ok"])
                ctrl.load(original, 4)
                ctrl.play()
                until(lambda: not ctrl.snapshot()["playing"])
                ctrl.load(original)
                ctrl.play()
                until(lambda: not ctrl.snapshot()["playing"])
                self.assertEqual(bridge.sent_audio, [louder, original])
            finally:
                ctrl.disconnect()

    def test_errors(self):
        for line in (b"noise", b"ACB1", b"ACB1 42 x", b"ACB1 61 0 0 100 99 0 0 0 0 0 0 0 1"):
            self.assertIsNone(link.parse(line))
        ctrl = link.Link()
        with self.assertRaises(ValueError):
            ctrl.load(b"abc")
        for gain in (0, -1, 1 / 65, 65, float("nan"), float("inf")):
            with self.subTest(gain=gain), self.assertRaises(ValueError):
                ctrl.load(bytes(4), gain)
        with self.assertRaises(ValueError):
            ctrl.set_config("spk", 1, False, 0, 0, False, [0] * 10)

    def test_data_integrity(self):
        bridge = Bridge()
        ctrl = link.Link()
        pcm = bytes(range(256)) * 510 + b"last"
        ctrl.load(pcm)
        with patch.object(link, "open_serial", return_value=bridge):
            ctrl.connect("test")
            try:
                until(lambda: ctrl.snapshot()["config_ok"])
                ctrl.read_registers()
                ctrl.play()
                until(lambda: not ctrl.snapshot()["playing"])
                self.assertEqual(bridge.sent_audio, [pcm])
                state = ctrl.snapshot()
                self.assertEqual(state["levels"], [-30., -40., -50.])
                self.assertEqual(state["crc_errors"], 1)
                self.assertEqual(set(link.REGISTERS), set(state["registers"]))
                ctrl.seek(.25)
                ctrl.play()
                until(lambda: not ctrl.snapshot()["playing"])
                self.assertEqual(bridge.sent_audio[-1], pcm[48000:])
                ctrl.stop()
                self.assertEqual(ctrl.snapshot()["position"], 0)
            finally:
                ctrl.disconnect()
            self.assertTrue(bridge.done.is_set())
            self.assertFalse(ctrl.snapshot()["connected"])


if __name__ == "__main__":
    unittest.main()
