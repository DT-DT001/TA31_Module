"""Full-band, two-reference acoustic echo canceller for the P4 audio bridge.

Each 10 ms capture carries the exact TX spans from the same TDM task. This
avoids estimating the sound card timeline from the Windows serial clock.
Like the full-duplex flow documented by Espressif, use a linear stage
followed by optional nonlinear residual suppression. This implementation
is local NumPy code, using 48 kHz stereo references, not an ESP-SR binding.
"""
import numpy as np

HOP = 480
BINS = HOP + 1
# The TDM task submits six 5 ms DMA buffers in advance. Start with the
# measured offset; a DMA block slip must not leave an echo before tap zero.
DEFAULT_LAG = 1512
LEAD = 120
WINDOW = 8 * HOP
MIN_LAG, MAX_LAG = 480, 2880


class DelayTracker:
    """Measure coarse acoustic delay with regularized GCC-PHAT, every 80 ms."""

    def __init__(self, channels):
        self.refs = np.zeros((2, 2*WINDOW))
        self.mics = np.zeros((channels, WINDOW))
        self.lag = DEFAULT_LAG
        self.candidate = None
        self.blocks = 0
        self.measured = False

    def push(self, mic, ref):
        self.refs[:, :-HOP] = self.refs[:, HOP:]
        self.refs[:, -HOP:] = ref
        self.mics[:, :-HOP] = self.mics[:, HOP:]
        self.mics[:, -HOP:] = mic
        self.blocks += 1
        if self.blocks % (WINDOW // HOP):
            return False
        if np.max(np.abs(self.refs)) <= 3:
            self.candidate = None
            return False
        # The mic window starts WINDOW samples after the reference window.
        # Accumulate energy across paths, not signed samples (anti-phase stereo).
        x = np.fft.rfft(self.refs)
        y = np.fft.rfft(self.mics, n=2*WINDOW)
        cross = x[None, :] * y[:, None].conj()
        magnitude = np.abs(cross)
        norm = magnitude + .035 * magnitude.mean(axis=-1, keepdims=True) + 1.e4
        corr = np.fft.irfft(cross / norm)
        profile = np.sum(corr[:, :, WINDOW-MAX_LAG:WINDOW-MIN_LAG+1]**2, axis=(0, 1))
        index = int(np.argmax(profile))
        lag = MAX_LAG - index
        # Reject ambiguous tones and a single coincidental near-end peak.
        if profile[index] < 36 * profile.mean() + 1.e-4:
            self.candidate = None
            return False
        if self.candidate is None or abs(self.candidate - lag) > 24:
            self.candidate = lag
            return False
        estimate = (lag + self.candidate) // 2
        self.candidate = None
        self.measured = True
        # Small drifts fit in the direct-path window and don't warrant
        # discarding a converged filter or resetting the foreground model.
        if abs(estimate - self.lag) <= 48:
            return False
        self.lag = estimate
        return True

    def aligned(self, lead=0):
        end = self.refs.shape[1] - self.lag + lead
        return self.refs[:, end-2*HOP:end]


ANALYSIS = np.hanning(2*HOP)
# Concentrate adaptation around the measured direct path. Still allow
# learning throughout the causal 80 ms of the room impulse response.
ROOM = np.array([1., .34, .18, .1, .075, .06, .04, .03])[:, None, None]
WEIGHTS = ROOM ** 1.75
DIRECT = .12 + .88 * np.exp(-((np.arange(HOP) - LEAD - 8) / 36.)**2)
PARTS = len(WEIGHTS)
_TAPS = np.sinc(np.arange(-48, 49) * .29) * np.blackman(97)
_TAPS /= _TAPS.sum()


def _pcm(a):
    return np.clip(np.rint(a), -32768, 32767).astype("<i2").tobytes()


def _power(a):
    return np.mean(a * a, axis=-1)


def _smooth(a):
    # A small spectral neighborhood prevents isolated, musical-noise peaks.
    b = np.pad(a, ((0, 0), (2, 2)), mode="edge")
    return (b[:, :-4] + 2*b[:, 1:-3] + 3*b[:, 2:-2] +
            2*b[:, 3:-1] + b[:, 4:]) / 9


# Slope and maximum cut for coherent residuals, assumed leakage power
# relative to the predicted echo, and maximum secondary suppression.
NLP = {
    "voice": (.55, .44, .003, .50),
    "balanced": (.39, .68, .008, .78),
    "music": (.27, .85, .022, .94),
}


class StereoAEC:
    def __init__(self, mode, mic, ns, agc):
        self.voice = mode == "voice"
        self.nlp = "voice"
        self.output_gain = None
        self.mic = mic
        self.channels = 1 if self.voice else 2
        self.ns, self.agc = self.voice and ns, self.voice and agc
        self.reset()

    @property
    def strong(self):
        return self.nlp == "music"

    @strong.setter
    def strong(self, value):
        # Older console scripts only distinguish normal and music mode.
        self.nlp = "music" if value else "voice"

    def reset(self):
        n = self.channels
        self.tracker = DelayTracker(n)
        self.noise = None
        self.history = np.zeros((2, len(_TAPS)-1))
        self.agc_gain = 1.
        self._reset_path()

    def _reset_path(self):
        # Retain the voice decimator and noise profile during realignment.
        n = self.channels
        self.last_error = np.zeros((n, HOP))
        self.last_echo = np.zeros((n, HOP))
        self.x = np.zeros((PARTS, 2, BINS), complex)
        self.model = np.zeros((n, PARTS, 2, BINS), complex)
        self.learner = self.model.copy()
        self.cost = np.zeros((3, n))
        self.power = np.zeros(BINS)
        self.gain = np.ones((n, BINS))
        self.confidence = np.zeros(n)
        self._clear_spectra()
        self.near_frames = 0
        self.tail = self.frames = self.interval = 0

    def _clear_spectra(self):
        n = self.channels
        self.auto = np.zeros((2, BINS))
        self.echo_power = np.zeros((n, BINS))
        self.echo_cross = np.zeros((n, 2, BINS), complex)
        self.mic_power = np.zeros((n, BINS))
        self.cross = np.zeros((n, 2, BINS), complex)
        self.squared = np.zeros_like(self.auto)
        self.voiced = np.zeros(n)
        self.level_ratio = np.ones(n)

    def _linear(self, mic, ref):
        # Constrained, partitioned frequency-domain NLMS. Both speakers
        # contribute to the denominator even on dual-mono program material.
        if self.tracker.push(mic, ref):
            self._reset_path()
        self.x[1:] = self.x[:-1]
        self.x[0] = np.fft.rfft(self.tracker.aligned(LEAD))
        if np.max(np.abs(ref)) > 3:
            self.tail = PARTS + MAX_LAG // HOP + 1
        elif self.tail:
            self.tail -= 1
            if not self.tail:
                self._clear_spectra()
        if not self.tail:
            self.confidence.fill(0)
            self.gain.fill(1)
            self.frames = self.interval = 0
            self.cost.fill(0)
            return mic, np.zeros_like(mic)

        def predict(filters):
            y = np.einsum("mpsf,psf->mf", filters, self.x)
            return np.fft.irfft(y)[:, HOP:]

        pred = predict(self.model)
        estimate = predict(self.learner)
        signal = _power(mic) + 1
        error = mic - estimate
        candidate = _power(error) + 1
        old = _power(mic - pred) + 1
        predicted = _power(pred) + 1
        self.cost += (signal, old, candidate)
        self.interval += 1
        if self.interval >= 8:
            # Admit filters only after they improve an independent time
            # interval. During speech, preserve the last reliable model.
            for c, (total, base, trial) in enumerate(self.cost.T):
                if trial < .98 * base and trial < .975 * total:
                    self.model[c] = self.learner[c]
                elif trial > 1.4 * base or trial > 1.55 * total:
                    self.learner[c] = self.model[c] if base < total else 0
            self.cost.fill(0)
            self.interval = 0

        cross = np.mean(mic * pred, axis=1)
        coherence = np.maximum(cross, 0)**2 / (signal * predicted)
        # Match a sudden playback volume change without learning near speech
        # into the filter or adding a stale echo when the amplifier goes quiet.
        scale = np.where(coherence > .60, np.clip(cross/predicted, .05, 6.), 1.)
        scale = np.where((old > 1.1*signal) & (coherence < .6), 0, scale)
        # Two agreeing, highly correlated blocks indicate a change in
        # analog volume. Scale both paths before the learner can overwrite
        # a good impulse response with a partially adapted filter.
        changed = (coherence > .88) & ((scale < .70) | (scale > 1.45))
        stable = changed & (np.abs(scale-self.level_ratio) < .12*scale)
        for c in np.flatnonzero(stable):
            self.model[c] *= scale[c]
            self.learner[c] = self.model[c]
            self.cost[:, c] = 0
            error[c] = mic[c] - pred[c]*scale[c]
        self.level_ratio = np.where(changed & ~stable, scale, 1.)
        echo = pred * scale[:, None]
        clean = mic - echo
        self.confidence += .25 * (coherence - self.confidence)

        # A diffuse broadband reference can resolve the longer room path.
        # Concentrate the update on direct taps for highly coloured music.
        spectrum = np.abs(self.x)**2
        recent = spectrum[0].sum(axis=0)
        spread = recent.mean()**2 / (np.mean(recent**2) + 1)
        diffuse = np.clip((spread - .12) * 3, 0, 1)
        weights = WEIGHTS + diffuse * (ROOM - WEIGHTS)
        energy = (weights * spectrum).sum(axis=(0, 1))
        self.power = np.maximum(.91*self.power, energy)
        load = 30000. + .025 * self.power.mean()
        # Never freeze solely because the old model diverged. A near-end
        # onset in a previously converged path slows learning temporarily.
        talking = (self.confidence > .30) & (old > 1.4*predicted) & (coherence < .35)
        rate = np.where(talking, .035, 1.2 - .38*diffuse)
        rate *= np.minimum(1., np.sqrt(1.3*signal/candidate))
        rate *= min(1., energy.mean() / 2.e6)
        err = np.fft.rfft(np.pad(error, ((0, 0), (HOP, 0))))
        step = rate[:, None] * err / (self.power + load)
        if self.frames > 22:
            # A near-end vowel can dominate just a few bins even when the
            # music dominates total RMS. Limit the **update**, never the mic
            # samples, in bands where unexpected energy exceeds the echo.
            predicted_fft = np.fft.rfft(np.pad(estimate, ((0, 0), (HOP, 0))))
            budget = np.abs(predicted_fft)**2 + .000025*self.power + 30000
            reliability = np.clip(budget / (np.abs(err)**2 + 1), .025, 1.)
            step *= reliability
        delta = (weights*self.x.conj())[None, ...] * step[:, None, None, :]
        # Apply the time-domain prior to the update only. Repeatedly tapering
        # the learned filters would erase quieter reflections during double-talk.
        update = np.fft.irfft(delta)
        update[..., HOP:] = 0
        update[:, 0, :, :HOP] *= DIRECT + diffuse*(1-DIRECT)
        self.learner += np.fft.rfft(update)
        self.frames += 1
        return clean, echo

    def _music_mask(self, clean, echo, signal):
        # Use the residual AFTER linear cancellation. A good prediction of
        # the original mic is not evidence of music left in the residual.
        x = np.fft.rfft(self.tracker.aligned() * ANALYSIS)
        e = np.fft.rfft(np.concatenate((self.last_error, clean), axis=1) * ANALYSIS)
        xx, ee = np.abs(x)**2, np.abs(e)**2
        # A short loud note can dominate an exponentially weighted average.
        # Require repeated observations and correct the coherence estimate
        # for chance matches between two references and independent speech.
        power = self.auto + 12000
        count = self.auto**2 / (self.squared + 1.)
        bias = np.minimum(.5, 1.5 / np.maximum(count, 1))
        corr = np.abs(self.cross)**2 / (power * (self.mic_power[:, None] + 1800))
        match = np.clip((corr - bias)/(1 - bias), 0, 1)
        match *= np.clip((count - 4)/6, 0, 1)
        # Estimate the current residual from past frames only. Relax the
        # mask immediately for new sounds or a change in phase/amplitude.
        expected = x * self.cross / power
        error = np.abs(e[:, None] - expected)**2
        helpful = np.clip(1 - error / (ee[:, None] + 1), 0, 1)
        onset = (self.mic_power + 2500) / (ee + 1)
        present = np.clip(10*xx / power, 0, 1)
        match *= helpful * present
        related = _smooth(match.max(axis=1)) * np.clip(2.5*onset, 0, 1)
        # Same gain on both channels prevents the stereo image wandering.
        aligned = np.mean(related, axis=0, keepdims=True)
        slope, limit, leakage_power, depth = NLP[self.nlp]
        cut = np.clip((aligned-.04)/slope, 0, 1)
        self.voiced = np.clip(1 - (related*ee).sum(axis=1) / (ee.sum(axis=1)+1), 0, 1)

        # Check whether the acoustic echo path has been observed in
        # this band, and whether the residual is small relative to it.
        prediction = np.fft.rfft(np.concatenate((self.last_echo, echo), axis=1) * ANALYSIS)
        self.last_echo = echo
        original = prediction + e
        known = np.abs(self.echo_cross)**2 / (power*(self.echo_power[:, None]+1500))
        valid = np.clip(known-.42*bias, 0, 1) * np.clip((count-1)/2,0,1)
        known = _smooth((present*valid).max(axis=1))
        leakage = np.abs(prediction)**2 / (ee + 2600.)
        residual = np.clip(leakage*1.5, 0, 1) * np.clip(known*5., 0, 1)
        bound = np.mean(residual, axis=0, keepdims=True)
        # Compare the instantaneous residual against the predicted echo
        # in the bins which are actually going to be filtered.
        y = np.fft.rfft(np.concatenate((echo, echo[:, ::-1]), axis=1))
        ratio = _smooth(np.abs(y)**2) / (_smooth(np.abs(signal)**2) + 1800.)
        # Pool the two channels before applying the same gain to both. An
        # independent voice onset reduces this ratio, relaxing BOTH cuts.
        leak = np.mean(ratio, axis=0, keepdims=True)
        confidence = np.clip((self.confidence.mean()-.25)*2.5, 0, 1)
        direct = np.clip((leakage_power * leak)**.7, 0, 1)
        evidence = .4 + .6*np.clip(4*aligned, 0, 1)
        coherent = limit * cut * (.6 + .4*direct)
        nonlinear = depth * confidence * direct * evidence * bound
        weight = 1 - np.maximum(coherent, nonlinear)
        alpha = .072
        self.echo_power += alpha*(np.abs(original)**2-self.echo_power)
        self.echo_cross += alpha*(original[:,None]*x.conj()-self.echo_cross)
        self.auto += alpha * (xx - self.auto)
        self.squared *= (1-alpha)**2
        self.squared += (alpha*xx)**2
        self.mic_power += alpha * (ee - self.mic_power)
        self.cross += alpha * (e[:, None] * x.conj() - self.cross)
        return weight

    def _postfilter(self, clean, echo):
        if not self.tail and not self.ns:
            return clean
        # Symmetric extension, no shift relative to the original recording.
        signal = np.fft.rfft(np.concatenate((clean, clean[:, ::-1]), axis=1))
        weight = self._music_mask(clean, echo, signal) if self.tail else np.ones_like(self.gain)
        if self.ns:
            residual = _smooth(np.abs(signal)**2)
            if self.noise is None:
                self.noise = np.minimum(residual, 64 * 2 * HOP)
            speed = np.where(residual < self.noise * 3, .06, .001)
            self.noise += speed * (residual - self.noise)
            weight *= np.sqrt(np.maximum(.15, 1 - 1.1*self.noise/(residual + 1)))
        weight = _smooth(weight)
        self.gain += np.where(weight > self.gain, .95, .8) * (weight-self.gain)
        return np.fft.irfft(signal * self.gain)[:, :HOP]

    def _voice(self, clean, raw, echo):
        both = np.concatenate((self.history, np.vstack((clean, raw))), axis=1)
        self.history = both[:, -(len(_TAPS)-1):].copy()
        processed, original = [np.convolve(c, _TAPS, mode="valid")[::3] for c in both]
        if self.agc:
            peak = np.max(np.abs(processed))
            rms = np.sqrt(_power(processed))
            # Never re-amplify residual music just because it is now quiet.
            near = (self.frames > 40 and self.confidence[0] < .25 and
                    self.voiced[0] > .8 and rms*rms > 2.5*_power(echo)[0])
            self.near_frames = min(12, self.near_frames+1) if near else 0
            cap = 64. if not self.tail else (8. if self.near_frames >= 8 else 1.)
            wanted = min(cap, 3200/(rms+1)) if rms > 14 else 1.
            limit = 28500/(peak+1)
            start = min(limit, self.agc_gain)
            speed = .7 if wanted < start else .15
            self.agc_gain = min(limit, start + speed*(wanted-start))
            processed *= np.linspace(start, self.agc_gain, len(processed))
        elif self.output_gain:
            processed = self.output_gain(processed[None, :])[0]
        return _pcm(processed), _pcm(original)

    def process(self, data, reference):
        mic, ref = (np.frombuffer(b, "<i2").reshape(HOP, 2).T.astype(float)
                    for b in (data, reference))
        if self.voice:
            mic = (mic.mean(axis=0, keepdims=True) if self.mic == "mix"
                   else mic[[0 if self.mic == "mic1" else 1]])
        clean, echo = self._linear(mic, ref)
        filtered = self._postfilter(clean, echo)
        self.last_error = clean
        clean = filtered
        if self.voice:
            result, original = self._voice(clean, mic, echo)
        else:
            if self.output_gain:
                clean = self.output_gain(clean)
            result, original = _pcm(clean.T), data
        if not self.tail:
            status = "等待播放参考"
        elif self.frames < 35:
            status = "正在适应"
        elif self.confidence.max() < .07:
            status = "已同步，相关回声较弱"
        else:
            status = "双路消回声中"
        if self.tail:
            source = "跟踪" if self.tracker.measured else "初始"
            status += f" · {source}延时 {self.tracker.lag/48:.1f} ms"
        return result, original, status
