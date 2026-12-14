// Non-blocking 48 kHz input tap. Only the worker touches the audio processor
// or UART; neither backpressure nor a slow EQ write can stall TDM playback.
#include <math.h>
#include <string.h>
#include "driver/uart.h"
#include "esp_rom_crc.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "capture.h"
#include "voice.h"

enum { VOICE = 1, STEREO = 2, TRIPLE = 3, SYNC_LR = 4, AEC = 1, NS = 2, AGC = 4, MIXREF = 8 };
enum { HALF = BLOCK_FRAMES, N = 2 * HALF, NSAMP = N / 3, TAPS = 85 };
typedef struct {
    uint32_t id;
    uint8_t mode, mic, flags;
} settings_t;
typedef struct {
    settings_t cfg;
    uint32_t seq;
    uint8_t spans[2][6]; // LE byte offset, playback tag and audible frames for each 5 ms
    int16_t data[N][4]; // microphones, right amplifier feedback, digital mono reference
} block_t;

static portMUX_TYPE guard = portMUX_INITIALIZER_UNLOCKED;
static settings_t current;
static TickType_t refreshed;
static QueueHandle_t pending;
static settings_t request(void);
enum { CACHE = 24, MAX_BYTES = 23 + 4 * N + 12 };
static struct {
    uint32_t id, seq;
    unsigned len;
    uint8_t bytes[MAX_BYTES];
} recent[CACHE];

void capture_command(uint32_t id, uint8_t mode, uint8_t mic, uint8_t flags)
{
    if (!id || mode > SYNC_LR || mic > 2 || flags > 15) return;
    portENTER_CRITICAL(&guard);
    if (mode) {
        current = (settings_t){id, mode, mic, flags};
        refreshed = xTaskGetTickCount();
    } else if (current.id == id) {
        current.id = 0;
    }
    portEXIT_CRITICAL(&guard);
}

// Called by the control task. Bound the retry window and never hold a
// spinlock across UART writes. Old sessions are inaccessible after stop.
void capture_resend(uint32_t id, uint32_t seq)
{
    static uint8_t copy[MAX_BYTES];
    if (!id || request().id != id) return;
    unsigned i = seq % CACHE, len = 0;
    portENTER_CRITICAL(&guard);
    if (recent[i].id == id && recent[i].seq == seq) {
        len = recent[i].len;
        memcpy(copy, recent[i].bytes, len);
    }
    portEXIT_CRITICAL(&guard);
    if (len) uart_write_bytes(UART_NUM_0, copy, len);
}

static settings_t request(void)
{
    TickType_t now = xTaskGetTickCount();
    portENTER_CRITICAL(&guard);
    if ((int32_t)(now - refreshed) >= pdMS_TO_TICKS(1100)) current.id = 0;
    settings_t cfg = current;
    portEXIT_CRITICAL(&guard);
    return cfg;
}

void capture_feed(const int16_t input[HALF][4], const int16_t output[HALF][4],
                  uint32_t offset, uint8_t tag, unsigned frames)
{
    static block_t next;
    static unsigned pos;
    settings_t cfg = request();
    if (!cfg.id) {
        next.cfg.id = 0;
        return;
    }
    if (cfg.id != next.cfg.id) {
        next.cfg = cfg;
        pos = next.seq = 0;
    }
    memcpy(&next.data[pos], input, HALF * sizeof(next.data[0]));
    uint8_t *span = next.spans[pos / HALF];
    memcpy(span, &offset, sizeof(offset));
    span[4] = tag;
    span[5] = frames;
    for (int i = 0; i < HALF; i++) {
        next.data[pos + i][3] = i < frames ? (output[i][0] + output[i][1]) / 2 : 0;
    }
    pos += HALF;
    if (pos == N) {
        // Sequence numbers advance on overflow, so the host can mark a gap.
        xQueueSend(pending, &next, 0);
        ++next.seq;
        pos = 0;
    }
}

// Blackman-windowed 6.9 kHz sinc. Decimate all sources with identical
// group delay. The 48 kHz stereo path bypasses this filter entirely.
static const float fir[TAPS] = {
    -0.0000000000f, -0.0000024251f, -0.0000161572f, -0.0000233114f, 0.0000162549f,
    0.0001031828f, 0.0001527932f, 0.0000478816f, -0.0002195378f, -0.0004518926f,
    -0.0003476004f, 0.0002060658f, 0.0008866673f, 0.0010449182f, 0.0002311848f,
    -0.0012257989f, -0.0021808023f, -0.0014608635f, 0.0009699320f, 0.0034930982f,
    0.0037444165f, 0.0006057275f, -0.0042568209f, -0.0069553933f, -0.0042426767f,
    0.0032485887f, 0.0102931399f, 0.0103581259f, 0.0011238217f, -0.0120902124f,
    -0.0187044070f, -0.0106623950f, 0.0096534577f, 0.0282088955f, 0.0277581893f,
    0.0015942244f, -0.0371274646f, -0.0589460610f, -0.0348220078f, 0.0435115298f,
    0.1533401715f, 0.2493963881f, 0.2874943454f, 0.2493963881f, 0.1533401715f,
    0.0435115298f, -0.0348220078f, -0.0589460610f, -0.0371274646f, 0.0015942244f,
    0.0277581893f, 0.0282088955f, 0.0096534577f, -0.0106623950f, -0.0187044070f,
    -0.0120902124f, 0.0011238217f, 0.0103581259f, 0.0102931399f, 0.0032485887f,
    -0.0042426767f, -0.0069553933f, -0.0042568209f, 0.0006057275f, 0.0037444165f,
    0.0034930982f, 0.0009699320f, -0.0014608635f, -0.0021808023f, -0.0012257989f,
    0.0002311848f, 0.0010449182f, 0.0008866673f, 0.0002060658f, -0.0003476004f,
    -0.0004518926f, -0.0002195378f, 0.0000478816f, 0.0001527932f, 0.0001031828f,
    0.0000162549f, -0.0000233114f, -0.0000161572f, -0.0000024251f, -0.0000000000f,
};
static int16_t window[TAPS - 1 + N][4];

