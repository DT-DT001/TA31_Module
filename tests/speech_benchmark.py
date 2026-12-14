"""Deterministic 48 kHz dual-mic AEC benchmark. No audio device or file I/O.

Paired +speech and -speech runs separate the response to the synthetic near
source from common residual music. The latter also includes ambient noise
and even-order nonlinear artifacts. SNR out counts all non-target components
as errors, including distortion of speech. Results are not listening scores.
"""
import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import numpy as np
from echo import StereoAEC

FS, HOP = 48000, 480
T = np.arange(6 * FS) / FS
REGIONS = [(1.5, 2.7), (2.7, 3.9), (3.9, 5.1)]


def rms(x):
    return np.sqrt(np.mean(x*x, axis=0) + 1e-12)


def db(x):
    return 20*np.log10(np.maximum(np.abs(x), 1e-10))


def normalize(x):
    return x / rms(x)


def phase(freq):
    return np.cumsum(freq) * (2*np.pi/FS)


def vocal(f0, index, u, rng):
    # Harmonic source shaped by moving vowel-like formants, plus short
    # consonant-like onsets. This is deliberately synthetic, not speech data.
    phi = phase(f0)
    formants = np.array([[730, 1140, 2450], [300, 2300, 3030], [490, 870, 2250],
                         [520, 1730, 2560], [360, 1000, 2100]])[index % 5]
    f1, f2, f3 = formants.T * (1 + .12*(u-.5))
    out = np.zeros_like(T)
    for h in range(1, 25):
        f = h*f0
        envelope = (.28 + 1.5*np.exp(-.5*((f-f1)/100)**2)
                    + np.exp(-.5*((f-f2)/145)**2) + .6*np.exp(-.5*((f-f3)/200)**2))
        out += envelope * np.sin(h*phi + .13*h) / h**.63
    breath = np.diff(rng.standard_normal(len(T)+1))
    breath = np.convolve(breath, np.ones(8)/2, mode="same")
    return (out*np.sin(np.pi*u)**.75 + .3*breath*np.exp(-((u-.1)/.07)**2))


def playback(rng):
    beat = T * 2.2
    u = beat % 1.
    v = (beat*2) % 1.
    root = np.take([130.81, 110., 87.31, 98.], (beat/2).astype(int)%4)
    bass = np.sin(phase(root/2)) + .35*np.sin(phase(root))
    chord = sum(np.sin(phase(root*r)) for r in (2, 2.52, 3, 4)) * np.exp(-v*2)
    kick = np.sin(phase(55 + 110*np.exp(-u*22))) * np.exp(-u*8)
    hat = np.diff(rng.standard_normal(len(T)+1)) * np.exp(-v*20)
    lead = np.take([196, 247, 277, 247, 185, 220, 247, 220], (2*beat).astype(int)%8)
    sung = vocal(lead*(1+.015*np.sin(T*31)), (2*beat).astype(int), v, rng)
    sweep = np.sin(phase(370+2200*(T%1.7)/1.7)) * (.45+.45*np.sin(T*4))
    center = .55*bass + 1.5*kick + .93*sung
    stereo = np.column_stack((center+.75*chord+.24*hat+.45*sweep,
                              center+.57*np.roll(chord, 106)+.4*np.roll(hat, 20)-.7*sweep))
    return np.clip(np.rint(normalize(stereo)*4600), -30000, 30000).astype("<i2")


def room(tx, rng, level):
    x = tx.astype(float)
    # Speaker coloration, direct paths at ~31.5 ms and unequal reflections.
    kernel = np.sinc(np.arange(-20, 21)*.34)*np.hanning(41)
    x = np.column_stack([np.convolve(c, kernel/kernel.sum(), "same") for c in x.T])
    y = np.zeros_like(x)
    for lag, matrix in ((1512, [[1., .18], [-.12, .88]]),
                        (1522, [[-.14, .59], [.51, .13]]),
                        (1567, [[.18, -.26], [.3, .09]])):
        y[lag:] += np.einsum("ij,kj->ki", matrix, x[:-lag])
    for d in rng.integers(110, 3200, 32):
        lag = 1512+d
        matrix = rng.standard_normal((2, 2)) * .16*np.exp(-d/920.)
        y[lag:] += np.einsum("ij,kj->ki", matrix, x[:-lag])
    return level*normalize(y) + rng.normal(0, 5, y.shape)


