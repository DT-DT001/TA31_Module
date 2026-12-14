"""Save 10 ms PCM packets from the board. The caller serializes access."""

import math
import os
import sys
import wave
from array import array
from contextlib import ExitStack
from datetime import datetime
from itertools import count
from pathlib import Path


# Sample rate and WAV channel count. Voice arrives as a pair of mono tracks.
FORMATS = {"voice": (16000, 1), "stereo": (48000, 2), "triple": (16000, 3)}
LR_BYTES = 480 * 2 * 2  # 10 ms, 48 kHz, stereo PCM16 for each of mic and reference
MAX_GAP = 300  # Three seconds. Don't allocate from an unchecked wire sequence number.
MAX_DATA = 0xFFFFFFFF - 36  # RIFF size includes the header after the first 8 bytes.


def idle_snapshot():
    return dict(active=False, seconds=0.0, level=-96.0, file_level=-96.0, ref_level=-96.0,
                lost=0, peak=0, path="", raw_path="", error="", status="未录音",
                aec_state="", had_reference=False, record_db=0, main_peak=0, raw_peak=0)


def monitor_gain(rec, raw, setting):
    """Return the playback multiplier for one track of a saved take."""
    if setting == "auto":
        if not rec.get("raw_path") or not rec.get("record_db"):
            return 1.0
        # Match the nominal recording gain, not the two signals' actual peaks.
        # If the raw track runs out of headroom, back off BOTH by the same ratio.
        nominal = 10 ** (rec["record_db"] / 20)
        peak = rec.get("raw_peak", 0)
        raw_gain = min(nominal, max(1.0, 16384 / peak)) if peak else nominal
        return raw_gain if raw else raw_gain / nominal

    # Manual boosts retain the selected file's own peak protection.
    peak = rec.get("raw_peak" if raw else "main_peak", rec.get("peak", 0))
    limit = max(1.0, 16384 / peak) if peak else 1.0
    return min(limit, 10 ** (setting / 20))


def _samples(data):
    samples = array("h")
    samples.frombytes(data)
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _dbfs(power):
    return max(-96.0, 10 * math.log10(power / 32768**2)) if power else -96.0


class OutputGain:
    """Gain on the saved track only. Both microphones share a peak limiter."""
    def __init__(self, db):
        self.target = self.gain = 10 ** (db / 20)

    def __call__(self, frames):
        import numpy as np
        # 'frames' is channels x samples. Use the whole 10 ms as look-ahead.
        peak = np.max(np.abs(frames), axis=0)
        caps = 26000 / np.maximum(1., peak)
        end = min(float(caps.min()), self.gain + .03 * (self.target - self.gain))
        if end >= self.gain:
            ramp = np.linspace(self.gain, end, len(peak))
        else:
            # Reach the safe gain no later than the first peak requiring it.
            safe = np.minimum.accumulate(caps)
            ramp = np.minimum(safe, np.linspace(self.gain, end, len(peak)))
        self.gain = end
        return frames * ramp


