// Single-channel 16 kHz voice processing. All buffers are persistent so the
// real-time task needs no heap, large stack, or external DSP library.
#include "voice.h"

#include <math.h>
#include <string.h>

enum { HOP = 80, FFT = 256, BINS = FFT / 2 + 1, PARTS = 12, OVERLAP = FFT - HOP };
typedef struct { float r, i; } bin_t;

typedef struct {
    // 12 causal partitions of 80 taps cover 60 ms, including reference delay.
    bin_t history[PARTS][BINS], model[PARTS][BINS], shadow[PARTS][BINS];
    float previous[OVERLAP], norm[BINS];
    float input_power, model_error, shadow_error, estimate_power;
    float smooth_mic, smooth_pred, smooth_cross, mix, residual_gain;
    float echo_peak, residual_floor, gain_limit;
    unsigned head, project, blocks, tail, active, near_count;
} echo_t;

typedef struct {
    float previous[HOP], overlap[HOP];
    float power[BINS], noise[BINS], gain[BINS];
    bool started;
} noise_t;

typedef struct {
    float floor, envelope, gain;
    unsigned hangover;
} level_t;

static echo_t echo;
static noise_t ns;
static level_t agc;
static bin_t twiddle[FFT / 2], work[FFT], candidate[FFT];
static uint8_t reverse[FFT];
static float window[2 * HOP], pcm[2 * HOP];
static bool aec_on, ns_on, agc_on;

static inline float clamp(float x, float low, float high)
{
    return fminf(high, fmaxf(low, x));
}

static inline float energy(bin_t x)
{
    return x.r * x.r + x.i * x.i;
}

static inline bin_t multiply(bin_t a, bin_t b)
{
    return (bin_t){a.r * b.r - a.i * b.i, a.i * b.r + a.r * b.i};
}

// Inverse takes only the positive half of the Hermitian spectrum as input.
static void transform(bin_t *x, bool inverse)
{
    if (inverse) {
        x[0].i = x[FFT / 2].i = 0;
        for (int i = 1; i < FFT / 2; i++) {
            x[FFT - i] = (bin_t){x[i].r, -x[i].i};
        }
    }
    for (int i = 0; i < FFT; i++) {
        int j = reverse[i];
        if (j > i) {
            bin_t t = x[i];
            x[i] = x[j];
            x[j] = t;
        }
    }
    for (int half = 1, step = FFT / 2; half < FFT; half <<= 1, step >>= 1) {
        for (int start = 0; start < FFT; start += 2 * half) {
            for (int i = start, k = 0; i < start + half; i++, k += step) {
                bin_t w = twiddle[k];
                if (inverse) w.i = -w.i;
                bin_t a = x[i], b = multiply(x[i + half], w);
                x[i] = (bin_t){a.r + b.r, a.i + b.i};
                x[i + half] = (bin_t){a.r - b.r, a.i - b.i};
            }
        }
    }
    if (inverse) {
        for (int i = 0; i < FFT; i++) x[i].r *= 1.0f / FFT;
    }
}

void voice_reset(void)
{
    const float pi = 3.14159265359f;
    for (int i = 0; i < FFT; i++) {
        reverse[i] = (reverse[i >> 1] >> 1) | ((i & 1) << 7);
    }
    for (int i = 0; i < FFT / 2; i++) {
        float phase = -2.0f * pi * i / FFT;
        twiddle[i] = (bin_t){cosf(phase), sinf(phase)};
    }
    for (int i = 0; i < 2 * HOP; i++) window[i] = sinf(pi * (i + 0.5f) / (2 * HOP));
    memset(&echo, 0, sizeof(echo));
    memset(&ns, 0, sizeof(ns));
    agc = (level_t){.floor = 8, .gain = 1};
    aec_on = ns_on = agc_on = false;
}

// Cyclic time-domain constraints prevent wraparound taps from accumulating
// in the adaptive filters, without requiring an FFT pair per partition per hop.
static void constrain(void)
{
    bin_t *filter = echo.shadow[echo.project];
    echo.project = (echo.project + 1) % PARTS;
    memcpy(candidate, filter, sizeof(echo.shadow[0]));
    transform(candidate, true);
    for (int i = 0; i < HOP; i++) candidate[i].i = 0;
    memset(candidate + HOP, 0, OVERLAP * sizeof(bin_t));
    transform(candidate, false);
    memcpy(filter, candidate, sizeof(echo.shadow[0]));
}

// Positive squared correlation. Unrelated near-end speech raises mic power
// without a corresponding rise in cross-power, releasing the suppressor.
static float coherence(float cross, float mic, float predicted)
{
    if (cross <= 0) return 0;
    return fminf(1, cross * cross / (1 + mic * predicted));
}