def near_voice(rng):
    syllable = (T-1.5)/.24
    i, u = np.floor(syllable).astype(int), syllable % 1
    tones = np.stack([201+2*u, 132+78*u, 123+200*(u-.46)**2, 215-90*u])
    f0 = tones[np.take([0, 2, 1, 3, 1, 3, 1, 2], i % 8), np.arange(len(T))]
    s = vocal(f0+2*np.sin(38*T), i, u, rng)
    stereo = np.column_stack((s + .17*np.roll(s, 68), .84*np.roll(s, 4) - .12*np.roll(s, 109)))
    return stereo / rms(stereo)[0]


def process(tx, mics, strong=False, *, nlp=None):
    processor = StereoAEC("stereo", "mic1", False, False)
    processor.nlp = nlp if nlp else ("music" if strong else "voice")
    out = bytearray()
    raw = np.rint(mics).astype("<i2")
    for x, y in zip(tx.reshape(-1,HOP,2), raw.reshape(-1,HOP,2)):
        clean, _, _ = processor.process(y.tobytes(), x.tobytes())
        out.extend(clean)
    return np.frombuffer(out, "<i2").astype(float).reshape(-1, 2)


def run(music=210, levels=(20, 65, 150), seed=736):
    rng = np.random.default_rng(seed)
    tx = playback(rng)
    far = room(tx, rng, music)
    near = near_voice(rng)
    regions = [slice(round(a*FS),round(b*FS)) for a,b in REGIONS]
    near[:regions[0].start] = near[regions[-1].stop:] = 0.
    for section, level in zip(regions, levels):
        near[section] *= level / rms(near[section])[0]
    print("48 kHz, paired +/- synthetic speech, stereo RMS in PCM counts. dB per mic.")
    print("mode    mic nearRMS musicRMS nearGain musicResid musicCut SNRin SNRout SNRgain")
    for mode in ("voice", "balanced", "music"):
        plus = process(tx, far+near, nlp=mode)
        minus = process(tx, far-near, nlp=mode)
        for k in regions:
            speech, echo = near[k], far[k]
            response = (plus[k]-minus[k])*.5
            common = (plus[k]+minus[k])*.5
            gain = np.sum(response*speech, axis=0) / np.sum(speech**2, axis=0)
            distortion = response - gain*speech
            error = np.hypot(rms(common), rms(distortion))
            before = db(rms(speech)/rms(echo))
            after = db(gain*rms(speech)/error)
            for c in (0, 1):
                print(f"{mode:8s} {c+1:4d} {rms(speech)[c]:7.1f} {rms(echo)[c]:8.1f}"
                      f" {db(gain)[c]:8.2f} {rms(common)[c]:10.2f} {db(rms(echo)/rms(common))[c]:8.2f}"
                      f" {before[c]:5.1f} {after[c]:6.1f} {(after-before)[c]:7.2f}")
        for a,b in ((.5,1.5),(5.4,6)):
            k=slice(round(a*FS),round(b*FS))
            print(mode, f"music only {a}-{b}s reduction dB", db(rms(far[k])/rms(plus[k])).round(2))


if __name__ == "__main__":
    opts = argparse.ArgumentParser(description=__doc__)
    opts.add_argument("--music", type=float, default=210)
    opts.add_argument("--levels", type=float, nargs=3, default=[20,65,150])
    opts.add_argument("--seed", type=int, default=736)
    run(**vars(opts.parse_args()))
