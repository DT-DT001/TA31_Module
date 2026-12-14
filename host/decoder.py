"""Decode one local file to interleaved 48 kHz stereo S16LE without a PC audio sink."""

import os
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, QUrl, Signal

if sys.platform == "win32":
    # Media Foundation avoids a dependency on Qt's optional FFmpeg plugin and DLLs.
    os.environ.setdefault("QT_MEDIA_BACKEND", "windows")

from PySide6.QtMultimedia import QAudioDecoder, QAudioFormat


MAX_SECONDS = 20 * 60
BYTES_PER_SECOND = 48000 * 2 * 2


class Decoder(QObject):
    ready = Signal(bytes)
    failed = Signal(str)
    progress = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.audio = None
        self.data = bytearray()
        self.timer = QTimer(self, singleShot=True, interval=15000)
        self.timer.timeout.connect(lambda: self._fail("解码超时，请尝试本地 WAV 或 MP3 文件。"))

    def open(self, path: Path):
        self.cancel()
        try:
            if path.stat().st_size > 300 * 1024**2:
                return self._fail("文件超过 300 MB，请选择较小的音频文件。")
        except OSError as exc:
            return self._fail(str(exc))
        self.audio = audio = QAudioDecoder(self)
        if not audio.isSupported():
            return self._fail("找不到音频解码器，请检查 Windows 媒体功能和 Qt 多媒体插件。")
        fmt = QAudioFormat()
        fmt.setChannelCount(2)
        fmt.setSampleRate(48000)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        audio.setAudioFormat(fmt)
        audio.bufferReady.connect(self._read)
        audio.finished.connect(self._finish)
        audio.error.connect(self._error)
        self.timer.start()
        audio.setSource(QUrl.fromLocalFile(str(path.resolve())))
        if audio is self.audio:
            audio.start()

    def cancel(self):
        self.timer.stop()
        audio, self.audio = self.audio, None
        if audio:
            audio.stop()
            audio.deleteLater()
        self.data.clear()

    def _read(self):
        audio = self.audio
        if not audio or self.sender() is not audio:
            return
        self.timer.start()
        buf = audio.read()
        if not buf.isValid():
            return
        fmt = buf.format()
        if (fmt.sampleRate(), fmt.channelCount(), fmt.sampleFormat()) != (
            48000, 2, QAudioFormat.SampleFormat.Int16
        ) or buf.byteCount() % 4:
            return self._fail("解码器无法转换到 48 kHz、16 位立体声。")
        if (len(self.data) + buf.byteCount() > BYTES_PER_SECOND * MAX_SECONDS
                or audio.duration() > MAX_SECONDS * 1000):
            return self._fail("曲目超过 20 分钟，请先截取需要测试的部分。")
        self.data.extend(buf.constData())
        if audio.duration() > 0:
            self.progress.emit(min(99, len(self.data) * 100000 // (BYTES_PER_SECOND * audio.duration())))

    def _error(self, _code):
        if self.audio and self.sender() is self.audio:
            self._fail(self.audio.errorString() or "无法读取该音频文件。")

    def _fail(self, message):
        self.cancel()
        self.failed.emit(message)

    def _finish(self):
        if not self.audio or self.sender() is not self.audio:
            return
        if not self.data:
            return self._fail("文件没有可播放的音频数据。")
        pcm = bytes(self.data)
        self.cancel()
        self.ready.emit(pcm)