static void decimate(const block_t *b, int16_t dst[4][NSAMP])
{
    memcpy(window + TAPS - 1, b->data, sizeof(b->data));
    for (int i = 0; i < NSAMP; i++) {
        float a = 0, c = 0, d = 0, e = 0;
        for (int k = 0; k < TAPS; k++) {
            const int16_t *s = window[3 * i + k];
            a += fir[k] * s[0];
            c += fir[k] * s[1];
            d += fir[k] * s[2];
            e += fir[k] * s[3];
        }
        const float v[] = {a, c, d, e};
        for (int ch = 0; ch < 4; ch++) {
            float x = v[ch];
            dst[ch][i] = x > 32767 ? 32767 : x < -32768 ? -32768 : (int16_t)lroundf(x);
        }
    }
    memmove(window, window + N, (TAPS - 1) * sizeof(window[0]));
}

static void emit_block(const block_t *b)
{
    static int16_t down[4][NSAMP], near[NSAMP], clean[NSAMP];
    static int16_t pcm[2 * N];
    static uint8_t packet[MAX_BYTES];
    const settings_t cfg = b->cfg;
    int channel = 2;
    unsigned size;
    if (cfg.mode == STEREO || cfg.mode == SYNC_LR) {
        for (int i = 0; i < N; ++i) {
            pcm[2*i] = b->data[i][0];
            pcm[2*i+1] = b->data[i][1];
        }
        size = sizeof(pcm);
    } else {
        decimate(b, down);
        if (cfg.mode == VOICE) {
            if (cfg.flags & MIXREF) channel = 3;
            for (int i = 0; i < NSAMP; ++i) {
                near[i] = cfg.mic ? down[cfg.mic-1][i] : (down[0][i] + down[1][i]) / 2;
            }
            voice_process(near, down[channel], clean, cfg.flags & AEC, cfg.flags & NS, cfg.flags & AGC);
            for (int i = 0; i < NSAMP; ++i) {
                pcm[2*i] = clean[i];
                pcm[2*i+1] = near[i];
            }
            size = 4 * NSAMP;
        } else {
            for (int i = 0; i < NSAMP; ++i) {
                for (int j = 0; j < 3; j++) pcm[3*i + j] = down[j][i];
            }
            size = 6 * NSAMP;
        }
    }
    uint64_t sum = 0;
    for (int i = 0; i < N; ++i) {
        int x = b->data[i][channel];
        sum += x * x;
    }
    int16_t ref_db = sum ? lroundf(100.0f * log10f((float)sum / N / 1073741824.0f)) : -960;
    if (ref_db < -960) ref_db = -960;

    // LE magic, byte count, mode, flags, capture ID, 10ms slot, dBFS x10.
    // One uart_write_bytes call keeps status/REG lines outside the binary block.
    memcpy(packet, "PCM2", 4);
    packet[6] = cfg.mode;
    packet[7] = cfg.flags;
    memcpy(packet + 8, &cfg.id, 4);
    memcpy(packet + 12, &b->seq, 4);
    memcpy(packet + 16, &ref_db, 2);
    memcpy(packet + 18, pcm, size);
    if (cfg.mode == SYNC_LR) {
        // Only 12 extra bytes per packet. The host retains the *actual*
        // stereo data it sent and reconstructs each DMA write, including
        // prebuffer, partial blocks, underruns, pause and track changes.
        memcpy(packet + 18 + size, b->spans, sizeof(b->spans));
        size += sizeof(b->spans);
    }
    packet[4] = size;
    packet[5] = size >> 8;
    uint32_t crc = esp_rom_crc32_le(0, packet + 4, size + 14);
    memcpy(packet + 18 + size, &crc, 4);
    packet[22 + size] = '\n';
    if (request().id == cfg.id) {
        unsigned i = b->seq % CACHE;
        portENTER_CRITICAL(&guard);
        recent[i].id = cfg.id;
        recent[i].seq = b->seq;
        recent[i].len = size + 23;
        memcpy(recent[i].bytes, packet, size + 23);
        portEXIT_CRITICAL(&guard);
        uart_write_bytes(UART_NUM_0, packet, size + 23);
    }
}

static void transmit(void *arg)
{
    static block_t b;
    uint32_t id = 0, next = 0;
    for (;;) {
        if (!xQueueReceive(pending, &b, portMAX_DELAY)) continue;
        if (request().id != b.cfg.id) continue;
        if (id != b.cfg.id || next != b.seq) {
            id = b.cfg.id;
            memset(window, 0, sizeof(window));
            voice_reset();
        }
        next = b.seq + 1;
        emit_block(&b);
    }
}

void capture_init(void)
{
    pending = xQueueCreate(12, sizeof(block_t));
    if (!pending || xTaskCreatePinnedToCore(transmit, "capture", 10240, NULL, 7, NULL, 1) != pdPASS) {
        abort();
    }
}
