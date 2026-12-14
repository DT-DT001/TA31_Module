"""AC101B serial transport. All potentially blocking I/O lives on one worker."""
from __future__ import annotations

import math
import secrets
import struct
import threading
import time
import zlib
from array import array
from functools import lru_cache
from typing import NamedTuple

import serial
from serial.tools import list_ports
from recording import Recording, idle_snapshot

BAUD = 3_000_000
BPS = 48000 * 4
BLOCK = 4096
WINDOW = 49152
MIC_HEADER = struct.Struct("<4sHBBIIh")
MIC_SIZES = {1: 640, 2: 1920, 3: 960, 4: 1932}
REORDER = 14  # 140 ms, shorter than the board's 240 ms retransmit cache
REGISTERS = (0x00, 0x04, 0x07, 0x08, 0x09, 0x0B, 0x19, 0x26, 0x28, 0x2A, 0x2E,
             0x30, 0x34, 0x3C, 0x60, 0x61, 0x78, 0x81, 0x85, 0x86, 0x87)


def ports():
    # Prefer the module's CH343 without excluding other USB/UART bridges.
    return [p.device for p in sorted(list_ports.comports(),
            key=lambda p: ((p.vid, p.pid) != (0x1A86, 0x55D3), p.device))]


def packet(op: str, tag=0, offset=0, data=b""):
    body = struct.pack("<HcBI", len(data), op.encode("ascii"), tag, offset) + data
    return b"ACB1" + body + struct.pack("<I", zlib.crc32(body))


def replay_block(pcm, gain):
    """Apply monitor gain to one little-endian Windows playback block only."""
    if gain == 1:
        return pcm
    return array("h", (min(32767, max(-32768, round(s * gain)))
                       for s in memoryview(pcm).cast("h"))).tobytes()


class Report(NamedTuple):
    address: int
    error: int
    tag: int
    played: int
    accepted: int
    underruns: int
    crc_errors: int
    config: int
    mic1: int
    mic2: int
    feedback: int
    eof: int
    irq: int


def parse(line: bytes):
    if not line.startswith(b"ACB1 "):
        return None
    try:
        r = Report(*map(int, line.split()[1:]))
    except (ValueError, TypeError):
        return None
    if not (0 <= r.played <= r.accepted <= r.played + 65536 and 0 <= r.tag <= 255):
        return None
    return r


def open_serial(port):
    device = serial.Serial(baudrate=BAUD, timeout=0.004, write_timeout=0.5)
    device.port = port
    device.dtr = device.rts = False
    device.open()
    if hasattr(device, "set_buffer_size"):
        device.set_buffer_size(rx_size=131072, tx_size=65536)
    return device


def messages(buf):
    """Demultiplex complete text lines and CRC-protected 10 ms PCM blocks.

    Bytes in the PCM payload, including newlines, cannot delimit text messages.
    After a damaged packet, resynchronize at the next header or line boundary.
    """
    while buf:
        if buf.startswith(b"PCM2"):
            if len(buf) < MIC_HEADER.size:
                return
            _, n, mode, _, session, seq, db = MIC_HEADER.unpack_from(buf)
            if n == MIC_SIZES.get(mode):
                end = MIC_HEADER.size + n
                if len(buf) < end + 5:
                    return
                crc, = struct.unpack_from("<I", buf, end)
                if buf[end + 4] == 10:
                    # Never present bytes from a damaged but correctly framed
                    # payload as register replies or device status.
                    if zlib.crc32(buf[4:end]) != crc:
                        del buf[:end + 5]
                        continue
                    data = bytes(buf[MIC_HEADER.size:end])
                    del buf[:end + 5]
                    yield session, mode, seq, db / 10, data
                    continue
            del buf[:4]
        newline = buf.find(b"\n")
        sync = buf.find(b"PCM2")
        if sync > 0 and (newline < 0 or sync < newline):
            del buf[:sync]
        elif newline >= 0:
            line = bytes(buf[:newline])
            del buf[:newline + 1]
            yield line
        else:
            if len(buf) > 4096:
                del buf[:-3]
            return


