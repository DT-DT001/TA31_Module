"""AC101B desktop audio console. All serial I/O lives in link.py."""

import json
import math
import sys
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QButtonGroup, QComboBox, QFileDialog, QFrame, QHBoxLayout,
    QInputDialog, QLabel, QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QSlider, QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from decoder import Decoder
from diagnostics import Diagnostics
import echo  # Load FFT libraries before playback starts, outside the serial lock.
from link import Link, ports
from recorder_ui import Recorder
from style import STYLE

FREQS = (63, 125, 250, 500, 1000, 2000, 4000, 8000, 12000, 16000)
PRESETS = {
    "平直": [0] * 10,
    "人声清晰": [-3, -2, -1, 0, 2, 3, 2, 0, -1, -1],
    "低频增强": [4, 3, 2, 0, -1, -1, 0, 0, 0, 0],
    "柔和": [1, 2, 1, 0, 0, -1, -2, -3, -3, -3],
}
CENTER = Qt.AlignmentFlag.AlignCenter


def label(text, name="", centered=False):
    widget = QLabel(text, objectName=name, textFormat=Qt.TextFormat.PlainText)
    if centered:
        widget.setAlignment(CENTER)
    return widget


def button(text, action=None, name="", check=False):
    widget = QPushButton(text, objectName=name, checkable=check)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    if action:
        widget.clicked.connect(action)
    return widget


def row(*items, space=8):
    layout = QHBoxLayout()
    layout.setSpacing(space)
    for item in items:
        if item is None:
            layout.addStretch()
        else:
            layout.addWidget(item, int(item.objectName() in {"status", "track"}))
    return layout


def panel(name="panel", horizontal=False):
    box = QFrame(objectName=name)
    layout = QHBoxLayout(box) if horizontal else QVBoxLayout(box)
    layout.setContentsMargins(18, 15, 18, 15)
    layout.setSpacing(10)
    return box, layout