class Recording:
    def __init__(self, folder, mode, mic, aec, ns, agc, compare, ref, *,
                 strong=False, record_db=0, headset=False, nlp=None):
        if mode not in FORMATS or mic not in ("mix", "mic1", "mic2") or ref not in ("pa", "mix", "lr"):
            raise ValueError("录音模式、麦克风或参考源无效")
        if not folder:
            raise ValueError("请选择录音文件夹")
        folder = Path(folder).expanduser().resolve()
        folder.mkdir(parents=True, exist_ok=True)
        self._voice = mode == "voice"
        rate, self._channels = FORMATS[mode]
        self._packet_bytes = rate // 100 * self._channels * 2
        self._next = 0
        self._sum_squares = 0
        self._state = idle_snapshot()
        if record_db not in (0, 12, 18, 24, 30, 36):
            raise ValueError("录音增益超出范围")
        if mode == "triple" or (mode == "stereo" and not aec) or (self._voice and agc):
            record_db = 0
        self._state["record_db"] = record_db
        self._boost = OutputGain(record_db) if record_db else None
        self._echo = None
        if aec and ref == "lr" and mode in ("voice", "stereo"):
            try:
                from echo import StereoAEC
            except ImportError as exc:
                raise ValueError(f"无法加载双参考回声消除组件，{exc}") from exc
            if nlp is None:
                nlp = "music" if strong else "voice"
            if nlp not in ("voice", "balanced", "music"):
                raise ValueError("未知的残余回声抑制档位")
            self._echo = StereoAEC(mode, mic, ns, agc)
            self._echo.nlp = nlp
            self._echo.output_gain = self._boost

        name = datetime.now().strftime("%Y%m%d_%H%M%S_%f_") + mode
        if self._voice:
            name += "_" + mic
        # MIC4 uses the existing second ADC slot. Label only takes that
        # actually include it, keeping the wire format and channel order.
        if headset and (not self._voice or mic != "mic1"):
            name += "_headset"
        processed = self._voice or self._echo is not None
        if processed:
            if aec:
                name += "_aec-" + ref
                if self._echo and nlp != "voice":
                    name += "_" + nlp
            if ns:
                name += "_ns"
            if agc:
                name += "_agc"
            if record_db:
                name += f"_gain{record_db}"

        # Reserve both names exclusively, including when another instance is recording.
        for index in count():
            base = name if index == 0 else f"{name}_{index}"
            paths = [folder / (base + ".wav")]
            if processed and compare:
                paths.append(folder / (base + "_raw.wav"))
            self._files = ExitStack()
            self._created = {}
            self._writers = []
            try:
                for path in paths:
                    stream = self._files.enter_context(path.open("xb"))
                    self._created[path] = os.fstat(stream.fileno())
                    writer = self._files.enter_context(wave.open(stream, "wb"))
                    self._writers.append(writer)
                    writer.setparams((self._channels, 2, rate, 0, "NONE", "not compressed"))
                    writer.writeframesraw(b"")
                    stream.flush()
            except FileExistsError:
                self._discard_empty()
                continue
            except (OSError, ValueError, wave.Error) as exc:
                self._discard_empty()
                raise OSError(f"无法创建录音文件，{exc}") from exc
            break
        self._state.update(active=True, path=str(paths[0]), status="等待录音数据")
        if len(paths) > 1:
            self._state["raw_path"] = str(paths[1])

    def _discard_empty(self):
        self._files.close()
        for path, original in self._created.items():
            try:
                if os.path.samestat(original, path.lstat()):
                    path.unlink()
            except FileNotFoundError:
                pass

    def snapshot(self):
        return self._state.copy()

    def write(self, seq: int, data: bytes, ref_db: float, reference=None):
        if not self._state["active"]:
            raise ValueError("录音已结束")
        if not isinstance(seq, int) or seq < 0:
            raise ValueError("录音包序号无效")
        gap = seq - self._next
        if gap < 0:
            return
        if gap > MAX_GAP:
            raise ValueError("录音包序号跳变超过 3 秒")
        if (seq + 1) * self._packet_bytes > MAX_DATA:
            raise ValueError("已达 WAV 文件大小上限，请重新开始录音")
        ref_db = float(ref_db)

        aec_state = ""
        if self._echo is not None:
            if len(data) != LR_BYTES or reference is None or len(reference) != LR_BYTES:
                raise ValueError("双参考录音需要同步的 10 毫秒双麦和播放数据")
            if gap:
                self._echo.reset()
            clean, raw, aec_state = self._echo.process(data, reference)
            if ref_db > -88:
                self._state["had_reference"] = True
            if len(clean) != self._packet_bytes or len(raw) != self._packet_bytes:
                raise ValueError("双参考回声消除输出长度错误")
            tracks = (_samples(clean), _samples(raw))
        else:
            if len(data) != self._packet_bytes * (2 if self._voice else 1):
                raise ValueError("录音包长度错误")
            samples = _samples(data)
            tracks = (samples[::2], samples[1::2]) if self._voice else (samples,)
            if self._voice and self._boost:
                import numpy as np
                frames = np.asarray(tracks[0], dtype=float)[None, :]
                boosted = np.rint(self._boost(frames)).astype("<i2").tobytes()
                tracks = (_samples(boosted), tracks[1])

        # Live RMS follows the louder microphone, never the PA reference.
        # The final WAV reading covers every channel and includes inserted silence.
        energies = [sum(x*x for x in tracks[0][i::self._channels]) for i in range(self._channels)]
        level = _dbfs(max(energies[:2]) * self._channels / len(tracks[0]))

        silence = bytes(gap * self._packet_bytes)
        try:
            for writer, pcm in zip(self._writers, tracks):
                if gap:
                    writer.writeframesraw(silence)
                writer.writeframesraw(pcm)
        except (OSError, ValueError, wave.Error) as exc:
            self.close(f"录音写入失败，{exc}")
            raise OSError(self._state["error"]) from exc
        self._next = seq + 1
        self._sum_squares += sum(energies)
        self._state["file_level"] = _dbfs(self._sum_squares / (self._next * len(tracks[0])))
        stored = tracks[:len(self._writers)]
        for key, pcm in zip(("main_peak", "raw_peak"), stored):
            self._state[key] = max(self._state[key], max(pcm), -min(pcm))
        peak = max(self._state["main_peak"], self._state["raw_peak"])
        self._state.update(seconds=self._next / 100, level=level, ref_level=ref_db, peak=peak,
                           lost=self._state["lost"] + gap, status="录音中", aec_state=aec_state)

    def close(self, error=""):
        if not self._state["active"]:
            return
        self._state["active"] = False
        status = "录音已保存"
        try:
            if any(writer.tell() for writer in self._writers):
                self._files.close()
            else:
                self._discard_empty()
                self._state.update(path="", raw_path="")
                status = "未收到音频，未保存文件"
        except (OSError, ValueError, wave.Error) as exc:
            error = f"{error} 录音文件收尾失败，{exc}".strip()
        self._state.update(error=error, status="录音中断" if error else status)