@lru_cache(maxsize=3)
def test_tone(channel):
    """Short -12 dBFS calibration signal. 20 ms ramps prevent edge clicks."""
    if channel not in ("L", "R", "LR"):
        raise ValueError(channel)
    frames = 38400
    pcm = bytearray(frames * 4)
    for i in range(frames):
        ramp = min(1, i / 960, (frames - 1 - i) / 960)
        x = round(8192 * ramp * math.sin(i * math.tau * 1000 / 48000))
        struct.pack_into("<hh", pcm, 4 * i, x if "L" in channel else 0,
                         x if "R" in channel else 0)
    return bytes(pcm)


class PlaybackHistory:
    """Match the P4's 5 ms DMA spans to a bounded cache of sent PCM."""
    def __init__(self):
        self.blocks = {}

    def append(self, tag, start, pcm):
        self.blocks[tag, start] = pcm
        if len(self.blocks) > 96:
            del self.blocks[next(iter(self.blocks))]

    def reference(self, spans):
        out = bytearray(1920)
        for i, (pos, tag, frames) in enumerate(struct.iter_unpack("<IBB", spans)):
            if i > 1 or frames > 240 or pos % 4:
                raise ValueError("无效的播放同步信息")
            dest, left = i * 960, 4 * frames
            while left:
                start = pos - pos % BLOCK
                block = self.blocks.get((tag, start))
                count = min(left, BLOCK - (pos - start))
                if block is None or pos - start + count > len(block):
                    raise ValueError("播放参考已过期，请检查 USB 连接后重新录音")
                out[dest:dest + count] = block[pos - start:pos - start + count]
                pos += count
                dest += count
                left -= count
        samples = memoryview(out).cast("h")
        power = sum(s*s for s in samples) / (len(samples) * 32768**2)
        return out, max(-96., 10 * math.log10(power)) if power else -96.


