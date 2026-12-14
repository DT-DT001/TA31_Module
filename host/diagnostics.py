"""Read-only diagnostics using the bridge's reported RMS levels, not raw PCM."""
import time
from collections import deque
from statistics import median

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)


REGISTERS = {
    0x00: "芯片 ID", 0x04: "模拟供电", 0x07: "麦克风偏置", 0x09: "DAC 模拟",
    0x0B: "线路输出", 0x19: "耳机输出", 0x26: "MIC 1 增益", 0x2A: "MIC 2 增益",
    0x2E: "回采增益", 0x30: "I²S 控制", 0x34: "帧格式", 0x3C: "发送映射",
    0x60: "采样分频", 0x61: "ADC 数字", 0x78: "耳机检测", 0x81: "DAC 数字",
    0x85: "左音量", 0x86: "右音量", 0x87: "EQ 使能",
}
SECONDS = 6


class History(QWidget):
    """One vertical bar per 50 ms interval. Keep the highest observed RMS in that interval."""

    def __init__(self):
        super().__init__()
        self.setMinimumSize(226, 32)
        self.peaks = []
        self.setToolTip("纵轴从 −96 到 0 dBFS。每格显示 50 ms 内上报的最高电平。")

    def plot(self, samples, channel, origin, testing):
        self.peaks = [None] * (SECONDS * 20)
        self.testing = testing
        for stamp, levels in samples:
            index = int((stamp - origin) * 20)
            if 0 <= index < len(self.peaks):
                value = levels[channel]
                if self.peaks[index] is None or self.peaks[index] < value:
                    self.peaks[index] = value
        self.update()

    def paintEvent(self, event):
        if not self.peaks:
            return
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#edf4f6"))
        w, h = self.width() / len(self.peaks), self.height()
        for i, db in enumerate(self.peaks):
            if db is None:
                continue
            value = max(1, min(h, (db + 96) * h / 96))
            color = "#8ba7b6" if self.testing and i < 20 else "#16998b"
            p.fillRect(QRectF(i * w, h - value, w - 0.6, value), QColor(color))
        if self.testing:
            p.fillRect(QRectF(20 * w, 0, 1, h), QColor("#748d99"))


