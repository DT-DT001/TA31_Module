"""Synthetic WAVs and an offscreen recorder. No board, sound device or settings file."""
import os
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QWidget

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from recorder_ui import Recorder
from recording import Recording, idle_snapshot
from saved_pair import inspect_pair


class HeadsetFiles(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()

    def test_headset_comparison_files(self):
        for mic in ("mic1", "mic2", "mix"):
            with self.subTest(mic=mic):
                rec = Recording(self.folder, "voice", mic, True, True, False, True,
                                "pa", headset=True, record_db=12)
                self.addCleanup(rec.close)
                rec.write(0, struct.pack("<hh", 30, -700) * 160, -60)
                rec.close()
                take = rec.snapshot()
                for key in ("path", "raw_path"):
                    self.assertEqual("_headset" in Path(take[key]).stem, mic != "mic1")
                    pair = inspect_pair(take[key])
                    self.assertEqual(pair["record_db"], 12)
                    self.assertEqual(pair["path"], take["path"])
                    self.assertEqual(pair["raw_path"], take["raw_path"])
                    self.assertEqual(pair["raw_peak"], 700)

    def test_host_aec_uses_second_slot(self):
        for mode in ("voice", "stereo"):
            with self.subTest(mode=mode):
                rec = Recording(self.folder, mode, "mic2", True, False, False, True,
                                "lr", headset=True, strong=True)
                self.addCleanup(rec.close)
                data = struct.pack("<hh", 100, 700) * 480
                rec.write(0, data, -96, bytes(1920))
                rec.close()
                take = rec.snapshot()
                pair = inspect_pair(take["raw_path"])
                self.assertIn("_headset_aec-lr_music", Path(pair["path"]).name)
                with wave.open(pair["raw_path"]) as track:
                    if mode == "voice":
                        self.assertEqual(track.getnchannels(), 1)
                        # Skip the decimator's starting transient.
                        self.assertEqual(track.readframes(160)[-160:], struct.pack("<h", 700) * 80)
                    else:
                        self.assertEqual(track.readframes(480), data)

    def test_unprocessed_formats_retain_order(self):
        for mode, data in (("stereo", struct.pack("<hh", 44, -170) * 480),
                           ("triple", struct.pack("<hhh", 44, -170, 55) * 160)):
            with self.subTest(mode=mode):
                rec = Recording(self.folder, mode, "mic1", False, False, False, False,
                                "pa", headset=True)
                self.addCleanup(rec.close)
                rec.write(0, data, -40)
                rec.close()
                take = rec.snapshot()
                self.assertTrue(Path(take["path"]).stem.endswith(mode + "_headset"))
                with wave.open(take["path"]) as track:
                    self.assertEqual(track.readframes(track.getnframes()), data)
                self.assertFalse(take["raw_path"])


class Settings(dict):
    value = dict.get
    setValue = dict.__setitem__


class HeadsetControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if cls.app.platformName() != "offscreen":
            raise RuntimeError("These tests require the offscreen Qt platform")

    def setUp(self):
        self.state = dict(connected=True, rec=idle_snapshot())
        self.link = Mock()
        self.link.snapshot.return_value = self.state
        self.settings = Settings(recordFolder="memory", recordMode="stereo")
        self.parent = QWidget()
        self.ui = Recorder(self.link, self.settings)
        for widget in (self.ui, self.ui.elapsed, self.ui.action):
            widget.setParent(self.parent)
        self.addCleanup(self.dispose)
        self.sync()

    def dispose(self):
        self.parent.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def sync(self, **state):
        self.state.update(state)
        self.ui.sync(self.state, selected=True, muted=False, headphones=False, bias_off=True)

    def test_switch_once_and_restore(self):
        ui = self.ui
        self.assertTrue(ui.action.isEnabled())  # legacy snapshots
        ui.mic.setCurrentIndex(ui.mic.findData("mix"))
        self.sync(headset_supported=True, headset=True, input_ready=True)
        self.assertEqual((ui.mode.currentData(), ui.mic.currentData()), ("voice", "mic2"))
        self.assertIn("耳麦", ui.mic.currentText())
        self.assertNotIn("偏置", ui.warning.toolTip())
        for mode in ("stereo", "triple"):
            ui.mode.setCurrentIndex(ui.mode.findData(mode))
            self.sync()
            self.assertEqual(ui.mode.currentData(), mode)
            self.assertIn("耳麦", ui.source.text())
            self.assertIn("MIC 1", ui.warning.toolTip())
            self.assertEqual("右回采" in ui.source.text(), mode == "triple")
        self.sync(headset=False)
        self.assertEqual((ui.mode.currentData(), ui.mic.currentData()), ("stereo", "mix"))
        self.assertEqual(ui.source.text(), "MIC 1 / MIC 2")

    def test_headphones_disable_all_playback_references(self):
        for reference in ("pa", "mix", "lr"):
            for active in (False, True):
                note, alert = self.ui.aec_note({"active": active}, True, reference, False, True, False)
                self.assertTrue(alert)
                self.assertIn("没有扬声器参考", note)
                self.assertNotIn("可选左右", note)

    def test_nonlinear_levels_only_affect_desktop_aec(self):
        ui = self.ui
        self.assertFalse(ui.nlp.isHidden())
        self.assertEqual(ui.nlp.currentData(), "voice")
        ui.nlp.setCurrentIndex(ui.nlp.findData("balanced"))
        self.assertEqual(self.settings["aecNlp"], "balanced")
        ui.action.click()
        self.assertEqual(self.link.start_record.call_args.kwargs["nlp"], "balanced")
        self.state["rec"].update(active=True, seconds=.01)
        self.sync()
        self.assertFalse(ui.nlp.isEnabled())
        self.state["rec"].update(active=False)
        self.sync()
        ui.mode.setCurrentIndex(ui.mode.findData("voice"))
        ui.reference.setCurrentIndex(ui.reference.findData("pa"))
        self.sync()
        self.assertTrue(ui.nlp.isHidden())
        ui.action.click()
        self.assertIsNone(self.link.start_record.call_args.kwargs["nlp"])
        ui.mode.setCurrentIndex(ui.mode.findData("triple"))
        self.sync()
        self.assertTrue(ui.nlp_label.isHidden())

    def test_transition_blocks_start_but_not_stop(self):
        self.sync(headset_supported=True, input_ready=False)
        self.assertFalse(self.ui.action.isEnabled())
        self.ui.toggle()
        self.link.start_record.assert_not_called()
        self.sync(input_ready=True, headset=True)
        self.ui.action.click()
        self.assertEqual(self.link.start_record.call_args.args[1:3], ("voice", "mic2"))
        self.assertEqual(self.settings["recordMode"], "stereo")
        self.state["rec"].update(active=True, seconds=.1)
        self.sync(input_ready=False)
        self.assertTrue(self.ui.action.isEnabled())
        self.ui.action.click()
        self.link.stop_record.assert_called_once()
        self.state["rec"]["active"] = False
        self.sync(input_ready=True, headset=False)
        self.assertIn("耳麦", self.ui.readings[0].text())


if __name__ == "__main__":
    unittest.main()