static void evaluate_model(void)
{
    float in = echo.input_power, old = echo.model_error, pred = echo.estimate_power;
    float cross = 0.5f * (in + pred - old);
    float similarity = coherence(cross, in, pred);
    float ratio = clamp(cross / (1 + pred), 0.05f, 3.0f);
    bool rescale = similarity > 0.72f && (ratio < 0.70f || ratio > 1.45f);
    // A level change is not double-talk. Correct the path in one step when
    // the signals agree, even if the old prediction exceeds the microphone.
    if (rescale) {
        for (int p = 0; p < PARTS; p++) {
            for (int k = 0; k < BINS; k++) {
                echo.model[p][k].r *= ratio;
                echo.model[p][k].i *= ratio;
            }
        }
        echo.mix /= ratio;
        echo.smooth_pred *= ratio * ratio;
        echo.smooth_cross *= ratio;
        memcpy(echo.shadow, echo.model, sizeof(echo.shadow));
    } else if (echo.shadow_error < 0.95f * old && echo.shadow_error < 0.93f * in) {
        memcpy(echo.model, echo.shadow, sizeof(echo.model));
    } else if (echo.shadow_error > 1.4f * old || echo.shadow_error > 1.6f * in) {
        // Never restore a diverged learner from an equally stale foreground.
        if (old < in) memcpy(echo.shadow, echo.model, sizeof(echo.shadow));
        else memset(echo.shadow, 0, sizeof(echo.shadow));
    }
    echo.blocks = 0;
    echo.input_power = echo.model_error = echo.shadow_error = echo.estimate_power = 0;
}

