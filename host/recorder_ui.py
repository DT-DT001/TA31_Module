"""Controls for recording. Playback requires an explicit user action after recording ends."""
from collections import deque
from math import log10
from pathlib import Path

from PySide6.QtCore import QRectF, Qt, QThreadPool, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QSizePolicy,
    QVBoxLayout, QWidget,
)

from recording import monitor_gain
from saved_pair import inspect_pair


class Levels(QWidget):
    """Plot the last eight seconds of the two reported RMS levels."""
    colors = ("#087f77", "#9c5fb3")

    def __init__(self):
        super().__init__()
        self.points = deque()
        self.setMinimumHeight(75)

    def append(self, rec):
        seconds = rec["seconds"]
        if self.points and seconds <= self.points[-1][0]:
            return
        self.points.append((seconds, rec["level"], rec["ref_level"]))
        while self.points[0][0] < seconds - 8:
            self.points.popleft()
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#f3f8f9"))
        p.drawRoundedRect(self.rect(), 8, 8)
        w, h = self.width() - 48, self.height() - 22
        font = p.font()
        font.setPixelSize(11)
        p.setFont(font)
        for db in (0, -48, -96):
            y = round(11 - db * h / 96)
            p.setPen(QColor("#dce8ed"))
            p.drawLine(36, y, w + 36, y)
            p.setPen(QColor("#647f8b"))
            p.drawText(QRectF(0, y - 9, 34, 18), Qt.AlignmentFlag.AlignCenter, str(db))
        if not self.points:
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "开始后显示近 8 秒电平，录音不会自动返听")
            return
        end = self.points[-1][0]
        for channel, color in enumerate(self.colors, 1):
            path = QPainterPath()
            for i, point in enumerate(self.points):
                x = 36 + (point[0] - end + 8) * w / 8
                y = 11 - max(-96, min(point[channel], 0)) * h / 96
                if i:
                    path.lineTo(x, y)
                else:
                    path.moveTo(x, y)
            p.strokePath(path, QPen(QColor(color), 1.8))


def combo(options):
    control = QComboBox()
    for key, text in options:
        control.addItem(text, key)
    return control


def caption():
    widget = QLabel(textFormat=Qt.TextFormat.PlainText, objectName="secondary")
    widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return widget


def text_with_tip(widget, text):
    widget.setToolTip(text)
    widget.setText(widget.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, widget.width()))


def update_color(widget, error):
    color = "color:#b94b39;" if error else "color:#5a717e;"
    if widget.styleSheet() != color:
        widget.setStyleSheet(color)


