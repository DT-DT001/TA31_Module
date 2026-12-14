"""Run a silent AC101B digital loopback test with the GUI disconnected."""
import argparse
import math
import statistics
import struct
import time

from link import open_serial, packet, parse

FREQS = [63, 125, 250, 500, 1000, 2000, 4000, 8000, 12000, 16000]


def get_report(device, predicate=lambda r: True):
    end = time.monotonic() + 2
    while time.monotonic() < end:
        r = parse(device.readline())
        if r and predicate(r):
            if r.error or r.address not in (0x3D, 0x3E):
                raise RuntimeError(f"AC101B error {r.error}")
            return r
    raise TimeoutError("No matching AC101B acknowledgement")


def check_register(device, reg, expected):
    device.write(packet("R", data=bytes([reg])))
    end = time.monotonic() + 1
    while time.monotonic() < end:
        line = device.readline().strip()
        if line.startswith(f"REG {reg:02X} ".encode()):
            if line != f"REG {reg:02X} {expected:02X} 0".encode():
                raise RuntimeError(f"Unexpected readback: {line!r}")
            return
    raise TimeoutError(f"No readback at 0x{reg:02X}")


def configure(device, band=None, volume=-12, mute=False, hp=False):
    bands = [-6 if i == band else 0 for i in range(10)]
    cfg = struct.pack("<16b", hp, volume, mute, 24, 24, band is not None, *bands)
    token = (get_report(device).config + 1) & 0xFFFFFFFF
    device.write(packet("C", offset=token, data=cfg))
    get_report(device, lambda r: r.config == token)


def measure(device, freq, channels="LR"):
    # 250 ms fits in the board FIFO. The first 100 ms cover prefill, DMA and
    # filter settling. Measure the plateau rather than the packet boundaries.
    pcm = bytearray(48000)
    for i in range(12000):
        x = round(8192 * math.sin(math.tau * freq * i / 48000))
        struct.pack_into("<hh", pcm, i * 4, x if "L" in channels else 0,
                         x if "R" in channels else 0)
    tag = (get_report(device).tag + 1) % 256
    device.write(packet("S", tag))
    for start in range(0, len(pcm), 4096):
        device.write(packet("D", tag, start, pcm[start:start + 4096]))
    device.write(packet("E", tag, len(pcm)))
    readings = []
    end = time.monotonic() + 2
    while time.monotonic() < end:
        r = get_report(device, lambda r: r.tag == tag)
        if 19200 <= r.played <= 46080:
            readings.append((r.mic1 / 10, r.mic2 / 10))
        if r.eof and r.played == len(pcm):
            if r.underruns or len(readings) < 3:
                break
            return [round(statistics.median(v), 2) for v in zip(*readings)]
    raise RuntimeError("Incomplete stream")


def run(device):
    initial = get_report(device)
    print(f"AC101B 0x{initial.address:02X}")
    check_register(device, 0, 0x17)
    device.write(packet("S"))
    time.sleep(.12)
    try:
        configure(device, volume=-36, mute=True)
        device.write(packet("B", data=b"\x01"))
        check_register(device, 0x09, 0)
        check_register(device, 0x6D, 2)
        check_register(device, 0x6E, 3)
        configure(device)
        for i, channel in enumerate(("L", "R")):
            levels = measure(device, 1000, channel)
            print(channel, "dBFS", levels)
            if levels[1 - i] > -85 or abs(levels[i] + 39.2) > 1:
                raise RuntimeError("Channel mapping or level mismatch")
        for band, freq in enumerate(FREQS):
            configure(device)
            reference = measure(device, freq)
            configure(device, band)
            eq = measure(device, freq)
            delta = [round(x - y, 2) for x, y in zip(eq, reference)]
            print(f"{freq:5d} Hz   L/R dB   {delta}", flush=True)
            if any(abs(d + 6) > 0.65 for d in delta):
                raise RuntimeError("Unexpected EQ response")
        if get_report(device).crc_errors != initial.crc_errors:
            raise RuntimeError("CRC error")
    finally:
        device.write(packet("S"))
        configure(device, volume=-36, mute=True)
        time.sleep(.12)
        device.write(packet("B", data=b"\x00"))
        check_register(device, 0x6D, 1)
        check_register(device, 0x6E, 1)
        configure(device, volume=-36)
    print("PASS. MIC inputs restored. Speaker mode, -36 dB, EQ bypassed.")


if __name__ == "__main__":
    opts = argparse.ArgumentParser(description=__doc__)
    opts.add_argument("port")
    with open_serial(opts.parse_args().port) as port:
        port.timeout = .08
        run(port)
