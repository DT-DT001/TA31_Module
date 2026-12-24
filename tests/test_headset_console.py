"""One-click routing and cancellation without serial hardware or microphone access."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))

from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtWidgets import QApplication, QLabel

import app


class HeadsetConsoleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        if cls.qt.platformName() != "offscreen":
            raise unittest.SkipTest("Requires offscreen Qt")

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        ini = QSettings(str(Path(folder) / "test.ini"), QSettings.Format.IniFormat)
        with patch.object(app, "QSettings", return_value=ini), patch.object(app, "ports", return_value=["mock"]):
            self.window = app.Console()
        self.window.poll.stop()
        self.window.pending.stop()
        self.link = self.window.link

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def report(self, **kwargs):
        self.link._state.update(kwargs)
        self.window.update_state()

    def connect(self, supported=True):
        self.report(connected=True, headset_supported=supported, input_ready=True)
        self.report(config_ok=True)

    def test_console_and_diagnostics_identify_ta31(self):
        self.assertIn("TA31", self.window.windowTitle())
        self.assertEqual(self.window.findChild(QLabel, "brand").text(), "TA31")
        self.window.diagnose()
        self.assertIn("TA31", self.window.diag.windowTitle())

    def test_board_bias_persists_and_headset_gain_is_independent(self):
        w = self.window
        self.connect()
        ui = w.recorder
        self.assertEqual(w.bias.currentText(), "2.50 V")
        self.assertEqual(self.link._config[16], 4)
        self.assertEqual(ui.record_gain.currentData(), 36)
        w.bias.setCurrentText("2.33 V")
        ui.record_gain.setCurrentIndex(ui.record_gain.findData(30))
        ui.switches[0].setChecked(False)
        self.assertEqual(ui.record_gain.currentData(), 0)
        ui.switches[0].setChecked(True)
        self.assertEqual(ui.record_gain.currentData(), 30)
        self.report(headset=True)
        self.assertEqual(ui.record_gain.currentData(), 24)
        ui.record_gain.setCurrentIndex(ui.record_gain.findData(18))
        self.report(headset=False)
        self.assertEqual(ui.record_gain.currentData(), 30)
        with patch.object(app, "QSettings", return_value=w.settings), patch.object(app, "ports", return_value=[]):
            other = app.Console()
        try:
            self.assertEqual(other.bias.currentText(), "2.33 V")
            self.assertEqual(other.recorder.record_gain.currentData(), 30)
            other.recorder.sync_input({"headset": True})
            self.assertEqual(other.recorder.record_gain.currentData(), 18)
        finally:
            other.close()
            other.deleteLater()

    def test_finished_summary_is_not_last_frame(self):
        self.connect()
        self.window.pages.setCurrentIndex(1)
        ui = self.window.recorder
        self.link._last_take.update(active=False, seconds=2, level=-96, file_level=-18.57, main_peak=23345)
        self.report()
        self.assertIn("-18.6 dBFS", ui.readings[0].text())
        self.assertIn("峰值", ui.readings[1].text())
        self.assertNotIn("接近满幅", ui.readings[1].text())
        self.link._last_take.update(main_peak=32767)
        self.report()
        self.assertIn("接近满幅", ui.readings[1].text())

    def test_wait_for_confirmed_source_before_test(self):
        w = self.window
        self.assertFalse(w.headset_test.isEnabled())
        self.connect()
        w.mute.click()
        self.link.load(bytes(960))
        self.link.play()
        w.play_after_decode = True
        w.headset_test.click()
        self.assertFalse(w.play_after_decode or self.link.snapshot()["playing"])
        self.assertTrue(w.mute.isChecked())
        self.assertIsNone(w.diag.start)
        self.assertFalse(w.recorder.action.isEnabled())
        self.assertEqual(w.pages.currentIndex(), 1)
        self.assertEqual(len(self.link._config), 18)
        self.report(headset=True, config_ok=True)
        self.assertIsNone(w.diag.start)
        self.report(input_ready=True)
        self.assertIsNotNone(w.diag.start)
        self.assertFalse(self.link.snapshot()["rec"]["active"])
        self.assertEqual(w.recorder.mic.currentData(), "mic2")
        self.assertEqual(w.recorder.mode.currentData(), "voice")
        self.assertIn("耳麦", w.recorder.mic.currentText())
        self.assertFalse(w.pending_headset_test)
        w.input_source.setCurrentIndex(0)
        self.assertEqual(len(self.link._config), 17)
        w.diag.tick()
        self.assertIsNone(w.diag.start)
        self.report(headset=False, config_ok=True, input_ready=True)
        self.assertEqual(w.recorder.mode.currentData(), "stereo")
        self.assertNotIn("耳麦", w.recorder.mic.currentText())

    def test_closing_before_ack_and_disconnect(self):
        self.connect()
        w = self.window
        w.headset_test.click()
        w.diag.close()
        self.report(headset=True, config_ok=True, input_ready=True)
        self.assertFalse(w.pending_headset_test)
        self.assertIsNone(w.diag.start)
        self.assertTrue(w.recorder.headset)
        self.report(connected=False, headset_supported=False, headset=False, input_ready=False)
        self.assertFalse(w.recorder.headset)
        self.assertEqual(w.input_source.currentIndex(), 0)
        self.assertFalse(w.headset_test.isEnabled())

    def test_legacy_and_recording_disable_switches(self):
        self.connect(False)
        w = self.window
        self.assertFalse(w.headset_test.isEnabled())
        self.assertFalse(w.input_source.isEnabled())
        self.assertIn("固件", w.input_note.text())
        self.link._last_take["active"] = True
        self.report(headset_supported=True)
        self.assertFalse(w.headset_test.isEnabled())
        self.assertFalse(w.input_source.isEnabled())
        self.link._last_take["active"] = False
        self.report()
        self.assertTrue(w.headset_test.isEnabled())
        self.assertTrue(w.input_source.isEnabled())


if __name__ == "__main__":
    unittest.main()
