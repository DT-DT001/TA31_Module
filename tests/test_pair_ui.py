"""Offscreen recorder tests using generated WAVs, an in-memory link and no real settings."""
import os
import struct
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QWidget

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from recorder_ui import Recorder
from recording import idle_snapshot


class Settings(dict):
    value = dict.get
    setValue = dict.__setitem__


def pair(folder, stamp, db, raw_peak):
    base = f"20261214_{stamp}_123456_stereo_aec-lr_gain{db}"
    files = folder / (base + ".wav"), folder / (base + "_raw.wav")
    for path, peak in zip(files, (20000, raw_peak)):
        with wave.open(str(path), "wb") as track:
            track.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
            track.writeframes(struct.pack("<hh", 127, -peak) * 480)
    return files


class FakeLink:
    def __init__(self):
        self.connected = True
        self.rec = idle_snapshot()

    def snapshot(self):
        return dict(connected=self.connected, rec=self.rec.copy())

    def start_record(self, folder, *args, record_db, **kwargs):
        self.files = pair(Path(folder), "105901", record_db, 100)
        self.rec.update(active=True, path=str(self.files[0]), raw_path=str(self.files[1]),
                        main_peak=20000, raw_peak=100, record_db=record_db, seconds=.01)

    def stop_record(self):
        self.rec.update(active=False, status="录音已保存")


class SavedPairUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if cls.app.platformName() != "offscreen":
            raise RuntimeError("These tests require the offscreen Qt platform")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.main, self.raw = pair(self.folder, "101530", 24, 8192)
        self.link = FakeLink()
        self.parent = QWidget()  # Remains hidden, including the two controls normally in the tab bar.
        self.ui = Recorder(self.link, Settings(recordFolder=str(self.folder)))
        for widget in (self.ui, self.ui.elapsed, self.ui.action):
            widget.setParent(self.parent)
        self.requests = []
        self.ui.replay.connect(lambda *args: self.requests.append(args))
        self.choose = self.enterContext(patch.object(QFileDialog, "getOpenFileName"))
        self.enterContext(patch.object(QFileDialog, "getExistingDirectory", return_value=""))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.addCleanup(self.dispose)
        self.sync()

    def sync(self):
        self.ui.sync(self.link.snapshot(), selected=True, muted=False, headphones=False, bias_off=False)

    def wait_for_read(self):
        # Deliver pair_ready to the GUI thread, without assuming how fast the worker runs.
        deadline = time.monotonic() + 5
        while self.ui.reading_pair and time.monotonic() < deadline:
            QTest.qWait(5)
        self.assertFalse(self.ui.reading_pair, "Timed out waiting for pair_ready")
        self.sync()

    def dispose(self):
        self.wait_for_read()
        self.parent.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def open(self, path):
        self.choose.return_value = (str(path), "WAV")
        self.ui.open_pair.click()
        self.assertTrue(self.ui.reading_pair)
        self.sync()
        for control in (self.ui.open_pair, self.ui.action, self.ui.main_wav, self.ui.raw_wav):
            self.assertFalse(control.isEnabled())
        self.wait_for_read()
        self.assertTrue(self.ui.open_pair.isEnabled())
        self.assertEqual(self.requests, [])

    def test_peak_limited_comparison_and_manual_unity(self):
        ui = self.ui
        ui.boost.setCurrentIndex(ui.boost.findData(0))
        self.open(self.raw)
        self.warning.assert_not_called()
        self.assertEqual(ui.boost.currentData(), "auto")
        self.assertEqual(ui.result.toolTip(), str(self.main))
        self.assertIn("-18.0 dB", ui.message.toolTip())
        self.assertIn("+6.0 dB", ui.message.toolTip())
        ui.main_wav.click()
        ui.raw_wav.click()
        self.assertEqual(len(self.requests), 2)
        processed, raw = self.requests
        self.assertEqual(processed[:2], (self.main, True))
        self.assertEqual(raw, (self.raw, True, 2.0))
        self.assertAlmostEqual(processed[2], 2 / 10 ** (24 / 20))

        ui.boost.setCurrentIndex(ui.boost.findData(0))
        self.link.connected = False
        self.sync()
        ui.main_wav.click()
        ui.raw_wav.click()
        self.assertEqual(self.requests[2:], [(self.main, False, 1.), (self.raw, False, 1.)])

    def test_recording_replaces_open_pair(self):
        ui = self.ui
        self.open(self.main)
        self.warning.assert_not_called()
        self.assertEqual(ui.raw_wav.toolTip(), str(self.raw))
        ui.record_gain.setCurrentIndex(ui.record_gain.findData(12))
        ui.action.click()
        self.sync()
        self.assertTrue(self.link.rec["active"])
        self.assertIsNone(ui.saved_pair)
        self.assertFalse(ui.open_pair.isEnabled())
        ui.open_pair.click()
        ui.main_wav.click()
        ui.raw_wav.click()
        self.choose.assert_called_once()
        self.assertEqual(self.requests, [])
        ui.action.click()
        self.sync()
        self.assertFalse(self.link.rec["active"])
        self.assertEqual(ui.result.toolTip(), str(self.link.files[0]))
        ui.main_wav.click()
        ui.raw_wav.click()
        main, raw = self.link.files
        self.assertEqual(self.requests, [(main, True, 1.), (raw, True, 10 ** (12 / 20))])

    def test_cancel_and_missing_pair_keep_previous_selection(self):
        self.open(self.main)
        previous = self.ui.saved_pair
        self.choose.return_value = ("", "")
        self.ui.open_pair.click()
        self.assertFalse(self.ui.reading_pair)
        self.assertIs(self.ui.saved_pair, previous)
        self.warning.assert_not_called()
        self.open(self.folder / "20261214_105912_123456_stereo_aec-lr_gain24.wav")
        self.warning.assert_called_once()
        self.assertIs(self.ui.saved_pair, previous)
        self.assertTrue(self.ui.main_wav.isEnabled())
        self.assertTrue(self.ui.raw_wav.isEnabled())


if __name__ == "__main__":
    unittest.main()
