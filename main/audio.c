// ESP32-P4 audio bridge. UART0 is shared with the ROM loader and boot log.
#include <inttypes.h>
#include <math.h>
#include <string.h>
#include <stdio.h>
#include "driver/gpio.h"
#include "driver/i2s_tdm.h"
#include "driver/uart.h"
#include "esp_rom_crc.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "codec.h"
#include "capture.h"

#define RATE 48000
#define FRAMES BLOCK_FRAMES
#define CAPACITY 65536
#define PREBUFFER 28800
#define PACKET 4096
#define PORT UART_NUM_0
#define BAUD 3000000

static i2s_chan_handle_t tx, rx;
static esp_err_t init_error, cfg_error;
static uint32_t bad_crc, config_id;
static portMUX_TYPE lock = portMUX_INITIALIZER_UNLOCKED;
static uint8_t fifo[CAPACITY];
static struct {
    uint32_t played, accepted, underruns;
    unsigned tag;
    bool running, eof;
} stream;
// Telemetry remains RMS only. PCM upload requires a live recording request.
static uint64_t power_sum[3];
static uint32_t sample_count;

static void start_clocks(void)
{
    i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    chan.dma_frame_num = FRAMES;
    chan.auto_clear = true;
    ESP_ERROR_CHECK(i2s_new_channel(&chan, &tx, &rx));
    i2s_tdm_config_t cfg = {
        .clk_cfg = I2S_TDM_CLK_DEFAULT_CONFIG(RATE),
        .slot_cfg = I2S_TDM_PCM_SHORT_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                     I2S_SLOT_MODE_STEREO, 0x0f),
        .gpio_cfg = {.mclk = 4, .bclk = 6, .ws = 9, .dout = 11, .din = 10},
    };
    cfg.clk_cfg.mclk_multiple = I2S_MCLK_MULTIPLE_512;
    ESP_ERROR_CHECK(i2s_channel_init_tdm_mode(tx, &cfg));
    ESP_ERROR_CHECK(i2s_channel_init_tdm_mode(rx, &cfg));
    ESP_ERROR_CHECK(i2s_channel_enable(tx));
    ESP_ERROR_CHECK(i2s_channel_enable(rx));
}

// Producers/consumers use monotonically increasing byte positions. Start/seek
// changes the stream tag, making in-flight packets from a former stream stale.
static unsigned take_audio(int16_t *pcm, uint32_t *offset, uint8_t *tag)
{
    portENTER_CRITICAL(&lock);
    *offset = stream.played;
    *tag = stream.tag;
    uint32_t ready = stream.accepted - stream.played;
    if (ready >= PREBUFFER || (stream.eof && ready)) stream.running = true;
    unsigned n = 0;
    if (stream.running) {
        n = ready < FRAMES * 4 ? ready : FRAMES * 4;
        unsigned pos = stream.played % CAPACITY;
        unsigned part = n < CAPACITY - pos ? n : CAPACITY - pos;
        memcpy(pcm, fifo + pos, part);
        memcpy((uint8_t *)pcm + part, fifo, n - part);
        stream.played += n;
        if (n < FRAMES * 4 || (stream.eof && n == ready)) {
            stream.running = false;
            if (!stream.eof) stream.underruns++;
        }
    }
    portEXIT_CRITICAL(&lock);
    return n / 4;
}

static void audio_task(void *arg)
{
    static int16_t out[FRAMES][4], in[FRAMES][4], stereo[FRAMES * 2];
    unsigned tail = 0;
    for (;;) {
        uint32_t offset;
        uint8_t tag;
        unsigned frames = take_audio(stereo, &offset, &tag);
        if (frames) {
            if (!tail) codec_pa(true); // TX DMA latency lets the amplifier settle
            tail = 14;
        } else if (tail && --tail == 0) {
            codec_pa(false);
        }
        memset(out, 0, sizeof(out));
        for (unsigned i = 0; i < frames; i++) {
            out[i][0] = stereo[i * 2];
            out[i][1] = stereo[i * 2 + 1];
        }
        size_t bytes;
        if (i2s_channel_write(tx, out, sizeof(out), &bytes, 100) != ESP_OK ||
            bytes != sizeof(out) ||
            i2s_channel_read(rx, in, sizeof(in), &bytes, 100) != ESP_OK ||
            bytes != sizeof(in)) {
            codec_pa(false);
            abort();
        }
        capture_feed(in, out, offset, tag, codec_pa_active() ? frames : 0);
        uint64_t sum[3] = {0};
        for (unsigned i = 0; i < FRAMES; i++) {
            for (int j = 0; j < 3; j++) {
                int x = in[i][j];
                sum[j] += x * x;
            }
        }
        portENTER_CRITICAL(&lock);
        for (int j = 0; j < 3; j++) power_sum[j] += sum[j];
        sample_count += FRAMES;
        portEXIT_CRITICAL(&lock);
    }
}

static void report(void)
{
    uint64_t rms[3];
    portENTER_CRITICAL(&lock);
    memcpy(rms, power_sum, sizeof(rms));
    memset(power_sum, 0, sizeof(power_sum));
    unsigned count = sample_count;
    sample_count = 0;
    typeof(stream) s = stream;
    portEXIT_CRITICAL(&lock);

    int db[3] = {-960, -960, -960};
    for (int j = 0; j < 3; j++) {
        if (count && rms[j]) {
            db[j] = lroundf(100.0f * log10f((float)rms[j] / count / 1073741824.0f));
            if (db[j] < -960) db[j] = -960;
        }
    }
    char line[192];
    int len = snprintf(line, sizeof(line),
        "ACB1 %u %d %u %"PRIu32" %"PRIu32" %"PRIu32" %"PRIu32" %"PRIu32" %d %d %d %d %d\n",
        codec_address(), init_error ? init_error : cfg_error, s.tag, s.played, s.accepted,
        s.underruns, bad_crc, config_id, db[0], db[1], db[2], s.eof, gpio_get_level(7));
    uart_write_bytes(PORT, line, len);
}