class Link:
    def __init__(self):
        self._lock = threading.RLock()
        self._worker = None
        self._quit = threading.Event()
        self._read_request = threading.Event()
        self._song = b""
        self._replay_gain = 1.0
        self._cursor = 0
        self._source = b""
        self._start = 0
        self._generation = 0
        self._rec = None
        self._rec_id = 0
        self._history = PlaybackHistory()
        self._last_take = idle_snapshot()
        self._route_pending = False
        self._state = dict(connected=False, status="未连接", playing=False,
                           levels=[-96.0] * 3, underruns=0, crc_errors=0, config_ok=False,
                           irq=0, registers={}, sample_time=0.0,
                           headset_supported=False, headset=False, input_ready=False)
        self.set_config("spk", -36, False, 24, 24, False, [0] * 10)

    def snapshot(self):
        with self._lock:
            rec = self._rec.snapshot() if self._rec else self._last_take.copy()
            return dict(self._state, position=self._cursor / BPS, duration=len(self._song) / BPS, rec=rec)

    def start_record(self, folder, mode="voice", mic="mic1", aec=True, ns=True,
                     agc=False, compare=True, ref="lr", strong=False, record_db=0, nlp=None):
        with self._lock:
            if not self._state["connected"] or self._quit.is_set():
                raise RuntimeError("请先连接开发板")
            if self._rec:
                raise RuntimeError("当前录音尚未结束")
            if not self._state["input_ready"]:
                raise RuntimeError("输入还未就绪，请等待麦克风切换完成")
            if mode == "stereo":
                ref, ns, agc = "lr", False, False
            flags = int(aec) | int(ns) << 1 | int(agc) << 2 | int(ref == "mix") << 3
            self._rec = Recording(folder, mode, mic, aec, ns, agc, compare, ref,
                                  strong=strong, record_db=record_db, headset=self._state["headset"], nlp=nlp)
            self._rec_id = secrets.randbelow(0xFFFFFFFF) + 1
            if aec and ref == "lr" and mode in ("voice", "stereo"):
                self._rec_args = bytes((4, 0, 0))
            else:
                self._rec_args = bytes((("voice", "stereo", "triple").index(mode) + 1,
                                        ("mix", "mic1", "mic2").index(mic), flags if mode == "voice" else 0))
            self._rec_timeout = time.monotonic() + 1.5
            self._expected = 0
            self._pending = {}
            self._retry_at = 0

    def _drain(self, final=False):
        while self._pending:
            seq = self._expected
            if seq not in self._pending:
                if not final and max(self._pending) - seq < REORDER:
                    break
                # Recording fills only gaps which outlived the retry window.
                seq = min(self._pending)
            data, db = self._pending.pop(seq)
            if self._rec_args[0] == 4:
                reference, db = self._history.reference(data[1920:])
                self._rec.write(seq, data[:1920], db, reference)
            else:
                self._rec.write(seq, data, db)
            self._expected = seq + 1

    def _retries(self, now):
        if not self._rec or not self._pending or now < self._retry_at:
            return b""
        self._retry_at = now + .045
        missing = [s for s in range(self._expected, max(self._pending)) if s not in self._pending]
        return b"".join(packet("N", offset=self._rec_id, data=struct.pack("<I", s))
                        for s in missing[:3])

    def _finish(self, error=""):
        if self._rec:
            try:
                self._drain(final=True)
            except (OSError, ValueError) as exc:
                error = error or str(exc)
            self._pending.clear()
            self._rec.close(error)
            self._last_take = self._rec.snapshot()
            self._rec = None

    def stop_record(self):
        with self._lock:
            self._finish()

    def _capture(self, session, mode, seq, db, data):
        with self._lock:
            if self._rec and self._rec_id == session and self._rec_args[0] == mode:
                if seq < self._expected or seq in self._pending:
                    return
                try:
                    self._pending[seq] = (data, db)
                    self._drain()
                    self._rec_timeout = time.monotonic() + 1.1
                except (OSError, ValueError) as exc:
                    self._pending.clear()
                    self._finish(str(exc))

    def read_registers(self):
        with self._lock:
            self._state["registers"] = {}
            self._read_request.set()

    def _register_reply(self, line):
        try:
            _, reg, value, status = line.split()
            reg, value = int(reg, 16), int(value, 16)
        except ValueError:
            return
        if status == b"0" and reg in REGISTERS and 0 <= value <= 255:
            with self._lock:
                self._state["registers"] = {**self._state["registers"], reg: value}

    def set_config(self, output, volume, mute, gain1, gain2, eq_on, bands, bias=2, *, headset=False):
        if (output not in ("spk", "hp") or not -60 <= volume <= -6 or
                not (0 <= gain1 <= 30 and 0 <= gain2 <= 30) or
                len(bands) != 10 or any(abs(b) > 9 for b in bands) or not 0 <= bias <= 4):
            raise ValueError("参数超出 AC101B 调试范围")
        cfg = struct.pack("<17b", output == "hp", volume, mute, gain1, gain2, eq_on, *bands, bias)
        with self._lock:
            if headset and not self._state["headset_supported"]:
                raise ValueError("当前固件不支持耳麦 MIC 4，请更新 ESP32-P4 固件")
            if headset:
                # 16/17 bytes always mean onboard. A legacy P4 ignores 18 bytes.
                cfg += b"\x01"
            if len(cfg) != len(getattr(self, "_config", cfg)):
                if self._rec:
                    raise RuntimeError("请先停止录音，再切换第二路输入")
                self._state.update(input_ready=False, registers={})
            if getattr(self, "_config", None) != cfg:
                self._state["config_ok"] = False
            self._config = cfg

    def _change(self, playing=False, tone=b""):
        self._state["playing"] = playing
        self._source = self._song if playing else tone
        self._start = self._cursor if playing else 0
        self._generation += 1

    def load(self, pcm, gain=1.0):
        if len(pcm) % 4:
            raise ValueError("PCM 未对齐到立体声帧")
        if not 1 / 64 <= gain <= 64:
            raise ValueError("回放增益超出范围")
        with self._lock:
            self._replay_gain = gain
            self._song, self._cursor = pcm, 0
            self._change()

    def play(self):
        with self._lock:
            if self._song and self._state["connected"]:
                if self._cursor >= len(self._song):
                    self._cursor = 0
                self._change(True)

    def tone(self, channel):
        signal = test_tone(channel)
        with self._lock:
            if self._state["connected"]:
                self._change(tone=signal)

    def pause(self):
        with self._lock:
            self._change()

    def stop(self):
        with self._lock:
            self._cursor = 0
            self._change()

    def seek(self, seconds):
        with self._lock:
            self._cursor = max(0, min(int(seconds * 48000) * 4, len(self._song)))
            self._change(self._state["playing"] and self._cursor < len(self._song))

    def connect(self, port):
        if self._worker and self._worker.is_alive():
            return
        self._quit.clear()
        with self._lock:
            self._config = self._config[:17]
            self._route_pending = False
            self._state.update(connected=False, status=f"正在连接 {port}…", config_ok=False,
                               headset_supported=False, headset=False, input_ready=False,
                               registers={}, sample_time=0.0)
        self._worker = threading.Thread(target=self._run, args=(port,), daemon=True)
        self._worker.start()

    def disconnect(self):
        self._quit.set()
        self.stop_record()
        self.pause()
        if self._worker:
            self._worker.join(timeout=0.7)

    def _run(self, port):
        msg = "已断开"
        try:
            with open_serial(port) as device:
                try:
                    self._transfer(device, port)
                finally:
                    if self._state["connected"]:
                        if self._rec_id:
                            device.write(packet("M", offset=self._rec_id, data=bytes(3)))
                        device.write(packet("S"))
                        # Leave ADC2 on the board mic and turn HBIAS off on normal disconnect.
                        if self._state["headset_supported"] and (
                                self._state["headset"] or self._route_pending or len(self._config) == 18):
                            safe = bytearray(self._config[:17])
                            safe[2] = 1
                            device.write(packet("C", data=safe))
                            device.flush()
        except (OSError, ValueError, RuntimeError) as exc:
            msg = str(exc)
        finally:
            with self._lock:
                self._finish("连接中断，已结束录音")
                self._rec_id = 0
                self._change()
                self._config = self._config[:17]
                self._state.update(connected=False, status=msg, levels=[-96.0] * 3,
                                   headset_supported=False, headset=False, input_ready=False,
                                   config_ok=False, registers={}, sample_time=0.0)

    def _transfer(self, device, port):
        self._history = PlaybackHistory()
        buf = bytearray()
        deadline = time.monotonic() + 3
        report = None
        sent_cfg = None
        generation = -1
        config_id = tag = None
        cfg_time = reset_time = data_time = end_time = 0
        capture_id = keepalive = 0
        settle_until = config_started = 0
        supported = False
        while not self._quit.is_set():
            buf.extend(device.read(min(device.in_waiting, 8192) or 1))
            now = time.monotonic()
            for line in messages(buf):
                if isinstance(line, tuple):
                    self._capture(*line)
                    continue
                if line == b"CAP MIC4":
                    supported = True
                    continue
                if line.startswith(b"REG "):
                    self._register_reply(line)
                    continue
                r = parse(line)
                if not r:
                    continue
                if r.error or r.address not in (0x3D, 0x3E):
                    raise RuntimeError(f"AC101B 初始化或配置失败 ({r.error})，检查供电、I²C 和复位线")
                if report is None:
                    # No bytes are sent before the firmware has identified itself.
                    device.write(packet("B", data=b"\x00"))
                    device.write(packet("H"))
                    config_id, tag = r.config, r.tag
                    crc_base = r.crc_errors
                report = r
                deadline = now + 1.5
            if now > deadline:
                raise RuntimeError("未收到 P4 音频固件响应，请检查串口、固件和 USB 连接")
            if not report:
                continue
            r = report
            with self._lock:
                cfg = self._config
                if generation != self._generation:
                    generation = self._generation
                    source, start = self._source, self._start
                    gain = self._replay_gain if self._state["playing"] else 1.0
                    length = len(source) - start
                    tag = (tag + 1) % 256
                    sent = accepted = 0
                    reset_time = end_time = 0
                ready = cfg == sent_cfg and r.config == config_id
                self._state["headset_supported"] = supported
                if ready:
                    route = len(cfg) == 18
                    if self._route_pending:
                        self._route_pending = False
                        # Start the settle timer at the ACK, not when the user clicked.
                        settle_until = now + .45
                        self._state.update(headset=route, input_ready=False, registers={})
                    if deadline - 1.5 >= settle_until:
                        self._state["input_ready"] = True
                elif cfg == sent_cfg and now - config_started > 2:
                    raise RuntimeError("配置超时，请检查串口和 ESP32-P4 固件版本")
                if self._rec and now > self._rec_timeout:
                    self._finish("未收到录音数据，请检查固件版本和串口")
                rec_id = self._rec_id if self._rec else 0
                rec_args = self._rec_args if rec_id else None
                retries = self._retries(now)
                self._state.update(connected=True, config_ok=ready, irq=r.irq, sample_time=deadline - 1.5,
                                   status=f"{port}  ·  AC101B  0x{r.address:02X}" + ("" if ready else "  ·  参数写入中"),
                                   levels=[v / 10 for v in (r.mic1, r.mic2, r.feedback)],
                                   underruns=r.underruns, crc_errors=r.crc_errors - crc_base)
                if r.tag == tag and self._state["playing"]:
                    self._cursor = min(len(source), start + r.played)
                    if r.eof and r.played == length:
                        self._state["playing"] = False
                        self._source = b""
            if capture_id and capture_id != rec_id:
                device.write(packet("M", offset=capture_id, data=bytes(3)))
                capture_id = 0
            if rec_id and ((not capture_id and ready) or (capture_id and now >= keepalive)):
                device.write(packet("M", offset=rec_id, data=rec_args))
                capture_id, keepalive = rec_id, now + .25
            if retries:
                device.write(retries)
            if r.tag != tag:
                if now - reset_time >= 0.15:
                    device.write(packet("S", tag))
                    reset_time = now
            if cfg != sent_cfg and now - cfg_time > 0.05:
                config_id = (config_id + 1) & 0xFFFFFFFF
                config_started = now
                # Track what reached the wire even if the UI changes its mind
                # before the P4 acknowledges the previous route.
                if len(cfg) != (len(sent_cfg) if sent_cfg else 17):
                    self._route_pending = True
                sent_cfg = cfg
                device.write(packet("C", tag, config_id, cfg))
                cfg_time = now
            elif r.config != config_id and now - cfg_time >= 0.25:
                device.write(packet("C", tag, config_id, sent_cfg))
                cfg_time = now
            if ready and self._read_request.is_set():
                self._read_request.clear()
                device.write(b"".join(packet("R", data=bytes([reg])) for reg in REGISTERS))
            if r.tag != tag or not length or r.eof or (sent == 0 and not ready):
                continue
            # Cumulative acknowledgements limit data in flight. If a USB packet
            # fails CRC, replay from the first byte the board has not accepted.
            if r.accepted != accepted:
                accepted, data_time = r.accepted, now
            if sent > accepted and now - data_time >= 0.10:
                sent = accepted
            if sent < length and sent - r.played <= WINDOW - BLOCK:
                size = min(length - sent, BLOCK)
                if sent == accepted:
                    data_time = now
                chunk = source[start + sent:start + sent + size]
                payload = replay_block(chunk, gain)
                device.write(packet("D", tag, sent, payload))
                self._history.append(tag, sent, payload)
                sent += size
            elif sent == length and now - end_time >= 0.08:
                device.write(packet("E", tag, length))
                end_time = now