def icon(kind):
    pixmap = QPixmap(96, 96)
    pixmap.fill(Qt.GlobalColor.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#153342"))
    if kind == "play":
        p.drawPolygon(QPolygonF([QPointF(25, 9), QPointF(87, 48), QPointF(25, 87)]))
    elif kind == "pause":
        for x in (19, 56):
            p.drawRoundedRect(x, 13, 21, 70, 5, 5)
    elif kind == "stop":
        p.setBrush(QColor("#dcebf2"))
        p.drawRoundedRect(18, 18, 60, 60, 8, 8)
    else:
        p.drawRoundedRect(0, 0, 96, 96, 24, 24)
        p.setBrush(QColor("#5ae1c4"))
        for i, h in enumerate((22, 47, 68, 35, 19)):
            p.drawRoundedRect(15 + i * 14, (96 - h) // 2, 10, h, 5, 5)
    p.end()
    return QIcon(pixmap)


def estimate(bands):
    """Ideal RBJ peaking EQ, Q=1.4. Interpolate logarithmically between knob positions."""
    stages = []
    for f, db in zip(FREQS, bands):
        if db:
            a = 10 ** (db / 40)
            w = math.tau * f / 48000
            alpha = math.sin(w) / 2.8
            stages.append((-2 * math.cos(w), alpha * a, alpha / a))
    points = []
    for n in range(181):
        i = min(n // 20, 8)
        freq = FREQS[i] * (FREQS[i + 1] / FREQS[i]) ** (n / 20 - i)
        w = math.tau * freq / 48000
        cosine, sine = 2 * math.cos(w), 2 * math.sin(w)
        db = 0.0
        for b1, num, den in stages:
            real = (cosine + b1) ** 2
            db += 10 * math.log10((real + (num * sine) ** 2) / (real + (den * sine) ** 2))
        points.append(db)
    return points


class Response(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(80)
        self.setMaximumHeight(150)
        self.points = estimate(PRESETS["平直"])

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QColor("#f3f8f9"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(self.rect(), 8, 8)
        w, h = self.width(), self.height()
        start = 33 + (w - 33) / 20
        step = (w - 33) / 10
        for i in range(10):
            p.setPen(QColor("#e0ebee"))
            x = round(start + step * i)
            p.drawLine(x, 8, x, h - 8)
        font = p.font()
        font.setPixelSize(11)
        p.setFont(font)
        scale = max(12, math.ceil(max(map(abs, self.points))))
        for db in [scale, 0, -scale]:
            y = h / 2 - (h / 2 - 11) * db / scale
            p.setPen(QColor("#647f8b"))
            p.drawText(QRectF(0, y - 10, 32, 20), CENTER, f"{db:+}" if db else "0")
            p.setPen(QColor("#b5d3d7" if not db else "#e0ebee"))
            p.drawLine(33, round(y), w - 10, round(y))
        path = QPainterPath()
        for i, db in enumerate(self.points):
            point = QPointF(start + i * step / 20, h / 2 - (h / 2 - 11) * db / scale)
            if i:
                path.lineTo(point)
            else:
                path.moveTo(point)
        p.strokePath(path, QPen(QColor("#07867c"), 2.2))
        path.lineTo(start + 9 * step, h - 4)
        path.lineTo(start, h - 4)
        shade = QLinearGradient(0, 0, 0, h)
        shade.setColorAt(0, QColor(54, 194, 169, 115))
        shade.setColorAt(1, QColor(54, 194, 169, 0))
        p.fillPath(path, shade)
        p.setBrush(QColor("#ffffff"))
        p.setPen(QPen(QColor("#128578"), 2))
        for i, db in enumerate(self.points[::20]):
            p.drawEllipse(QPointF(start + step*i, h / 2 - (h / 2 - 11) * db / scale), 3.5, 3.5)


class MicGain(QSpinBox):
    # AC101B analog PGA settings below 10 dB are non-uniform.
    supported = [0, 6, *range(9, 31)]

    def __init__(self):
        super().__init__(minimum=0, maximum=30)
        self.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.PlusMinus)
        self.setKeyboardTracking(False)
        self.editingFinished.connect(self.snap)
        self.setToolTip("麦克风模拟增益支持 0、6、9 至 30 dB。")

    def snap(self):
        self.setValue(min(self.supported, key=lambda gain: abs(gain - self.value())))

    def stepBy(self, steps):
        self.snap()
        index = self.supported.index(self.value()) + steps
        self.setValue(self.supported[max(0, min(index, len(self.supported) - 1))])


class Meter(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumWidth(70)
        self.setFixedHeight(13)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.level = -96

    def paintEvent(self, _event):
        p = QPainter(self)
        for i in range(24):
            color = "#e4ebee"
            if self.level > -96 + i * 4:
                color = "#13a28e" if i < 20 else "#e7a12c" if i < 23 else "#e56950"
            p.fillRect(QRectF(i * self.width()/24, 0, self.width()/24 - 1, 13), QColor(color))


def clock(seconds):
    m, s = divmod(max(0, int(seconds)), 60)
    return f"{m:02}:{s:02}"


class Console(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("AC101B 音频控制台 · 全双工 AEC")
        self.setWindowIcon(icon("logo"))
        self.setAcceptDrops(True)
        self.link = Link()
        self.play_after_decode = False
        self.decoder = Decoder(self)
        self.decoder.ready.connect(self.loaded)
        self.decoder.failed.connect(self.decode_error)
        self.decoder.progress.connect(lambda n: self.track.setText(f"正在解码  {n}%   ·   {self.path.name}"))
        self.settings = QSettings("AC101B", "AudioConsole")
        self.diag = None
        self.pending_headset_test = False
        self.presets_db = dict(PRESETS)
        try:
            saved = json.loads(self.settings.value("presets", "{}"))
            if isinstance(saved, dict):
                for name, gains in saved.items():
                    if (name not in (*PRESETS, "自定义") and 1 <= len(name) <= 20 and
                            isinstance(gains, list) and len(gains) == 10 and
                            all(type(v) is int and -9 <= v <= 9 for v in gains)):
                        self.presets_db[name] = gains
        except (TypeError, ValueError):
            pass
        self.connected = False
        self.filename = ""
        self.pending = QTimer(self, interval=80, singleShot=True)
        self.pending.timeout.connect(self.apply)
        view = QScrollArea(widgetResizable=True)
        self.setCentralWidget(view)
        canvas = QWidget(objectName="workspace")
        layout = QVBoxLayout(canvas)
        layout.setContentsMargins(20, 16, 20, 12)
        layout.setSpacing(14)
        layout.addLayout(self.header())
        left = QVBoxLayout()
        left.setSpacing(14)
        left.addWidget(self.output_panel())
        left.addWidget(self.input_panel())
        main = QHBoxLayout()
        main.setSpacing(14)
        main.addLayout(left, 35)
        main.addWidget(self.tools_panel(), 65)
        layout.addLayout(main, 1)
        layout.addWidget(self.player())
        self.indicator = label("离线", "secondary")
        self.status = label("", "status")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.drops = label("", "secondary")
        layout.addLayout(row(self.indicator, self.status, self.drops))
        view.setWidget(canvas)
        self.restore()
        self.pages.currentChanged.connect(self.update_state)
        self.update_state()
        self.poll = QTimer(self, interval=80)
        self.poll.timeout.connect(self.update_state)
        self.poll.start()
        available = self.screen().availableGeometry()
        self.resize(min(1090, available.width() - 36), min(731, available.height() - 54))

    def header(self):
        logo = label("")
        logo.setPixmap(self.windowIcon().pixmap(39, 39))
        self.port = QComboBox()
        self.port.setMinimumWidth(103)
        self.refresh = button("刷新", self.scan)
        self.connect_btn = button("连接设备", self.toggle_connection, "connect")
        self.connect_btn.setMinimumWidth(100)
        self.scan()
        return row(logo, label("AC101B", "brand"), label("音频控制台", "heading"),
                   None, button("硬件诊断", self.diagnose), label("ESP32-P4", "secondary"),
                   self.port, self.refresh, self.connect_btn, space=10)

    def diagnose(self):
        if self.diag is None:
            self.diag = Diagnostics(self, self.link)
        self.diag.showNormal()
        self.diag.raise_()
        self.diag.activateWindow()

    def output_panel(self):
        box, layout = panel()
        self.mute = button("静音", self.apply, "mute", True)
        layout.addLayout(row(label("输出", "heading"), None, self.mute))
        self.output = QButtonGroup(self)
        route = QHBoxLayout()
        for i, name in enumerate(["扬声器", "耳机"]):
            b = button(name, self.change_route, check=True)
            self.output.addButton(b, i)
            route.addWidget(b)
        layout.addLayout(route)
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setRange(-60, -6)
        self.volume.setFixedHeight(26)
        self.volume.setToolTip("连接和切换时扬声器最高 −20 dB，耳机最高 −36 dB。\n两路另有 12 dB 保护衰减，EQ 提升时自动留出余量。")
        self.volume_text = label("", "number")
        self.volume_text.setFixedWidth(54)
        self.volume_text.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(row(label("音量"), self.volume, self.volume_text))
        self.volume.valueChanged.connect(self.changed)
        self.tones = []
        for text, ch in (("左", "L"), ("双声道", "LR"), ("右", "R")):
            b = button(text, lambda _, channel=ch: self.link.tone(channel))
            b.setToolTip("暂停音乐并播放 0.8 秒 1 kHz 测试音。")
            self.tones.append(b)
        layout.addLayout(row(label("测试音"), *self.tones))
        return box

    def input_panel(self):
        box, layout = panel()
        self.input_source = QComboBox()
        self.input_source.addItems(["板载 MIC 2", "耳麦 MIC 4"])
        self.input_source.setToolTip("第二路共用 ADC2 和增益。选择耳麦不改变音频输出。")
        self.input_source.currentIndexChanged.connect(self.change_input)
        self.headset_test = button("耳麦测试", self.test_headset)
        self.headset_test.setToolTip("暂停播放并切到 CTIA 四段耳麦。先安静 1 秒，再说话 5 秒。只测电平，不录音。")
        layout.addLayout(row(label("第二路"), self.input_source, None, self.headset_test))
        layout.addLayout(row(label("输入电平", "heading"), label("dBFS", "secondary"),
                             None, label("增益 / dB", "secondary")))
        self.input_names = []
        self.meters, self.readings, self.gains = [], [], []
        for i, name in enumerate(("MIC 1", "MIC 2", "右回采")):
            mic = label(name)
            mic.setFixedWidth(49)
            self.input_names.append(mic)
            meter, reading = Meter(), label("—", "freq", True)
            reading.setFixedWidth(38)
            self.meters.append(meter)
            self.readings.append(reading)
            if i < 2:
                gain = MicGain()
                gain.valueChanged.connect(self.changed)
                self.gains.append(gain)
            else:
                gain = label("固定", "secondary", True)
            gain.setFixedWidth(60)
            layout.addLayout(row(mic, meter, reading, gain, space=6))
        self.bias = QComboBox()
        self.bias.addItems(["关闭", "1.88 V", "2.09 V", "2.33 V", "2.50 V"])
        saved = self.bias.findText(str(self.settings.value("boardMicBias", "2.50 V")))
        self.bias.setCurrentIndex(saved if saved >= 0 else self.bias.findText("2.50 V"))
        self.bias.setToolTip("U1、U2 共用 MBIAS。记住上次选择，包括关闭。耳麦使用独立的 2.09 V 偏置。")
        self.bias.currentTextChanged.connect(self.change_bias)
        layout.addLayout(row(label("板载麦偏置"), None, self.bias))
        self.input_note = label("", "secondary")
        layout.addWidget(self.input_note)
        return box

    def change_bias(self, value):
        self.settings.setValue("boardMicBias", value)
        self.apply()

    def select_input(self, headset):
        self.input_source.blockSignals(True)
        self.input_source.setCurrentIndex(int(headset))
        self.input_source.blockSignals(False)

    def change_input(self):
        self.pending_headset_test = False
        self.apply()
        self.update_state()

    def test_headset(self):
        if not self.headset_test.isEnabled():
            return
        self.play_after_decode = False
        self.link.pause()
        self.select_input(True)
        self.apply()
        self.diagnose()
        self.pending_headset_test = True
        self.tabs.button(1).setChecked(True)
        self.pages.setCurrentIndex(1)
        self.update_state()

    def sync_input(self, state):
        live = state["connected"]
        ready = live and state["input_ready"]
        headset = live and state["headset"]
        supported = state["headset_supported"]
        recording = state["rec"]["active"]
        if not live:
            self.select_input(False)
        if self.pending_headset_test:
            if not (live and supported and self.diag.isVisible() and
                    self.input_source.currentIndex() == 1 and not recording):
                self.pending_headset_test = False
            elif ready and headset and state["config_ok"]:
                self.pending_headset_test = not self.diag.begin()
        testing = self.diag is not None and self.diag.start is not None and not self.diag.finished
        can_switch = ready and supported and not recording
        self.input_source.setEnabled(can_switch)
        self.headset_test.setEnabled(can_switch and not self.pending_headset_test and not testing)
        self.input_names[1].setText("耳麦" if headset else "MIC 2")
        if not live:
            note = "连接设备后可测试 CTIA 四段耳麦。"
        elif not ready:
            note = "正在配置输入，等待麦克风偏置稳定…"
        elif not supported:
            note = "耳麦测试需更新 ESP32-P4 固件。"
        elif recording:
            note = "录音中，停止录音后可切换第二路。"
        elif self.bias.currentIndex() == 0:
            note = "板载偏置已关，耳麦独立供电。" if headset else "板载麦偏置已关，请选电压恢复拾音。"
        elif headset:
            note = "耳麦独立偏置 2.09 V，使用第二路增益。"
        else:
            note = "回采来自右功放，仅扬声器模式有效。"
        self.input_note.setText(note)
        for meter, text, db in zip(self.meters, self.readings, state["levels"]):
            meter.level = db if ready else -96
            meter.update()
            text.setText(f"{db:.1f}" if ready and db > -96 else "—")

    def tools_panel(self):
        box, layout = panel()
        self.pages = QStackedWidget()
        self.pages.addWidget(self.eq_panel())
        self.recorder = Recorder(self.link, self.settings)
        self.recorder.replay.connect(self.decode)
        self.pages.addWidget(self.recorder)
        self.tabs = QButtonGroup(self)
        for i, text in enumerate(("均衡器", "录音与降噪")):
            self.tabs.addButton(button(text, name="tab", check=True), i)
        self.tabs.button(0).setChecked(True)
        self.tabs.idClicked.connect(self.pages.setCurrentIndex)
        layout.addLayout(row(*self.tabs.buttons(), None, self.recorder.elapsed, self.recorder.action))
        layout.addWidget(self.pages, 1)
        return box

    def eq_panel(self):
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setSpacing(10)
        layout.setContentsMargins(0, 0, 0, 0)
        self.presets = QComboBox()
        self.presets.addItems([*self.presets_db, "自定义"])
        self.presets.setFixedWidth(103)
        self.presets.activated.connect(self.choose_preset)
        manage = button("预设")
        menu = QMenu(manage)
        menu.addAction("另存当前 EQ…", self.save_preset)
        menu.addAction("删除已存预设…", self.delete_preset)
        manage.setMenu(menu)
        self.bypass = button("旁通", self.changed, "bypass", True)
        self.bypass.setToolTip("开启旁通时，芯片跳过均衡器并保留当前参数。")
        layout.addLayout(row(label("预估频响 / dB", "secondary"),
                             None, self.presets, manage, button("归零", lambda: self.set_bands([0]*10)),
                             self.bypass))
        self.response = Response()
        self.response.setToolTip("理论相对增益，Q = 1.4。未计入防削波衰减、功放及扬声器响应。")
        layout.addWidget(self.response, 2)
        self.bands, self.band_numbers = [], []
        sliders = QHBoxLayout()
        sliders.setSpacing(0)
        units = QVBoxLayout()
        units.addWidget(label("dB", "secondary", True))
        units.addStretch()
        units.addWidget(label("Hz", "secondary", True))
        fixed = QWidget()
        fixed.setFixedWidth(33)
        fixed.setLayout(units)
        units.setContentsMargins(0, 0, 0, 0)
        sliders.addWidget(fixed)
        for freq in FREQS:
            cell = QVBoxLayout()
            cell.setSpacing(5)
            number = label("0", "number", True)
            slider = QSlider(Qt.Orientation.Vertical)
            slider.setRange(-9, 9)
            slider.setPageStep(1)
            slider.setMinimumHeight(93)
            slider.valueChanged.connect(self.changed)
            slider.setAccessibleName(f"{freq} Hz")
            self.band_numbers.append(number)
            self.bands.append(slider)
            cell.addWidget(number)
            cell.addWidget(slider, 1, Qt.AlignmentFlag.AlignHCenter)
            cell.addWidget(label(str(freq) if freq < 1000 else f"{freq//1000}k", "freq", True))
            sliders.addLayout(cell, 1)
        layout.addLayout(sliders, 3)
        return box

    def player(self):
        box, layout = panel("player", True)
        layout.setSpacing(15)
        self.play_icons = [icon("play"), icon("pause")]
        self.play = button("", self.toggle_play, "play")
        self.play.setFixedSize(46, 46)
        self.play.setIconSize(QSize(22, 22))
        self.stop = button("", self.stop_playback, "stop")
        self.stop.setIcon(icon("stop"))
        self.stop.setFixedSize(36, 36)
        self.stop.setToolTip("停止播放，录音继续")
        self.stop.setAccessibleName("停止播放")
        self.track = label("打开音乐或将文件拖到窗口", "track")
        self.track.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.seek = QSlider(Qt.Orientation.Horizontal, objectName="seek")
        self.seek.setMinimumHeight(18)
        self.seek.setTracking(False)
        self.seek.setPageStep(5000)
        self.seek.valueChanged.connect(lambda ms: self.link.seek(ms / 1000))
        self.time = label("00:00 / 00:00", "time")
        middle = QVBoxLayout()
        middle.setSpacing(3)
        middle.addLayout(row(self.track, self.time))
        middle.addWidget(self.seek)
        layout.addWidget(self.play)
        layout.addWidget(self.stop)
        layout.addLayout(middle, 1)
        layout.addWidget(button("打开音乐", self.browse, "browse"))
        return box

    def scan(self):
        last = self.port.currentText() or self.settings.value("port", "")
        self.port.clear()
        self.port.addItems(ports())
        self.port.setCurrentText(last)
        self.port.setPlaceholderText("无串口")
        if self.port.count() and self.port.currentIndex() < 0:
            self.port.setCurrentIndex(0)
        self.connect_btn.setEnabled(self.port.count() > 0)

    def close_link(self):
        self.play_after_decode = False
        self.recorder.stop()
        self.link.disconnect()

    def toggle_connection(self):
        if self.connected:
            self.close_link()
        else:
            self.change_route()
            self.settings.setValue("port", self.port.currentText())
            self.link.connect(self.port.currentText())
        self.update_state()

    def change_route(self):
        self.volume.setValue(min(self.start_volume(), self.volume.value()))
        self.apply()

    def start_volume(self):
        return -36 if self.output.checkedId() == 1 else -20

    def choose_preset(self):
        values = self.presets_db.get(self.presets.currentText())
        if values:
            self.set_bands(values)

    def store_presets(self):
        custom = {k: v for k, v in self.presets_db.items() if k not in PRESETS}
        self.settings.setValue("presets", json.dumps(custom, ensure_ascii=False))
        self.presets.clear()
        self.presets.addItems([*self.presets_db, "自定义"])
        self.changed()

    def save_preset(self):
        name, ok = QInputDialog.getText(self, "另存 EQ", "预设名称（最多 20 个字符）")
        if not ok:
            return
        name = name.strip()
        if not name or len(name) > 20 or name in (*PRESETS, "自定义"):
            QMessageBox.warning(self, "名称无效", "请填写 1 至 20 个字符，并避开内置预设名称。")
            return
        if name in self.presets_db and QMessageBox.question(
                self, "覆盖预设", f"确定替换「{name}」的十段增益？") != QMessageBox.StandardButton.Yes:
            return
        self.presets_db[name] = [slider.value() for slider in self.bands]
        self.store_presets()
        self.presets.setCurrentText(name)

    def delete_preset(self):
        names = [name for name in self.presets_db if name not in PRESETS]
        if not names:
            QMessageBox.information(self, "管理预设", "尚未保存自定义预设。")
            return
        name, ok = QInputDialog.getItem(self, "删除预设", "确定后删除所选预设，保留当前增益。", names, 0, False)
        if ok:
            del self.presets_db[name]
            self.store_presets()

    def set_bands(self, values):
        for slider, db in zip(self.bands, values):
            slider.blockSignals(True)
            slider.setValue(db)
            slider.blockSignals(False)
        self.changed()

    def restore(self):
        get = self.settings.value
        self.output.button(int(get("headphones", False, type=bool))).setChecked(True)
        for i, spin in enumerate(self.gains):
            spin.setValue(get(f"mic{i}", 24, type=int))
            spin.snap()
        self.bypass.setChecked(get("bypass", False, type=bool))
        self.volume.setValue(self.start_volume())
        self.set_bands([get(f"eq{i}", 0, type=int) for i in range(10)])

    def changed(self):
        values = [slider.value() for slider in self.bands]
        self.volume_text.setText(f"{self.volume.value()} dB")
        if self.presets_db.get(self.presets.currentText()) != values:
            self.presets.setCurrentText(next((k for k, v in self.presets_db.items() if values == v), "自定义"))
        self.presets.setToolTip(self.presets.currentText())
        for readout, db in zip(self.band_numbers, values):
            readout.setText(f"{db:+d}" if db else "0")
        self.response.points = estimate([0] * 10 if self.bypass.isChecked() else values)
        self.response.update()
        self.pending.start()

    def apply(self):
        self.pending.stop()
        state = self.link.snapshot()
        if not state["headset_supported"] or state["rec"]["active"]:
            self.select_input(state["headset"])
        try:
            self.link.set_config(
                "hp" if self.output.checkedId() == 1 else "spk",
                self.volume.value(), self.mute.isChecked(), self.gains[0].value(), self.gains[1].value(),
                not self.bypass.isChecked(), [slider.value() for slider in self.bands], self.bias.currentIndex(),
                headset=self.input_source.currentIndex() == 1,
            )
        except (RuntimeError, ValueError):
            # A USB disconnect can race the snapshot above. Preserve validation
            # failures whenever the connection is still active.
            if self.link.snapshot()["connected"]:
                raise
            self.select_input(False)

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择音乐", self.settings.value("directory", ""),
            "音频 (*.wav *.mp3 *.flac *.m4a *.aac *.wma);;所有文件 (*)",
        )
        if path:
            self.decode(Path(path))

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.decode(Path(event.mimeData().urls()[0].toLocalFile()))
        event.acceptProposedAction()

    def stop_playback(self):
        self.play_after_decode = False
        self.link.stop()

    def decode(self, path, autoplay=False, gain=1.0):
        self.path = path
        self.play_after_decode = autoplay
        self.replay_gain = gain
        self.link.stop()
        self.track.setText(f"正在解码   ·   {path.name}")
        self.decoder.open(path)
        self.update_state()

    def loaded(self, pcm):
        self.link.load(pcm, self.replay_gain)
        self.settings.setValue("directory", str(self.path.parent))
        self.filename = self.path.name
        db = round(20 * math.log10(self.replay_gain), 1)
        gain = f"{db:+.1f} dB   ·   " if db else ""
        self.track.setText(gain + self.filename)
        self.track.setToolTip(str(self.path))
        if self.play_after_decode:
            self.play_after_decode = False
            self.link.play()
        self.update_state()

    def decode_error(self, message):
        self.play_after_decode = False
        self.track.setText(self.filename or "打开音乐或将文件拖到窗口")
        QMessageBox.warning(self, "无法打开音乐", message)

    def toggle_play(self):
        if self.link.snapshot()["playing"]:
            self.link.pause()
        else:
            self.link.play()

    def update_state(self):
        state = self.link.snapshot()
        live = state["connected"]
        if live != self.connected:
            self.connected = live
            if live:
                self.change_route()
            else:
                self.play_after_decode = False
            self.port.setEnabled(not live)
            self.refresh.setEnabled(not live)
            self.connect_btn.setText("断开连接" if live else "连接设备")
            self.connect_btn.setObjectName("disconnect" if live else "connect")
            self.indicator.setText("● 在线" if live else "离线")
            self.indicator.setObjectName("connected" if live else "secondary")
            for widget in (self.indicator, self.connect_btn):
                widget.style().unpolish(widget)
                widget.style().polish(widget)
        message = state["status"]
        if message == "未连接":
            message = "连接 ESP32-P4 后可播放音乐和测试音。"
        self.recorder.sync(state, self.pages.currentIndex() == 1, self.mute.isChecked(),
                           self.output.checkedId() == 1, self.bias.currentIndex() == 0)
        if live and self.pages.currentIndex() == 0 and state["rec"]["error"]:
            message = state["rec"]["error"]
        self.status.setText(message)
        self.status.setToolTip(message)
        self.drops.setText("播放  48 kHz   /   16 bit   /   立体声      "
                           f"缓冲欠载  {state['underruns']}     CRC 错误  {state['crc_errors']}")
        for b in self.tones:
            b.setEnabled(live and not self.mute.isChecked())
        self.sync_input(state)
        ready = not self.decoder.audio and state["duration"] > 0
        self.play.setEnabled(live and ready)
        self.stop.setEnabled(live)
        self.seek.setEnabled(ready)
        self.play.setIcon(self.play_icons[int(state["playing"])])
        self.play.setToolTip("暂停" if state["playing"] else "播放")
        self.play.setAccessibleName(self.play.toolTip())
        if not self.seek.isSliderDown():
            self.seek.blockSignals(True)
            self.seek.setMaximum(round(state["duration"] * 1000))
            self.seek.setValue(round(state["position"] * 1000))
            self.seek.blockSignals(False)
        elapsed = self.seek.sliderPosition() / 1000
        if self.seek.sliderPosition() == self.seek.maximum():
            elapsed = round(elapsed)
        self.time.setText(f"{clock(elapsed)} / {clock(round(state['duration']))}")

    def closeEvent(self, event):
        self.poll.stop()
        self.pending.stop()
        self.decoder.cancel()
        self.close_link()
        self.settings.setValue("headphones", self.output.checkedId() == 1)
        self.settings.setValue("bypass", self.bypass.isChecked())
        for i, slider in enumerate(self.bands):
            self.settings.setValue(f"eq{i}", slider.value())
        for i, spin in enumerate(self.gains):
            self.settings.setValue(f"mic{i}", spin.value())
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = Console()
    window.show()
    if len(sys.argv) == 2 and Path(sys.argv[1]).is_file():
        QTimer.singleShot(0, lambda: window.decode(Path(sys.argv[1])))
    sys.exit(app.exec())
