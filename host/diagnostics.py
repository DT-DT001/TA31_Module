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
    0x00: "芯片 ID", 0x04: "模拟供电", 0x07: "麦克风偏置", 0x08: "耳麦 HBIAS",
    0x09: "DAC 模拟", 0x0B: "线路输出", 0x19: "耳机输出", 0x26: "MIC 1 增益",
    0x28: "ADC2 选择", 0x2A: "ADC2 增益",
    0x2E: "回采增益", 0x30: "I²S 控制", 0x34: "帧格式", 0x3C: "发送映射",
    0x60: "采样分频", 0x61: "ADC 数字", 0x78: "耳机检测", 0x81: "DAC 数字",
    0x85: "左音量", 0x86: "右音量", 0x87: "EQ 使能",
}
SECONDS = 6
RESPONSE_DB = 10


def enough_samples(samples, origin):
    """Require coverage throughout the test, even if the UI polls faster than the bridge."""
    buckets = {int((stamp - origin) * 10) for stamp, _ in samples}
    return all(sum(i in buckets for i in range(s, s + 10)) >= 5 for s in range(0, SECONDS * 10, 10))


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
        self.route = None
        self.ready_since = None
        self.headset = False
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
        self.note = QLabel(objectName="secondary")
        self.note.setToolTip(f"底噪取首秒 RMS 中位数，增量为后 5 秒最高 RMS 减去底噪。"
                             f"耳麦增量达到 {RESPONSE_DB} dB 视为明显响应，仅供参考。测试不保存录音。")
        test.addWidget(self.note, 5, 0, 1, 6)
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
            elif address == 0x2A:
                value.setToolTip("MIC 2 与耳麦输入共用 ADC2 增益。")
            grid.addWidget(value, r, c + 2)
            self.values[address] = value
        layout.addWidget(box)
        self.poll = QTimer(self, interval=20, timerType=Qt.TimerType.PreciseTimer)
        self.poll.timeout.connect(self.tick)
        self.resize(815, 534)

    def showEvent(self, event):
        super().showEvent(event)
        self.last_draw = 0
        self.tick()
        self.poll.start()

    def hideEvent(self, event):
        self.poll.stop()
        self.reset()
        self.route = None
        super().hideEvent(event)

    def reset(self):
        self.samples.clear()
        self.finished = False
        self.start = self.requested = None

    def begin(self):
        self.tick()
        if self.ready_since is None:
            return False
        self.start = time.monotonic()
        self.finished = False
        self.samples.clear()
        self.last_draw = float("-inf")
        self.tick()
        return self.start is not None

    def request(self):
        self.requested = time.monotonic()
        self.refresh.setEnabled(False)
        self.link.read_registers()

    def tick(self):
        state = self.link.snapshot()
        now = time.monotonic()
        live = state["connected"]
        headset = live and state.get("headset", False)
        ready = live and state.get("input_ready", True)
        route = (live, headset, ready)
        if route != self.route:
            self.reset()
            self.route = route
            self.online = live
            self.headset = headset
            self.ready_since = now if ready else None
            self.last_draw = float("-inf")
            if ready:
                self.request()
        if ready and not self.finished:
            stamp = state.get("sample_time", now)
            origin = self.start if self.start is not None else now - SECONDS
            while self.samples and self.samples[0][0] < origin:
                self.samples.popleft()
            in_window = stamp is not None and max(origin, self.ready_since) <= stamp <= now and (
                self.start is None or stamp < self.start + SECONDS)
            if in_window and (not self.samples or stamp > self.samples[-1][0]):
                self.samples.append((stamp, tuple(state["levels"])))
            if self.start is not None and now - self.start >= SECONDS:
                self.finished = True
                self.last_draw = float("-inf")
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

    def test_hint(self, now, second_change):
        if not self.online:
            return "请先连接设备"
        if self.ready_since is None:
            return "等待输入切换与偏置稳定"
        if self.start is None:
            return "实时监测  ·  最近 6 秒"
        if self.finished:
            if second_change is None or not enough_samples(self.samples, self.start):
                return "数据不足，请重新测试"
            if not self.headset:
                return "已完成  ·  保留本次统计，当前值实时更新"
            response = "有明显响应" if second_change >= RESPONSE_DB else "未见明显响应"
            return f"耳麦{response}  ·  增量 {second_change:+.1f} dB"
        elapsed = now - self.start
        if elapsed < 1:
            return "正在测量底噪，请保持安静"
        action = "请对着耳麦说话" if self.headset else "请说话或拍手"
        return f"{action}  ·  剩余 {SECONDS - elapsed:.1f} 秒"

    def show_levels(self, now, state):
        testing = self.start is not None
        origin = self.start if testing else now - SECONDS
        self.rows[1][0].setText("耳麦 MIC 4" if self.headset else "MIC 2")
        self.run.setEnabled(self.ready_since is not None and (not testing or self.finished))
        self.run.setText("再测一次" if self.finished else "采集中…" if testing else "开始 6 秒测试")
        if self.headset:
            note = f"首秒保持安静，后 5 秒对着耳麦说话。增量达到 {RESPONSE_DB} dB 视为明显响应，仅供参考。"
        elif self.online and not state.get("headset_supported", True):
            note = "当前固件第二路为 MIC 2。首秒保持安静，后 5 秒说话或拍手。右回采可手动播放测试音。"
        else:
            note = "首秒保持安静，后 5 秒说话或拍手。测右回采时，可在主窗口手动播放右声道测试音。"
        self.note.setText(note)
        stamp = state.get("sample_time", now)
        fresh = self.ready_since is not None and stamp is not None and self.ready_since <= stamp <= now
        second_change = None
        for i, (_, current, history, noise, highest, delta) in enumerate(self.rows):
            current.setText(f"{state['levels'][i]:.1f}" if fresh else "—")
            history.plot(self.samples, i, origin, testing)
            peak = max((v[i] for t, v in self.samples if not testing or t >= origin + 1), default=None)
            highest.setText(f"{peak:.1f}" if peak is not None else "—")
            floor = [v[i] for t, v in self.samples if t < origin + 1] if testing else []
            baseline = median(floor) if floor and now >= origin + 1 else None
            change = peak - baseline if peak is not None and baseline is not None else None
            noise.setText(f"{baseline:.1f}" if baseline is not None else "—")
            delta.setText(f"{change:+.1f}" if change is not None else "—")
            if i == 1:
                second_change = change
        self.hint.setText(self.test_hint(now, second_change))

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
