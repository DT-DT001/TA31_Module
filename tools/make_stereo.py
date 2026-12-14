"""Generate the bundled 11-second stereo test signal using the standard library."""
import sys
import wave
from array import array
from math import exp, sin, tau
from pathlib import Path

RATE = 44100
CHORDS = (
    (50, 57, 62, 66, 69, 73),
    (47, 54, 59, 62, 66, 69),
    (43, 50, 55, 59, 62, 66),
    (45, 52, 57, 61, 64, 71),
)


def add_note(pcm, at, note, pan, amplitude, decay):
    frequency = tau * 440 * 2 ** ((note - 69) / 12)
    j = int(at * RATE) * 2
    for i in range(min((len(pcm) - j) // 2, RATE * 2)):
        t = i / RATE
        phase = frequency * t
        envelope = amplitude * min(t * 90, 1, (2 - t) * 6) * exp(-t * decay)
        tone = envelope * (sin(phase) + .32 * exp(-t * 2) * sin(2.003 * phase)
                           + .18 * sin(phase * 3) * exp(-t * 6))
        pcm[j] += tone * (1 - pan)
        pcm[j + 1] += tone * pan
        j += 2


def generate(path):
    pcm = [0.] * (RATE * 11 * 2)
    for section, keys in enumerate(CHORDS):
        add_note(pcm, section * 2.4, keys[0] - 12, .5, .38, 1.65)
        for i, n in enumerate((0, 2, 3, 5, 4, 3, 1, 3)):
            add_note(pcm, section * 2.4 + i * .3, keys[n], .27 if i % 2 else .73,
                     .34 if i % 2 else .43, 2.2)
    add_note(pcm, 9.6, 50, .5, .26, 2)
    add_note(pcm, 9.63, 66, .3, .27, 2)
    add_note(pcm, 9.66, 69, .7, .27, 2)
    factor = 13500 / max(map(abs, pcm))
    samples = array("h", (int(x * factor * min(1, (len(pcm) - j) / 20000))
                          for j, x in enumerate(pcm)))
    if sys.byteorder == "big":
        samples.byteswap()
    with path.open("xb") as stream, wave.open(stream, "wb") as output:
        output.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        output.writeframes(samples.tobytes())


if __name__ == "__main__":
    target = Path("Stereo-check.wav")
    if target.exists():
        sys.exit(f"{target} already exists. Choose a different output directory.")
    generate(target)
