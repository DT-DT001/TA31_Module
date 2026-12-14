"""Offscreen diagnostics with a deterministic telemetry stream and no hardware."""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

import diagnostics


class FakeLink:
    def __init__(self):
        self.state = dict(connected=True, headset=True, headset_supported=True, input_ready=True,
                          status="已连接", config_ok=True, irq=0, underruns=0, crc_errors=0,
                          registers={}, levels=[-85., -72., -91.], sample_time=100.)
        self.reads = 0

    def snapshot(self):
        return self.state.copy()

    def read_registers(self):
        self.reads += 1


class HeadsetDiagnosticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if cls.app.platformName() != "offscreen":
            raise unittest.SkipTest("Requires offscreen Qt")

    def setUp(self):
        self.now = 100.
        self.link = FakeLink()
        clock = SimpleNamespace(monotonic=lambda: self.now)
        fake = patch.object(diagnostics, "time", clock)
        fake.start()
        self.addCleanup(fake.stop)
        self.dialog = diagnostics.Diagnostics(None, self.link)

    def tearDown(self):
        self.dialog.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def tick(self, elapsed, **changes):
        self.now = 100. + elapsed
        changes.setdefault("sample_time", self.now)
        self.link.state.update(changes)
        self.dialog.tick()

    def stats(self, channel):
        return [w.text() for w in self.dialog.rows[channel][3:]]

    def test_first_second_outlier_never_counts_as_speech(self):
        d = self.dialog
        self.assertTrue(d.begin())
        self.assertIn("耳麦", d.rows[1][0].text())
        self.assertIn("保持安静", d.hint.text())
        for i in range(1, 301):
            level = -1 if i == 5 else -72 if i < 50 else -30
            self.tick(i / 50, levels=[-85, level, -91])
            if i == 60:
                self.assertIn("对着耳麦说话", d.hint.text())
        self.assertEqual(self.stats(1), ["-72.0", "-30.0", "+42.0"])
        self.assertIn("有明显响应", d.hint.text())
        self.assertTrue(d.run.isEnabled())
        self.tick(6.2, levels=[-10, -9, -8])
        self.assertEqual(self.stats(1), ["-72.0", "-30.0", "+42.0"])
        self.assertEqual(d.rows[1][1].text(), "-9.0")
        self.tick(6.3, connected=False)
        self.assertFalse(d.finished)
        self.assertEqual(self.stats(1), ["—"] * 3)

    def test_only_channel_two_drives_headset_hint(self):
        self.dialog.begin()
        for i in range(1, 301):
            self.tick(i / 50, levels=[-85, -72, -91] if i < 50 else [-4, -70, -6])
        self.assertIn("未见明显响应", self.dialog.hint.text())
        self.assertEqual(self.stats(0), ["-85.0", "-4.0", "+81.0"])
        self.assertEqual(self.stats(1), ["-72.0", "-70.0", "+2.0"])
        self.assertEqual(self.stats(2), ["-91.0", "-6.0", "+85.0"])

    def test_threshold_and_test_window_boundaries(self):
        self.dialog.begin()
        for i in range(1, 61):
            # The sample at 1 s belongs to speech. The sample at 6 s belongs to neither window.
            level = -62 if i == 10 else -1 if i == 60 else -72
            self.tick(i / 10, levels=[-85, level, -91])
        self.assertEqual(self.stats(1), ["-72.0", "-62.0", "+10.0"])
        self.assertIn("有明显响应", self.dialog.hint.text())
        self.assertTrue(self.dialog.begin())
        self.assertEqual(self.stats(1), ["—"] * 3)
        self.assertIn("保持安静", self.dialog.hint.text())

    def test_missing_telemetry_does_not_claim_no_response(self):
        self.link.state["sample_time"] = None
        self.dialog.begin()
        self.tick(6, sample_time=None)
        self.assertEqual(self.stats(1), ["—"] * 3)
        self.assertIn("数据不足", self.dialog.hint.text())

    def test_repeated_stamps_and_missing_seconds_are_inconclusive(self):
        self.dialog.begin()
        for i in range(1, 301):
            if 100 <= i < 200:
                self.tick(i / 50, sample_time=101.98)
            else:
                self.tick(i / 50, levels=[-85, -72 if i < 50 else -12, -91])
        self.assertIn("数据不足", self.dialog.hint.text())
        self.assertNotIn("响应", self.dialog.hint.text())

    def test_input_changes_cancel_test_and_discard_stale_samples(self):
        d = self.dialog
        self.assertTrue(d.begin())
        self.tick(.2, input_ready=False)
        self.assertFalse(d.begin())
        self.assertFalse(d.run.isEnabled())
        self.assertIsNone(d.start)
        self.assertFalse(d.samples)
        self.tick(.21, headset=False, input_ready=True, sample_time=100.1)
        self.assertEqual(d.rows[1][0].text(), "MIC 2")
        self.assertEqual(d.rows[1][1].text(), "—")
        self.assertFalse(d.samples)
        self.assertTrue(d.begin())
        self.tick(.3, levels=[-75, -32, -86])
        self.assertEqual(len(d.samples), 1)
        self.tick(.31, headset=True, sample_time=100.3)
        self.assertIsNone(d.start)
        self.assertFalse(d.samples)
        self.assertIn("耳麦", d.rows[1][0].text())
        self.assertTrue(d.begin())
        self.tick(.6, connected=False)
        self.assertFalse(d.begin())
        self.assertFalse(d.samples)
        self.assertIsNone(d.start)
        self.assertIn("连接", d.hint.text())

    def test_legacy_mic2_and_loopback(self):
        self.link.state.pop("input_ready")
        self.link.state.pop("headset")
        self.link.state["headset_supported"] = False
        self.assertTrue(self.dialog.begin())
        for i in range(1, 301):
            self.tick(i / 50, levels=[-85, -72, -91] if i < 50 else [-25, -35, -60])
        self.assertEqual(self.dialog.rows[1][0].text(), "MIC 2")
        self.assertIn("已完成", self.dialog.hint.text())
        self.assertNotIn("耳麦", self.dialog.hint.text())
        self.assertEqual(self.stats(1), ["-72.0", "-35.0", "+37.0"])
        self.assertEqual(self.stats(2), ["-91.0", "-60.0", "+31.0"])

    def test_registers_display_raw_values(self):
        self.tick(0, registers={0x08: 1, 0x28: 2, 0x2A: 3, 0x78: 0x10})
        self.assertEqual(self.link.reads, 1)
        values = self.dialog.values
        self.assertEqual([values[k].text() for k in (8, 0x28, 0x2A, None)],
                         ["0x01", "0x02", "0x03", "1"])
        self.tick(.2, registers={0x78: 0xEF})
        self.assertEqual(values[None].text(), "0")
        self.assertEqual(values[8].text(), "—")
        self.assertIn("原始值", self.dialog.readout.text())


if __name__ == "__main__":
    unittest.main()