class Diagnostics(QDialog):
    def __init__(self, parent, link):
        super().__init__(parent)
        self.link = link
        self.setWindowTitle("AC101B  ·  输入诊断与寄存器")
        self.setStyleSheet("QDialog { background:#edf1f4; }")
        self.setModal(False)
        self.samples = deque()
        self.start = None
        self.finished = False
        self.online = False
        self.requested = None
        self.last_draw = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        header = QHBoxLayout()
        self.status = QLabel(textFormat=Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.info = QLabel(objectName="secondary")
        header.addWidget(self.status, 1)
        header.addWidget(self.info)
        layout.addLayout(header)

        box = QFrame(objectName="panel")
        test = QGridLayout(box)
        test.setContentsMargins(16, 12, 16, 12)
        test.setHorizontalSpacing(14)
        test.setVerticalSpacing(7)
        test.addWidget(QLabel("电平测试", objectName="heading"), 0, 0, 1, 2)
        self.hint = QLabel(objectName="connected")
        test.addWidget(self.hint, 0, 2, 1, 2)
        self.run = QPushButton("开始 6 秒测试", objectName="connect")
        self.run.setStyleSheet("QPushButton#connect:disabled { background:#e7efef; color:#657e85; border-color:#d1dddd; }")
        self.run.setAutoDefault(False)
        self.run.clicked.connect(self.begin)
        test.addWidget(self.run, 0, 4, 1, 2)
        for i, text in enumerate(("通道", "当前", "6 秒电平  /  dBFS", "底噪", "最高", "增量 / dB")):
            test.addWidget(QLabel(text, objectName="secondary"), 1, i)
        test.setColumnStretch(2, 1)
        self.rows = []
        for row, title in enumerate(("MIC 1", "MIC 2", "右回采"), 2):
            widgets = [QLabel(title), QLabel(), History(), QLabel(), QLabel(), QLabel(objectName="number")]
            for col, widget in enumerate(widgets):
                if col != 2:
                    widget.setMinimumWidth(54)
                test.addWidget(widget, row, col)
            self.rows.append(widgets)
        note = QLabel("前 1 秒保持安静，随后说话或拍手。测右回采时，可在主窗口手动播放右声道测试音。",
                      objectName="secondary")
        note.setToolTip("底噪取首秒 RMS 电平的中位数。增量为全程最高 RMS 电平减去底噪。")
        test.addWidget(note, 5, 0, 1, 6)
        layout.addWidget(box, 1)

        box = QFrame(objectName="panel")
        grid = QGridLayout(box)
        grid.setContentsMargins(16, 12, 16, 14)
        grid.setHorizontalSpacing(9)
        grid.setVerticalSpacing(8)
        grid.addWidget(QLabel("寄存器回读", objectName="heading"), 0, 0, 1, 3)
        self.readout = QLabel(objectName="secondary")
        grid.addWidget(self.readout, 0, 3, 1, 6)
        self.refresh = QPushButton("刷新寄存器")
        self.refresh.setAutoDefault(False)
        self.refresh.clicked.connect(self.request)
        grid.addWidget(self.refresh, 0, 9, 1, 3)
        self.values = {}
        for i, (address, name) in enumerate([*REGISTERS.items(), (None, "HP_DET")]):
            r, c = 1 + i // 4, (i % 4) * 3
            key = f"0x{address:02X}" if address is not None else "78[4]"
            grid.addWidget(QLabel(key, objectName="freq"), r, c)
            grid.addWidget(QLabel(name), r, c + 1)
            value = QLabel("—", objectName="number")
            value.setMinimumWidth(44)
            if address is None:
                value.setToolTip("0x78 的 bit 4 为 HP_DET 原始电平。")
            grid.addWidget(value, r, c + 2)
            self.values[address] = value
        layout.addWidget(box)
        self.poll = QTimer(self, interval=20, timerType=Qt.TimerType.PreciseTimer)
        self.poll.timeout.connect(self.tick)
        self.resize(795, 490)

    def showEvent(self, event):
        super().showEvent(event)
        self.online = False
        self.last_draw = 0
        self.tick()
        self.poll.start()

    def hideEvent(self, event):
        self.poll.stop()
        self.reset()
        super().hideEvent(event)

    def reset(self):
        self.samples.clear()
        self.finished = False
        self.start = self.requested = None

    def begin(self):
        if self.link.snapshot()["connected"]:
            self.start = time.monotonic()
            self.finished = False
            self.samples.clear()
            self.run.setEnabled(False)
            self.last_draw = 0
            self.tick()

    def request(self):
        self.requested = time.monotonic()
        self.refresh.setEnabled(False)
        self.link.read_registers()

    def tick(self):
        state = self.link.snapshot()
        now = time.monotonic()
        live = state["connected"]
        if live != self.online:
            self.reset()
            self.online = live
            if live:
                self.request()
        if live and not self.finished:
            stamp = state.get("sample_time", now)
            origin = self.start if self.start is not None else now - SECONDS
            while self.samples and self.samples[0][0] < origin:
                self.samples.popleft()
            in_window = stamp >= origin and (self.start is None or stamp < self.start + SECONDS)
            if in_window and (not self.samples or stamp > self.samples[-1][0]):
                self.samples.append((stamp, tuple(state["levels"])))
            if self.start is not None and now - self.start >= SECONDS:
                self.finished = True
        if now - self.last_draw < 0.075:
            return
        self.last_draw = now
        self.status.setText(state["status"])
        self.status.setToolTip(state["status"])
        cfg = "配置已确认" if state["config_ok"] else "配置待确认"
        self.info.setText(f"{cfg}     IRQ  {state['irq']}     缓冲欠载  {state['underruns']}     "
                          f"CRC 错误  {state['crc_errors']}" if live else "")
        self.show_levels(now, state)
        self.show_regs(now, state["registers"] if live else {})

    def show_levels(self, now, state):
        testing = self.start is not None
        origin = self.start if testing else now - SECONDS
        self.run.setEnabled(self.online and (not testing or self.finished))
        self.run.setText("再测一次" if self.finished else "采集中…" if testing else "开始 6 秒测试")
        if not self.online:
            hint = "请先连接设备"
        elif not testing:
            hint = "实时监测  ·  最近 6 秒"
        elif self.finished:
            hint = "已完成  ·  保留本次统计，当前值实时更新"
        elif now - origin < 1:
            hint = "正在测量底噪，请保持安静"
        else:
            hint = f"请说话或拍手  ·  剩余 {SECONDS - (now - origin):.1f} 秒"
        self.hint.setText(hint)
        for i, (_, current, history, noise, highest, delta) in enumerate(self.rows):
            current.setText(f"{state['levels'][i]:.1f}" if self.online else "—")
            history.plot(self.samples, i, origin, testing)
            peak = max((v[i] for _, v in self.samples), default=None)
            highest.setText(f"{peak:.1f}" if peak is not None else "—")
            floor = [v[i] for t, v in self.samples if t < origin + 1] if testing else []
            if floor and now >= origin + 1:
                baseline = median(floor)
                noise.setText(f"{baseline:.1f}")
                delta.setText(f"{peak - baseline:+.1f}")
            else:
                noise.setText("—")
                delta.setText("—")

    def show_regs(self, now, registers):
        count = sum(a in registers for a in REGISTERS)
        waiting = self.requested is not None and now - self.requested < 2 and count < len(REGISTERS)
        self.refresh.setEnabled(self.online and not waiting)
        result = "读取中" if waiting else "已读取" if count == len(REGISTERS) else "未读全，请刷新"
        self.readout.setText(f"{result} {count}/{len(REGISTERS)}   ·   HP_DET 为 0x78 位 4 原始值"
                             if self.online else "等待连接")
        for address, label in self.values.items():
            if address is None:
                text = str((registers[0x78] >> 4) & 1) if 0x78 in registers else "—"
            else:
                text = f"0x{registers[address]:02X}" if address in registers else "—"
            label.setText(text)
