"""Inspect one user-selected recording and its matching comparison track."""

import re
import struct
import wave
from datetime import datetime
from pathlib import Path

import numpy as np


# Keep the collision suffix on both tracks. Never guess a match from nearby files.
_NAME = re.compile(
    r"(?P<base>(?P<stamp>[0-9]{8}_[0-9]{6}_[0-9]{6})_"
    r"(?:(?P<voice>voice_(?:mic1|(?:mic2|mix)(?:_headset)?))(?:_aec-(?:pa|mix|lr(?:_(?:balanced|music))?))?"
    r"|stereo(?:_headset)?_aec-lr(?:_(?:balanced|music))?)"
    r"(?:_ns)?(?P<agc>_agc)?(?:_gain(?P<gain>12|18|24|30|36))?"
    r"(?:_[1-9][0-9]*)?)(?:_raw)?\.wav"
)


def _peak(track):
    remaining = track.getnframes()
    peak = 0
    while remaining:
        count = min(remaining, 65536)
        data = track.readframes(count)
        if len(data) != count * track.getnchannels() * 2:
            raise ValueError("录音数据不完整，请重新选择文件")
        samples = np.frombuffer(data, dtype="<i2")
        # Convert before negating so the largest negative sample gives 32768.
        peak = max(peak, int(samples.max()), -int(samples.min()))
        remaining -= count
    if track.readframes(1):
        raise ValueError("录音末尾含有不完整的音频帧")
    return peak


def inspect_pair(path):
    """Return the two absolute paths, nominal gain, PCM peaks and shared duration."""
    selected = Path(path).absolute()
    match = _NAME.fullmatch(selected.name)
    if not match or (match["voice"] and match["agc"] and match["gain"]):
        raise ValueError("请选择本软件自动命名的双麦或语音录音，可选主文件或 _raw.wav 原声对照")
    try:
        datetime.strptime(match["stamp"], "%Y%m%d_%H%M%S_%f")
    except ValueError as exc:
        raise ValueError("录音文件名中的日期或时间无效") from exc
    main_path = str(selected.with_name(match["base"] + ".wav"))
    raw_path = str(selected.with_name(match["base"] + "_raw.wav"))
    rate, channels = (16000, 1) if match["voice"] else (48000, 2)
    try:
        with wave.open(main_path, "rb") as main, wave.open(raw_path, "rb") as raw:
            for track in (main, raw):
                if (track.getcomptype() != "NONE" or track.getsampwidth() != 2
                        or track.getframerate() != rate or track.getnchannels() != channels):
                    raise ValueError("两份录音均须为 PCM16，双麦为 48 kHz 双声道，语音为 16 kHz 单声道")
            frames = main.getnframes()
            if frames != raw.getnframes():
                raise ValueError("主录音和原声对照的帧数不一致")
            if not 0 < frames <= 1200 * rate:
                raise ValueError("录音不能为空或超过 20 分钟")
            return dict(path=main_path, raw_path=raw_path, record_db=int(match["gain"] or 0),
                        raw_peak=_peak(raw), main_peak=_peak(main), seconds=frames / rate)
    except FileNotFoundError as exc:
        raise OSError(f"未找到配对录音，请将主文件和原声对照放在同一目录。缺少 {exc.filename}") from exc
    except OSError as exc:
        raise OSError(f"无法读取配对录音，{exc}") from exc
    except (wave.Error, EOFError, struct.error, RuntimeError) as exc:
        raise ValueError("WAV 文件损坏或音频格式不受支持") from exc
