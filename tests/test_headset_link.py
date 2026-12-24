"""Exercise the real Link worker against a scripted, entirely in-memory P4."""
import queue
import struct
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from .test_link import Bridge, link
else:
    from test_link import Bridge, link


class HeadsetBridge(Bridge):
    """Advance virtual time only when the test supplies another USB read."""

    def __init__(self, ctrl):
        super().__init__()
        self.stopping = ctrl._quit
        self.frames = queue.Queue()
        self.waiting = threading.Event()
        self.now = 100.
        self.ops = []
        self.configs = []
        self.flushed = False

    @property
    def in_waiting(self):
        return 8192

    def read(self, n):
        self.waiting.set()
        while not self.stopping.is_set():
            try:
                elapsed, frame = self.frames.get(timeout=.01)
            except queue.Empty:
                continue
            self.now += elapsed
            self.rx.extend(frame)
            assert len(self.rx) <= n
            data = bytes(self.rx)
            self.rx.clear()
            return data
        return b""

    def step(self, frame=None, elapsed=.01, *, ack=None):
        """A normal report ACKs the last C. Pass an old ID to simulate a delayed ACK."""
        if not self.waiting.wait(2):
            raise AssertionError("Link did not request the next frame")
        if frame is None:
            config = self.config if ack is None else ack
            frame = f"ACB1 61 0 {self.tag} 0 0 0 0 {config} -300 -450 -650 0 1\n".encode()
        self.waiting.clear()
        self.frames.put((elapsed, frame))
        if not self.waiting.wait(2):
            raise AssertionError("Link did not finish processing the frame")

    def write(self, data):
        op = data[6:7]
        self.ops.append(op)
        if op == b"C":
            tag, cfg_id = struct.unpack_from("<BI", data, 7)
            cfg = bytes(data[12:-4])
            assert data == link.packet("C", tag, cfg_id, cfg)
            self.configs.append((cfg_id, cfg))
            self.config = cfg_id
        else:
            if op == b"H":
                assert data == link.packet("H")
            super().write(data)

    def flush(self):
        self.flushed = True