static void cancel_echo(float *mic, const int16_t *ref)
{
    float power = 0;
    for (int i = 0; i < HOP; i++) power += (float)ref[i] * ref[i];
    // The right PA tap is very quiet. Reject its measured idle floor but
    // continue predicting the late part of a real echo after playback stops.
    if (power > 4.0f * HOP) echo.tail = PARTS + 2;
    else if (!echo.tail) return;
    else echo.tail--;

    for (int i = 0; i < OVERLAP; i++) work[i] = (bin_t){echo.previous[i], 0};
    for (int i = 0; i < HOP; i++) work[OVERLAP + i] = (bin_t){ref[i], 0};
    for (int i = 0; i < OVERLAP; i++) echo.previous[i] = work[HOP + i].r;
    transform(work, false);
    echo.head = (echo.head + PARTS - 1) % PARTS;
    memcpy(echo.history[echo.head], work, sizeof(echo.history[0]));
    memset(work, 0, sizeof(work));
    memset(candidate, 0, sizeof(candidate));
    memset(echo.norm, 0, sizeof(echo.norm));

    // Overlap-save predictions for the audible filter and a separate learning
    // filter. Neither the normalization nor the prediction needs a division
    // per partition, only one per frequency bin.
    for (int p = 0; p < PARTS; p++) {
        const bin_t *x = echo.history[(echo.head + p) % PARTS];
        for (int k = 0; k < BINS; k++) {
            bin_t a = multiply(echo.model[p][k], x[k]);
            bin_t b = multiply(echo.shadow[p][k], x[k]);
            work[k].r += a.r;
            work[k].i += a.i;
            candidate[k].r += b.r;
            candidate[k].i += b.i;
            echo.norm[k] += energy(x[k]);
        }
    }
    transform(work, true);
    transform(candidate, true);
    float input = 1, old = 1, trial = 1, predicted = 0;
    for (int i = 0; i < HOP; i++) {
        float y = work[OVERLAP + i].r;
        float a = mic[i] - y, b = mic[i] - candidate[OVERLAP + i].r;
        input += mic[i] * mic[i];
        predicted += y * y;
        old += a * a;
        trial += b * b;
        candidate[OVERLAP + i] = (bin_t){b, 0};
    }
    // Estimate near-end activity over ~20 ms, without an extra transform.
    float cross = 0.5f * (input + predicted - old);
    echo.smooth_mic += 0.22f * (input - echo.smooth_mic);
    echo.smooth_pred += 0.22f * (predicted - echo.smooth_pred);
    echo.smooth_cross += 0.22f * (cross - echo.smooth_cross);
    float similarity = coherence(echo.smooth_cross, echo.smooth_mic, echo.smooth_pred);
    float local = coherence(cross, input, predicted);
    bool double_talk = predicted > HOP && local < 0.38f && old > 1.5f * predicted;
    float target = old < input * 1.25f ? 1.0f : 0.0f;
    if (similarity > 0.65f && local > 0.55f) {
        target = clamp(echo.smooth_cross / (echo.smooth_pred + 1), 0, 2);
        if (predicted * target * target > 1.5f * input) {
            target = clamp(cross / (predicted + 1), 0, 2);
        }
    }
    // Suppress residual echo only when the model explains the microphone.
    // Release within one hop on a near-end onset. Do not mute on far-end
    // activity alone, since a single reference can miss an independent source.
    float confidence = clamp((similarity - 0.35f) * 2, 0, 1);
    if (double_talk || local < 0.15f || predicted < HOP) confidence = 0;
    // A weak voice over loud playback need not dominate the whole mixture.
    // Release on a rise above the recently learned uncorrelated residual.
    float unexplained = input - 2 * target * cross + target * target * predicted;
    if (echo.residual_floor > 0) {
        float excess = unexplained / (echo.residual_floor + 4 * HOP);
        confidence *= clamp((4 - excess) * 0.5f, 0, 1);
    }
    if (similarity > 0.35f) {
        float rate = echo.residual_floor == 0 ? 1 :
                     unexplained < echo.residual_floor ? 0.08f : 0.003f;
        echo.residual_floor += rate * (unexplained - echo.residual_floor);
    }
    float goal = 1 - 0.78f * confidence;
    float next = goal > echo.residual_gain ? goal :
                 echo.residual_gain + 0.24f * (goal - echo.residual_gain);
    float gain_step = (next - echo.residual_gain) / HOP;
    float step = (target - echo.mix) / HOP;
    for (int i = 0; i < HOP; i++) {
        echo.mix += step;
        echo.residual_gain += gain_step;
        mic[i] = (mic[i] - echo.mix * work[OVERLAP + i].r) * echo.residual_gain;
    }
    echo.residual_gain = next;
    echo.mix = target;
    // Require sustained, unrelated near-end energy above recent playback
    // before adding gain. A short decorrelated musical onset is not speech.
    if (echo.active < 100) echo.active++;
    echo.echo_peak *= 0.994f;
    if (similarity > 0.30f || echo.active < 80) {
        echo.echo_peak = fmaxf(echo.echo_peak, echo.smooth_mic);
    }
    if (echo.active >= 80 && similarity < 0.20f &&
        echo.smooth_mic > 2.5f * fmaxf(64 * HOP, echo.echo_peak)) {
        if (echo.near_count < 24) echo.near_count++;
    } else if (echo.near_count) {
        echo.near_count--;
    }
    echo.gain_limit = echo.near_count >= 12 ? 64 : 1;
    echo.input_power += input;
    echo.model_error += old;
    echo.shadow_error += trial;
    echo.estimate_power += predicted;
    if (++echo.blocks == 8) evaluate_model();
    if (!echo.tail) {
        memset(echo.history, 0, sizeof(echo.history));
        memset(echo.previous, 0, sizeof(echo.previous));
        echo.active = echo.near_count = 0;
        echo.echo_peak = echo.residual_floor = 0;
        echo.smooth_mic = echo.smooth_pred = echo.smooth_cross = 0;
        echo.residual_gain = 1;
        return;
    }

    // Do not freeze adaptation just because the *current* playback block
    // is quiet. The relevant reference for a delayed path is in history.
    bool near_dominant = double_talk && similarity < 0.40f &&
                         (predicted > 0.08f * input || echo.near_count >= 4);
    float mu = near_dominant ? 0.06f : 1.05f;
    if (trial > 2 * input) mu *= fmaxf(0.08f, 2 * input / trial);
    // A broadband floor prevents large steps in unexcited bins of tonal music.
    float floor_power = (2.0f + 0.08f * (power / HOP)) * PARTS * FFT;
    memset(candidate, 0, OVERLAP * sizeof(bin_t));
    transform(candidate, false);
    for (int k = 0; k < BINS; k++) {
        float rate = mu / (echo.norm[k] + floor_power);
        work[k] = (bin_t){candidate[k].r * rate, candidate[k].i * rate};
    }
    for (int p = 0; p < PARTS; p++) {
        const bin_t *x = echo.history[(echo.head + p) % PARTS];
        for (int k = 0; k < BINS; k++) {
            bin_t update = multiply((bin_t){x[k].r, -x[k].i}, work[k]);
            echo.shadow[p][k].r += update.r;
            echo.shadow[p][k].i += update.i;
        }
    }
    constrain();
    constrain();
}