class Recorder(QWidget):
    replay = Signal(object, bool, float)  # path, explicit play request, monitor gain
    pair_ready = Signal(object, str)

    def __init__(self, link, settings):
        super().__init__()
        self.link = link
        self.settings = settings
        self.folder = settings.value("recordFolder", "")
        self.active = self.stopping = False
        self.last_mode = None
        self.last_aec = False
        self.headset = False
        self.board_choice = None
        self.last_signal = None
        self.saved_pair = None
        self.reading_pair = False
        self.pair_ready.connect(self.finish_pair)
        # These two widgets live alongside the parent tabs, even while editing EQ.
        self.elapsed = QLabel(objectName="number")
        self.action = QPushButton("开始录音", objectName="record")
        self.action.clicked.connect(self.toggle)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)

        def line(*items):
            row = QHBoxLayout()
            for item in items:
                if item is None:
                    row.addStretch()
                elif isinstance(item, str):
                    row.addWidget(QLabel(item))
                else:
                    row.addWidget(item, int(item.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Ignored))
            layout.addLayout(row)

        self.mode = combo([("voice", "语音单声道 · 16 kHz"), ("stereo", "双麦立体声 · 48 kHz"),
                           ("triple", "三路诊断 · 16 kHz")])
        saved_mode = self.mode.findData(settings.value("recordMode", "stereo"))
        self.mode.setCurrentIndex(saved_mode if saved_mode >= 0 else self.mode.findData("stereo"))
        self.mic = combo([("mic1", "MIC 1"), ("mic2", "MIC 2"), ("mix", "双麦平均")])
        self.source = QLabel()
        line("WAV 格式", self.mode, None, "来源", self.mic, self.source)
        self.switches = [
            QPushButton(name, checkable=True, checked=default, objectName="process")
            for name, default in (("回声消除 AEC", True), ("降噪", True), ("自动增益", False), ("另存原声", True))
        ]
        self.switches[0].setToolTip("仅消除与播放参考相关的回声。48 kHz 模式对两路输入分别处理。")
        self.switches[-1].setToolTip("另存相同采样率和通道数的未处理 WAV，便于回放对比。")
        self.raw_note = QLabel("三路原始 WAV，回声消除、降噪和自动增益均关闭。", objectName="secondary")
        line(*self.switches, self.raw_note)
        self.reference = combo([("lr", "左右独立 · 电脑"), ("pa", "右功放回采 · P4"), ("mix", "播放混音 · P4")])
        self.reference.setToolTip("左右独立使用 P4 同步的左右声道数字参考，由电脑处理。"
                                  "右功放硬件回采、左右播放混音由 P4 处理。")
        self.ref_label = QLabel("回声参考")
        self.fixed_ref = QLabel("左右独立 · 电脑", objectName="connected")
        self.fixed_ref.setToolTip(self.reference.toolTip())
        self.warning = caption()
        self.nlp_label = QLabel("残余抑制")
        self.nlp = combo([("voice", "人声优先"), ("balanced", "均衡"), ("music", "强抑制")])
        self.nlp.setToolTip("全双工 AEC 先跟踪延时并减去预测回声，再处理残余音乐。"
                            "建议从人声优先开始，强抑制可能同时削弱轻声说话。")
        self.nlp.setCurrentIndex(max(0, self.nlp.findData(self.settings.value("aecNlp", "voice"))))
        self.nlp.currentIndexChanged.connect(lambda: self.settings.setValue("aecNlp", self.nlp.currentData()))
        self.record_gain = combo([(0, "0 dB"), *[(db, f"+{db} dB") for db in (12, 18, 24, 30, 36)]])
        self.record_gain.setToolTip("板载与耳麦分别记忆上次增益。只放大主 WAV，带峰值限幅。原声副本不变。"
                                    "自动增益开启或录制原始通道时，固定录音增益为 0 dB。")
        self.preferred_db = self.saved_gain()
        self.record_gain.currentIndexChanged.connect(self.remember_gain)
        self.switches[0].toggled.connect(self.update_gain)
        self.switches[2].toggled.connect(self.update_gain)
        line(self.ref_label, self.reference, self.fixed_ref, self.nlp_label, self.nlp, None, "录音增益", self.record_gain)
        line(self.warning)
        self.readings = [QLabel(), QLabel()]
        for reading, color in zip(self.readings, Levels.colors):
            reading.setStyleSheet(f"color:{color}; font-weight:600;")
        self.lost = QLabel()
        line(*self.readings, None, self.lost)
        self.trace = Levels()
        layout.addWidget(self.trace, 1)
        self.location = caption()
        self.choose = QPushButton("选择目录")
        self.choose.clicked.connect(self.pick)
        self.show_folder = QPushButton("打开目录")
        self.show_folder.clicked.connect(self.open_folder)
        line("保存到", self.location, self.choose, self.show_folder)
        self.result = caption()
        self.open_pair = QPushButton("打开对照")
        self.open_pair.setToolTip("选择以前保存的主 WAV 或 _raw.wav。只检查配对和峰值，不自动播放。")
        self.open_pair.clicked.connect(self.choose_pair)
        self.main_wav = QPushButton("回放录音")
        self.raw_wav = QPushButton("回放原声")
        self.main_wav.clicked.connect(lambda: self.load_file("path"))
        self.raw_wav.clicked.connect(lambda: self.load_file("raw_path"))
        self.boost = combo([("auto", "自动匹配"), (0, "0 dB"), (12, "+12 dB"), (24, "+24 dB"), (36, "+36 dB")])
        self.boost.setToolTip("自动匹配按录音增益提升原声。若原声峰值限制了提升幅度，会相应降低主文件的回放音量。"
                              "选择 0 dB 可听两份文件的实际音量。回放不改写文件。")
        line(self.open_pair, self.result, "回放增益", self.boost, self.main_wav, self.raw_wav)
        self.message = caption()
        line(self.message)
        self.mode.currentIndexChanged.connect(self.show_mode)
        self.show_mode()

    def sync_input(self, state):
        # The board acknowledges the physical source separately from the
        # player's output selection. Change defaults only on a route edge.
        headset = bool(state.get("headset", False))
        if self.headset == headset:
            return
        self.headset = headset
        self.preferred_db = self.saved_gain()
        if headset:
            self.board_choice = (self.mode.currentData(), self.mic.currentData())
            mode, mic = "voice", "mic2"
        else:
            mode, mic = self.board_choice
        self.mic.setItemText(self.mic.findData("mic2"), "耳麦 MIC 4" if headset else "MIC 2")
        self.mic.setItemText(self.mic.findData("mix"), "MIC 1 与耳麦平均" if headset else "双麦平均")
        self.mode.setItemText(self.mode.findData("stereo"),
                              "双路立体声 · 48 kHz" if headset else "双麦立体声 · 48 kHz")
        self.mic.setCurrentIndex(self.mic.findData(mic))
        self.mode.setCurrentIndex(self.mode.findData(mode))
        self.show_mode()

    def show_mode(self):
        mode = self.mode.currentData()
        voice = mode == "voice"
        triple = mode == "triple"
        for control in (self.mic, self.switches[1], self.switches[2]):
            control.setVisible(voice)
        for control in (self.switches[0], self.switches[3], self.ref_label):
            control.setVisible(not triple)
        self.source.setVisible(not voice)
        second = "耳麦 MIC 4" if self.headset else "MIC 2"
        self.source.setText(f"MIC 1 / {second}" + (" / 右回采" if triple else ""))
        self.raw_note.setVisible(triple)
        self.reference.setVisible(voice)
        self.fixed_ref.setVisible(mode == "stereo")
        self.update_gain()

    def gain_allowed(self):
        mode = self.mode.currentData()
        return ((mode == "voice" and not self.switches[2].isChecked()) or
                (mode == "stereo" and self.switches[0].isChecked()))

    def gain_key(self):
        return "headsetRecordDb" if self.headset else "boardRecordDb"

    def saved_gain(self):
        default = 24 if self.headset else 36
        try:
            db = int(self.settings.value(self.gain_key(), default))
        except (TypeError, ValueError):
            return default
        return db if self.record_gain.findData(db) >= 0 else default

    def remember_gain(self):
        if self.gain_allowed():
            self.preferred_db = self.record_gain.currentData()
            self.settings.setValue(self.gain_key(), self.preferred_db)

    def update_gain(self):
        allowed = self.gain_allowed()
        self.record_gain.setEnabled(allowed and not self.active)
        # A mode that temporarily bypasses the fixed gain must not save 0 dB.
        prior = self.record_gain.blockSignals(True)
        self.record_gain.setCurrentIndex(self.record_gain.findData(self.preferred_db if allowed else 0))
        self.record_gain.blockSignals(prior)

    def pick(self):
        folder = QFileDialog.getExistingDirectory(self, "选择 WAV 保存目录", self.folder)
        if folder:
            self.folder = str(Path(folder))
            self.settings.setValue("recordFolder", self.folder)
            return True
        return False

    def open_folder(self):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(self.folder)):
            QMessageBox.warning(self, "无法打开目录", self.folder)

    def choose_pair(self):
        if self.reading_pair or self.link.snapshot()["rec"]["active"]:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "打开对照录音中的任一文件", self.folder, "WAV 录音 (*.wav)")
        if not path:
            return
        self.reading_pair = True
        self.open_pair.setEnabled(False)
        self.open_pair.setText("检查中…")
        for button in (self.action, self.main_wav, self.raw_wav):
            button.setEnabled(False)

        def read():
            try:
                result, error = inspect_pair(path), ""
            except (ValueError, OSError) as exc:
                result, error = None, str(exc)
            self.pair_ready.emit(result, error)

        QThreadPool.globalInstance().start(read)

    @Slot(object, str)
    def finish_pair(self, result, error):
        self.reading_pair = False
        self.open_pair.setText("打开对照")
        if error:
            QMessageBox.warning(self, "无法打开对照", error)
        elif not self.link.snapshot()["rec"]["active"]:
            self.saved_pair = result
            self.boost.setCurrentIndex(self.boost.findData("auto"))

    def load_file(self, key):
        state = self.link.snapshot()
        rec = self.saved_pair or state["rec"]
        if not self.reading_pair and not state["rec"]["active"] and rec[key]:
            gain = monitor_gain(rec, key == "raw_path", self.boost.currentData())
            self.replay.emit(Path(rec[key]), state["connected"], gain)

    def stop(self):
        if self.link.snapshot()["rec"]["active"] and not self.stopping:
            self.stopping = True
            self.action.setEnabled(False)
            self.link.stop_record()

    def options(self):
        mode = self.mode.currentData()
        aec, ns, agc, compare = (b.isChecked() for b in self.switches)
        if mode == "triple":
            return False, False, False, False, "pa"
        if mode == "stereo":
            return aec, False, False, aec and compare, "lr"
        return aec, ns, agc, compare, self.reference.currentData()

    def toggle(self):
        if self.active:
            self.stop()
            return
        if not self.link.snapshot().get("input_ready", True):
            return
        if not self.folder and not self.pick():
            return
        # The modal directory picker can span a disconnect or route change.
        state = self.link.snapshot()
        if not state["connected"] or not state.get("input_ready", True):
            return
        self.sync_input(state)
        mode = self.mode.currentData()
        options = self.options()
        nlp = self.nlp.currentData() if options[0] and options[-1] == "lr" else None
        record_db = self.record_gain.currentData() if self.gain_allowed() else 0
        try:
            self.link.start_record(self.folder, mode, self.mic.currentData(), *options,
                                   nlp=nlp, record_db=record_db)
        except (OSError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "无法开始录音", str(exc))
            return
        self.last_mode = mode
        self.last_signal = self.signal_label()
        self.saved_pair = None
        self.last_aec = options[0]
        if not self.headset:
            self.settings.setValue("recordMode", mode)
        self.trace.points.clear()
        self.trace.update()
        self.action.setEnabled(False)

    def signal_label(self):
        if self.mode.currentData() != "voice":
            return "双路较高值" if self.headset else "双麦较高值"
        return self.mic.currentText() if self.headset else "录音"

    def aec_note(self, rec, aec, reference, muted, headphones, bias_off):
        if bias_off and not self.headset:
            return "双麦偏置已关，麦克风可能没有信号。", True
        if bias_off and (self.mode.currentData() != "voice" or self.mic.currentData() != "mic2"):
            return "板载偏置已关，MIC 1 可能无声。耳麦 MIC 4 独立供电。", True
        if not aec:
            return "AEC 已关闭", False
        if muted:
            return "AEC 已选，输出已静音，无法测试扬声器回声。", True
        if headphones:
            return "耳机输出时没有扬声器参考。录音仍可继续，测试 AEC 请切换到扬声器。", True
        if not rec["active"]:
            return "AEC 已选，录音时请同步播放音乐。", False
        if rec["ref_level"] <= -96 or "等待" in rec.get("aec_state", ""):
            return "AEC 等待播放参考，请播放音乐。", True
        status = rec.get("aec_state") or "已收到播放参考"
        return f"AEC · {status}", False

    def sync(self, state, selected, muted, headphones, bias_off):
        rec = state["rec"]
        active = self.active = rec["active"]
        ready = state.get("input_ready", True)
        if not active:
            self.stopping = False
            if ready or not state["connected"]:
                self.sync_input(state)
        mode = self.mode.currentData()
        voice = mode == "voice"
        triple = mode == "triple"
        aec, _, _, compare, reference = self.options()
        live = state["connected"]
        self.elapsed.setVisible(active or selected)
        self.action.setVisible(active or selected)
        self.action.setEnabled(not self.stopping and (active or (live and ready and not self.reading_pair)))
        self.action.setText("正在保存…" if self.stopping else "■  停止录音" if active else "●  开始录音")
        m, s = divmod(int(rec["seconds"]), 60)
        self.elapsed.setText(f"{'录音中  ' if active else ''}{m:02}:{s:02}")
        if active:
            self.trace.append(rec)
        if not selected:
            return

        for control in (self.mode, self.mic, self.reference, self.choose, *self.switches):
            control.setEnabled(not active)
        self.record_gain.setEnabled(not active and self.gain_allowed())
        self.reference.setEnabled(not active and aec)
        self.nlp.setVisible(not triple and reference == "lr")
        self.nlp_label.setVisible(not triple and reference == "lr")
        self.nlp.setEnabled(not active and aec)
        self.switches[3].setEnabled(not active and (voice or aec))
        note, alert = self.aec_note(rec, aec, reference, muted, headphones, bias_off)
        if live and not ready and not active:
            note, alert = "正在切换录音输入，信号稳定后即可开始。", False
        elif triple and not bias_off:
            note = "右功放已关闭，无回采参考。" if muted or headphones else "扬声器播放时才有右功放回采。"
            alert = False
        text_with_tip(self.warning, note)
        update_color(self.warning, alert)

        # A control change after stopping should not relabel the previous take.
        displayed_voice = self.last_mode == "voice" if rec["seconds"] else voice
        signal = self.last_signal if rec["seconds"] and self.last_signal else self.signal_label()
        using_aec = self.last_aec if rec["seconds"] else aec
        ref = "参考" if using_aec or displayed_voice else "右回采"
        if self.saved_pair:
            for label, key, name in zip(self.readings, ("main_peak", "raw_peak"), ("主 WAV", "原声")):
                peak = self.saved_pair[key]
                value = f"{20 * log10(peak / 32768):.1f} dBFS" if peak else "静音"
                label.setText(f"● {name}峰值  {value}")
                label.setToolTip("所选历史文件的最高采样峰值。")
        elif not active and rec["seconds"]:
            # The last 10 ms often contain silence. Show the whole saved track.
            name = "耳麦" if "耳麦" in signal else "主 WAV"
            peak = rec["main_peak"]
            rms_text = f"{rec['file_level']:.1f} dBFS" if peak else "静音"
            peak_text = f"{20 * log10(peak / 32768):.1f} dBFS" if peak else "—"
            self.readings[0].setText(f"● {name} 整段 RMS  {rms_text}")
            self.readings[1].setText(f"● 峰值  {peak_text}" + ("  接近满幅" if peak >= 32500 else ""))
            self.readings[0].setToolTip("主 WAV 所有声道的整段平均功率，包含静音段。三路诊断包含右回采。")
            self.readings[1].setToolTip("主 WAV 所有声道的最高采样峰值。接近 0 dBFS 时请降低增益。")
        else:
            for label, name, key in zip(self.readings, (signal, ref), ("level", "ref_level")):
                value = f"{rec[key]:.1f}" if rec["seconds"] else "—"
                label.setText(f"● {name}  {value} dBFS")
            self.readings[0].setToolTip("录音时显示当前 10 毫秒的麦克风电平。")
            self.readings[1].setToolTip("当前播放参考或右功放回采电平。")
        self.lost.setText(f"丢包  {rec['lost']}")
        update_color(self.lost, bool(rec["lost"]))
        text_with_tip(self.location, self.folder or "首次录音时选择保存目录")
        self.show_folder.setEnabled(bool(self.folder))
        self.open_pair.setEnabled(not active and not self.reading_pair)
        take = self.saved_pair or rec
        path = take["path"]
        text_with_tip(self.result, Path(path).name if path else "按时间自动命名 WAV 文件")
        self.result.setToolTip(path or self.result.text())
        for control, key, title in ((self.main_wav, "path", "录音"), (self.raw_wav, "raw_path", "原声")):
            control.setEnabled(not active and not self.reading_pair and bool(take[key]))
            control.setToolTip(take[key])
            control.setText(("回放" if live else "载入") + title)
        if self.saved_pair:
            setting = self.boost.currentData()
            main, raw = (20 * log10(monitor_gain(take, r, setting)) for r in (False, True))
            text_with_tip(self.message, f"历史对照  ·  {take['seconds']:.2f} 秒  ·  录音增益 +{take['record_db']} dB"
                          f"  ·  回放录音 {main:+.1f} dB  /  原声 {raw:+.1f} dB")
            update_color(self.message, False)
            return
        info = rec["error"] or rec["status"]
        if not rec["error"]:
            if not active and path and self.last_aec and rec.get("aec_state"):
                info += "  ·  AEC " + ("已处理" if rec.get("had_reference") else "未收到播放参考")
            if rec.get("record_db"):
                info += f"  ·  主文件 +{rec['record_db']} dB"
            if rec["raw_path"]:
                info += "  ·  原声单独保存，不加增益。"
            elif not active and not path and info in ("", "未录音"):
                info = ("另存原声已开启，将同时保存两份 WAV。"
                        if compare else "本次将保存一份 WAV。")
        text_with_tip(self.message, info)
        update_color(self.message, bool(rec["error"]))