class HeadsetLinkTests(unittest.TestCase):
    def setUp(self):
        self.ctrl = link.Link()
        self.state = self.ctrl.snapshot
        self.bridge = HeadsetBridge(self.ctrl)
        self.serial = self.enterContext(patch.object(link, "open_serial", return_value=self.bridge))
        self.recording = self.enterContext(patch.object(link, "Recording"))
        self.recording.return_value.snapshot.return_value = link.idle_snapshot()
        clock = SimpleNamespace(monotonic=lambda: self.bridge.now)
        self.enterContext(patch.object(link, "time", clock))
        self.addCleanup(self.ctrl.disconnect)

    def configure(self, headset, volume=-36):
        self.ctrl.set_config("spk", volume, False, 24, 24, False, [0] * 10, headset=headset)

    def connect(self, supported=True):
        self.ctrl.connect("mock")
        self.bridge.step(b"booting\n")
        self.assertFalse(self.bridge.ops)
        self.bridge.step()
        self.assertEqual(self.bridge.ops.count(b"H"), 1)
        self.assertFalse(self.state()["headset_supported"])
        if supported:
            self.bridge.step(b"CAP MI")
            self.assertFalse(self.state()["headset_supported"])
            self.bridge.step(b"C4\n")
        else:
            self.bridge.step(b"CAP MIC42\nlog: CAP MIC4\n")
        self.bridge.step()
        state = self.state()
        self.assertTrue(state["config_ok"] and state["input_ready"])
        self.assertRegex(state["status"], r"TA31\s+0x3D")
        self.assertEqual(state["headset_supported"], supported)
        self.assertFalse(state["headset"])
        self.assertEqual(len(self.bridge.configs[0][1]), 17)

    def switch_on(self):
        self.configure(True)
        self.bridge.step(elapsed=.1)
        self.bridge.step()
        self.assertTrue(self.state()["headset"])
        self.bridge.step(elapsed=.5)
        self.assertTrue(self.state()["input_ready"])

    def test_legacy_firmware_keeps_onboard_mic(self):
        self.connect(supported=False)
        with self.assertRaisesRegex(ValueError, "MIC 4"):
            self.configure(True)
        self.configure(False, -25)
        self.bridge.step(elapsed=.1)
        self.bridge.step()
        self.assertTrue(self.state()["input_ready"])
        self.ctrl.start_record("mock", mode="stereo", aec=False)
        self.assertFalse(self.recording.call_args.kwargs["headset"])
        self.ctrl.disconnect()
        self.assertEqual(self.bridge.ops.count(b"H"), 1)
        self.assertEqual([len(data) for _, data in self.bridge.configs], [17, 17])

    def test_settle_starts_at_ack_and_requires_fresh_levels(self):
        self.connect()
        b = self.bridge
        self.ctrl.read_registers()
        b.step()
        b.step()
        self.assertTrue({0x08, 0x28, 0x2A} <= self.state()["registers"].keys())
        prior_id, onboard = b.configs[-1]
        self.configure(True)
        self.assertFalse(self.state()["input_ready"])
        self.assertFalse(self.state()["registers"])
        b.step(elapsed=.1)
        new_id, headset = b.configs[-1]
        self.assertNotEqual(new_id, prior_id)
        self.assertEqual(headset, onboard + b"\x01")
        b.step(elapsed=.6, ack=prior_id)
        self.assertEqual(b.configs[-1], (new_id, headset))
        self.assertFalse(self.state()["headset"])
        self.assertFalse(self.state()["config_ok"])
        with self.assertRaises(RuntimeError):
            self.ctrl.start_record("mock")
        b.step()
        self.assertTrue(self.state()["headset"])
        self.assertTrue(self.state()["config_ok"])
        b.step(elapsed=.44)
        self.assertFalse(self.state()["input_ready"])
        b.step(b"REG 28 01 0\n", elapsed=.1)
        self.assertFalse(self.state()["input_ready"])
        with self.assertRaises(RuntimeError):
            self.ctrl.start_record("mock")
        self.recording.assert_not_called()
        b.step()
        self.assertTrue(self.state()["input_ready"])
        self.configure(False)
        b.step()
        self.assertEqual(b.configs[-1][1], onboard)
        self.assertTrue(self.state()["headset"])
        b.step()
        self.assertFalse(self.state()["headset"])
        self.assertFalse(self.state()["input_ready"])
        b.step(elapsed=.5)
        self.assertTrue(self.state()["input_ready"])

    def test_recording_locks_only_input_route(self):
        self.connect()
        for headset in (False, True):
            if headset:
                self.switch_on()
            self.ctrl.start_record("mock", mode="voice", mic="mic2", aec=False)
            self.assertEqual(self.recording.call_args.kwargs["headset"], headset)
            with self.assertRaisesRegex(RuntimeError, "停止录音"):
                self.configure(not headset)
            self.assertTrue(self.state()["input_ready"])
            self.assertTrue(self.state()["config_ok"])
            self.configure(headset, -25)
            self.bridge.step(elapsed=.1)
            self.bridge.step()
            self.assertTrue(self.state()["input_ready"])
            self.assertEqual(self.state()["headset"], headset)
            self.assertEqual(len(self.bridge.configs[-1][1]), 18 if headset else 17)
            self.ctrl.stop_record()

    def assert_safe_disconnect(self):
        b = self.bridge
        self.ctrl.disconnect()
        self.assertEqual(b.ops[-2:], [b"S", b"C"])
        self.assertTrue(b.flushed and b.done.is_set())
        safe = bytearray(b.configs[0][1])
        safe[2] = 1
        self.assertEqual(b.configs[-1][1], safe)
        state = self.state()
        for key in ("connected", "headset", "headset_supported", "input_ready", "config_ok"):
            self.assertFalse(state[key], key)

    def test_disconnect_mutes_and_restores_onboard_before_reconnection(self):
        self.connect()
        self.switch_on()
        initial = self.bridge.configs[0][1]
        self.assert_safe_disconnect()
        self.bridge = HeadsetBridge(self.ctrl)
        self.serial.return_value = self.bridge
        self.connect(supported=False)
        self.assertEqual(self.bridge.configs[0][1], initial)

    def test_disconnect_before_headset_ack_also_sends_safe_config(self):
        self.connect()
        self.configure(True)
        self.bridge.step(elapsed=.1)
        self.assertEqual(len(self.bridge.configs[-1][1]), 18)
        self.assertFalse(self.state()["headset"])
        self.assert_safe_disconnect()

    def test_disconnect_after_cancelling_unacknowledged_headset_switch(self):
        self.connect()
        self.configure(True)
        self.bridge.step(elapsed=.1)
        self.assertEqual(len(self.bridge.configs[-1][1]), 18)
        # The P4 may already have applied MIC 4 even though the host hasn't seen its ACK.
        self.configure(False)
        self.assert_safe_disconnect()

    def test_cancelled_headset_switch_still_needs_onboard_settle_time(self):
        self.connect()
        self.configure(True)
        self.bridge.step(elapsed=.1)
        self.configure(False)
        self.bridge.step(elapsed=.1)
        self.assertEqual([len(data) for _, data in self.bridge.configs], [17, 18, 17])
        self.bridge.step()
        self.assertTrue(self.state()["config_ok"])
        self.assertFalse(self.state()["headset"])
        self.assertFalse(self.state()["input_ready"])
        self.bridge.step(elapsed=.44)
        with self.assertRaises(RuntimeError):
            self.ctrl.start_record("mock")
        self.recording.assert_not_called()
        self.bridge.step(elapsed=.02)
        self.assertTrue(self.state()["input_ready"])


if __name__ == "__main__":
    unittest.main()