static void handle(char op, uint8_t tag, uint32_t offset, const uint8_t *p, unsigned n)
{
    if (init_error) return;
    if (op == 'H' && !n) {
        // Out-of-band capability probe. Preserve the original ACB1 report.
        static const char caps[] = "CAP MIC4\n";
        uart_write_bytes(PORT, caps, sizeof(caps) - 1);
    } else if (op == 'C' && (n == 16 || n == 17 || (n == 18 && p[17] <= 1))) {
        const int8_t *args = (const int8_t *)p;
        cfg_error = codec_mbias(n >= 17 ? p[16] : 2);
        if (cfg_error == ESP_OK) {
            cfg_error = codec_config(args[0], args[1], args[2], args[3], args[4], args[5], args + 6, n == 18 && p[17]);
        }
        config_id = offset;
    } else if (op == 'M' && n == 3) {
        capture_command(offset, p[0], p[1], p[2]);
    } else if (op == 'N' && n == 4) {
        uint32_t seq;
        memcpy(&seq, p, sizeof(seq));
        capture_resend(offset, seq);
    } else if (op == 'R' && n == 1) {
        uint8_t value = 0;
        esp_err_t err = codec_read(p[0], &value);
        char line[50];
        int len = snprintf(line, sizeof(line), "REG %02X %02X %d\n", p[0], value, err);
        uart_write_bytes(PORT, line, len);
    } else if (op == 'B' && n == 1) {
        cfg_error = codec_loopback(p[0]);
    } else {
        portENTER_CRITICAL(&lock);
        if (op == 'S' && !n) {
            memset(&stream, 0, sizeof(stream));
            stream.tag = tag;
        } else if (stream.tag == tag && offset == stream.accepted && !stream.eof) {
            if (op == 'D' && n && !(n % 4) &&
                n <= CAPACITY - (stream.accepted - stream.played)) {
                unsigned pos = offset % CAPACITY;
                unsigned part = n < CAPACITY - pos ? n : CAPACITY - pos;
                memcpy(fifo + pos, p, part);
                memcpy(fifo, p + part, n - part);
                stream.accepted += n;
            } else if (op == 'E' && !n) stream.eof = true;
        }
        portEXIT_CRITICAL(&lock);
    }
}

// Header "ACB1", length LE16, op, stream tag, offset LE32; payload; CRC32
// over everything except sync word and CRC itself. Resync after USB byte loss.
static void serial_task(void)
{
    static uint8_t buf[PACKET * 2 + 32];
    size_t used = 0;
    int64_t next = 0;
    for (;;) {
        size_t waiting = 0;
        uart_get_buffered_data_len(PORT, &waiting);
        if (waiting > sizeof(buf) - used) waiting = sizeof(buf) - used;
        int n = uart_read_bytes(PORT, buf + used, waiting ? waiting : 1, pdMS_TO_TICKS(4));
        if (n > 0) used += n;
        size_t start = 0;
        while (used - start >= 12) {
            uint8_t *h = buf + start;
            unsigned len = h[4] | (h[5] << 8);
            if (memcmp(h, "ACB1", 4) || len > PACKET) {
                start++;
                continue;
            }
            if (used - start < len + 16) break;
            uint32_t crc, offset;
            memcpy(&offset, h + 8, 4);
            memcpy(&crc, h + 12 + len, 4);
            if (esp_rom_crc32_le(0, h + 4, len + 8) != crc) {
                bad_crc++;
                start++;
                continue;
            }
            handle(h[6], h[7], offset, h + 12, len);
            start += len + 16;
        }
        if (start) {
            used -= start;
            memmove(buf, buf + start, used);
        }
        int64_t now = esp_timer_get_time();
        if (now >= next) {
            report();
            next = now + 20000;
        }
    }
}

void app_main(void)
{
    ESP_ERROR_CHECK(gpio_set_level(8, 0));
    ESP_ERROR_CHECK(gpio_set_direction(8, GPIO_MODE_OUTPUT));
    start_clocks();
    init_error = codec_init();
    if (!init_error) {
        const int8_t flat[10] = {0};
        init_error = codec_config(false, -36, false, 24, 24, false, flat, false);
    }
    if (!init_error) {
        capture_init();
        if (xTaskCreatePinnedToCore(audio_task, "tdm", 4096, NULL, 12, NULL, 1) != pdPASS) abort();
    }
    printf("AC101B addr=0x%02X init=%s, UART0 -> %d\n",
           codec_address(), esp_err_to_name(init_error), BAUD);
    fflush(stdout);
    vTaskDelay(pdMS_TO_TICKS(60));
    ESP_ERROR_CHECK(uart_driver_install(PORT, 49152, 12288, 0, NULL, 0));
    ESP_ERROR_CHECK(uart_set_baudrate(PORT, BAUD));
    ESP_ERROR_CHECK(uart_set_rx_full_threshold(PORT, 64));
    ESP_ERROR_CHECK(uart_set_rx_timeout(PORT, 4));
    serial_task();
}