// 50% overlap-add with a sine analysis and synthesis window. This introduces
// one hop (5 ms) of delay only when the noise suppressor is enabled.
static void suppress_noise(float *mic)
{
    for (int i = 0; i < HOP; i++) {
        work[i] = (bin_t){ns.previous[i] * window[i], 0};
        work[HOP + i] = (bin_t){mic[i] * window[HOP + i], 0};
        ns.previous[i] = mic[i];
    }
    memset(work + 2 * HOP, 0, (FFT - 2 * HOP) * sizeof(bin_t));
    transform(work, false);
    for (int k = 0; k < BINS; k++) {
        float p = energy(work[k]);
        if (!ns.started) {
            ns.power[k] = p;
            ns.noise[k] = fminf(p, 64.0f * HOP);
            ns.gain[k] = 1;
        }
        ns.power[k] += 0.22f * (p - ns.power[k]);
        // Track stationary background. Avoid following strong speech peaks.
        float noise = ns.noise[k] + 1;
        float rate = ns.power[k] < 2.8f * noise ? 0.045f : 0.0015f;
        ns.noise[k] += rate * (ns.power[k] - ns.noise[k]);
        float ratio = ns.power[k] / (1 + ns.noise[k]);
        float gain = sqrtf(fmaxf(0.045f, 1.0f - 1.25f / (ratio + 0.0001f)));
        ns.gain[k] += (gain > ns.gain[k] ? 0.8f : 0.23f) * (gain - ns.gain[k]);
    }
    ns.started = true;
    for (int k = 0; k < BINS; k++) {
        float g = ns.gain[k];
        if (k > 0 && k < BINS - 1) {
            g = 0.5f * g + 0.25f * (ns.gain[k - 1] + ns.gain[k + 1]);
        }
        work[k].r *= g;
        work[k].i *= g;
    }
    transform(work, true);
    for (int i = 0; i < HOP; i++) {
        mic[i] = ns.overlap[i] + work[i].r * window[i];
        ns.overlap[i] = work[HOP + i].r * window[HOP + i];
    }
}

static void normalize_level(void)
{
    float power = 0, peak = 0, lag1 = 0, lag2 = 0;
    for (int i = 0; i < 2 * HOP; i++) {
        power += pcm[i] * pcm[i];
        peak = fmaxf(peak, fabsf(pcm[i]));
        if (i >= 2) {
            lag1 += pcm[i] * pcm[i - 1];
            lag2 += pcm[i] * pcm[i - 2];
        }
    }
    float rms = sqrtf(power / (2 * HOP));
    // Short-lag correlation keeps steady broadband hiss from triggering the
    // gain boost. Hangover covers unvoiced parts of otherwise voiced speech.
    bool voiced = fmaxf(fabsf(lag1), fabsf(lag2)) > 0.40f * power;
    float speed = rms < agc.floor ? 0.12f : (voiced ? 0.0005f : 0.035f);
    agc.floor += speed * (rms - agc.floor);
    bool speech = voiced && rms > fmaxf(4.0f, 2.0f * agc.floor);
    if (speech) agc.hangover = 12;
    else if (agc.hangover) agc.hangover--;
    agc.envelope = fmaxf(rms, 0.96f * agc.envelope);
    // Target approximately -20 dBFS RMS. Gain is bounded to +36 dB and
    // returns to unity on silence. The frame peak sets an independent ceiling.
    float target = agc.hangover ? fminf(64, 3200.0f / (1 + agc.envelope)) : 1;
    if (aec_on && echo.tail) target = fminf(target, echo.gain_limit);
    float limit = 28500.0f / (peak + 1);
    float next = agc.gain + (target < agc.gain ? 0.4f : 0.18f) * (target - agc.gain);
    next = fminf(next, limit);
    float gain = fminf(agc.gain, limit);
    float step = (next - gain) / (2 * HOP);
    for (int i = 0; i < 2 * HOP; i++) {
        gain += step;
        pcm[i] *= gain;
    }
    agc.gain = next;
}

void voice_process(const int16_t mic[160], const int16_t ref[160], int16_t out[160],
                   bool aec, bool denoise, bool level)
{
    if (aec && !aec_on) {
        memset(&echo, 0, sizeof(echo));
        echo.residual_gain = 1;
    }
    if (denoise && !ns_on) memset(&ns, 0, sizeof(ns));
    if (level && !agc_on) agc = (level_t){.floor = 8, .gain = 1};
    aec_on = aec;
    ns_on = denoise;
    agc_on = level;
    for (int i = 0; i < 2 * HOP; i++) pcm[i] = mic[i];
    for (int i = 0; i < 2 * HOP; i += HOP) {
        if (aec && ref) cancel_echo(pcm + i, ref + i);
        if (denoise) suppress_noise(pcm + i);
    }
    if (level) normalize_level();
    for (int i = 0; i < 2 * HOP; i++) {
        out[i] = (int16_t)lroundf(fmaxf(-32768.0f, fminf(32767.0f, pcm[i])));
    }
}
