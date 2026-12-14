"""Full-band, two-reference acoustic echo canceller for the P4 audio bridge.

Each 10 ms capture carries the exact TX spans from the same TDM task. This
avoids estimating the sound card timeline from the Windows serial clock.
"""
import numpy as np

HOP = 480
BINS = HOP + 1
# The six 5 ms DMA descriptors lead the measured acoustic path by ~31 ms.
# Leave ~2.5 ms in partition zero before the measured direct path.
DELAY = 1392
ACOUSTIC = 1512
ANALYSIS = np.hanning(2*HOP)
WEIGHTS = np.array([1., .34, .18, .1, .075, .06, .04, .03])[:, None, None]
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


class StereoAEC:
    def __init__(self, mode, mic, ns, agc):
        self.voice = mode == "voice"
        self.strong = False
        self.output_gain = None
        self.mic = mic
        self.channels = 1 if self.voice else 2
        self.ns, self.agc = self.voice and ns, self.voice and agc
        self.reset()

    def reset(self):
        n = self.channels
        self.delay = np.zeros((2, ACOUSTIC + 2*HOP))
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
        self.noise = None
        self.history = np.zeros((2, len(_TAPS)-1))
        self.agc_gain = 1.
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
        self.delay[:, :-HOP] = self.delay[:, HOP:]
        self.delay[:, -HOP:] = ref
        self.x[1:] = self.x[:-1]
        self.x[0] = np.fft.rfft(self.delay[:, -DELAY-2*HOP:-DELAY])
        if np.max(np.abs(ref)) > 3:
            self.tail = PARTS + 5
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

        energy = (WEIGHTS * np.abs(self.x)**2).sum(axis=(0, 1))
        self.power = np.maximum(.87*self.power, energy)
        load = 30000. + .012 * self.power.mean()
        # Never freeze solely because the old model diverged. A near-end
        # onset in a previously converged path slows learning temporarily.
        talking = (self.confidence > .30) & (old > 1.4*predicted) & (coherence < .35)
        rate = np.where(talking, .035, .74)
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
            step *= np.sqrt(reliability)
        delta = (WEIGHTS*self.x.conj())[None, ...] * step[:, None, None, :]
        self.learner += delta
        impulse = np.fft.irfft(self.learner)
        impulse[:, :, :, HOP:] = 0
        self.learner = np.fft.rfft(impulse)
        self.frames += 1
        return clean, echo

    def _music_mask(self, clean, echo):
        # Use the residual AFTER linear cancellation. A good prediction of
        # the original mic is not evidence of music left in the residual.
        x = np.fft.rfft(self.delay[:, :2*HOP] * ANALYSIS)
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
        cut = np.clip((aligned-.04)/(.27 if self.strong else .55), 0, 1)
        weight = 1 - (.85 if self.strong else .44) * cut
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
        # With no corroborating residual correlation, cap this secondary
        # correction at four percent in the speech-preserving mode.
        depth = .28 if self.strong else .04 + .16*np.clip(aligned*10, 0, 1)
        weight = np.minimum(weight, 1 - depth*bound)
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
        weight = self._music_mask(clean, echo) if self.tail else np.ones_like(self.gain)
        signal = np.fft.rfft(np.concatenate((clean, clean[:, ::-1]), axis=1))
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
        return result, original, status
