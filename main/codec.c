// AC101B, X-Powers datasheet v1.0, sections 7.2 and 7.3. This device uses
// 8-bit register addresses AND 8-bit data, unlike AC101.
#include "codec.h"

#include <math.h>
#include <string.h>
#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "esp_check.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#define TAG "AC101B"
#define CHECK(expr) ESP_RETURN_ON_ERROR((expr), TAG, "%s", #expr)

enum {
    SDA = GPIO_NUM_2, SCK = GPIO_NUM_3, RESET_N = GPIO_NUM_5,
    IRQ = GPIO_NUM_7, PAEN = GPIO_NUM_8, TIMEOUT_MS = 80,
};

static i2c_master_bus_handle_t bus;
static i2c_master_dev_handle_t dev;
static uint8_t address;
static bool ready, hp_active, loopback, headset_active;
static uint8_t volume, pga[2];
static bool eq_active;
static int8_t eq_gain[10];

// No bus transaction or delay inside the spinlock. A simultaneous PA request
// during a route change only takes effect once that change has succeeded.
static portMUX_TYPE pa_lock = portMUX_INITIALIZER_UNLOCKED;
static bool pa_requested, pa_allowed;

bool codec_pa_active(void)
{
    portENTER_CRITICAL(&pa_lock);
    bool active = pa_requested && pa_allowed;
    portEXIT_CRITICAL(&pa_lock);
    return active;
}

void codec_pa(bool enable)
{
    portENTER_CRITICAL(&pa_lock);
    pa_requested = enable;
    gpio_set_level(PAEN, pa_allowed && pa_requested);
    portEXIT_CRITICAL(&pa_lock);
}

static void permit_pa(bool allow)
{
    portENTER_CRITICAL(&pa_lock);
    pa_allowed = allow;
    gpio_set_level(PAEN, pa_allowed && pa_requested);
    portEXIT_CRITICAL(&pa_lock);
}

static void delay_ms(unsigned ms)
{
    vTaskDelay(pdMS_TO_TICKS(ms) + 1);
}

uint8_t codec_address(void)
{
    return address;
}

esp_err_t codec_read(uint8_t reg, uint8_t *val)
{
    if (!dev) return ESP_ERR_INVALID_STATE;
    if (!val) return ESP_ERR_INVALID_ARG;
    return i2c_master_transmit_receive(dev, &reg, 1, val, 1, TIMEOUT_MS);
}

static esp_err_t wr(uint8_t reg, uint8_t data)
{
    const uint8_t bytes[] = {reg, data};
    esp_err_t err = i2c_master_transmit(dev, bytes, sizeof(bytes), TIMEOUT_MS);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "reg %02x <- %02x: %s", reg, data, esp_err_to_name(err));
    }
    return err;
}

static esp_err_t expect(uint8_t reg, uint8_t expected)
{
    uint8_t val;
    CHECK(codec_read(reg, &val));
    ESP_RETURN_ON_FALSE(val == expected, ESP_ERR_INVALID_RESPONSE, TAG,
                        "reg %02x read %02x, expected %02x", reg, val, expected);
    return ESP_OK;
}

static esp_err_t find_chip(void)
{
    if (!bus) {
        const i2c_master_bus_config_t cfg = {
            .i2c_port = I2C_NUM_0, .sda_io_num = SDA, .scl_io_num = SCK,
            .clk_source = I2C_CLK_SRC_DEFAULT, .glitch_ignore_cnt = 7,
            .flags.enable_internal_pullup = true,
        };
        CHECK(i2c_new_master_bus(&cfg, &bus));
    }
    if (dev) {
        CHECK(i2c_master_bus_rm_device(dev));
        dev = NULL;
    }
    address = 0;
    // R7 selects 0x3D. R5 is the alternative strap. Only write to a verified ID.
    for (uint8_t a = 0x3d; a <= 0x3e; a++) {
        esp_err_t err = i2c_master_probe(bus, a, TIMEOUT_MS);
        if (err == ESP_ERR_NOT_FOUND) continue;
        CHECK(err);
        const i2c_device_config_t cfg = {
            .device_address = a, .dev_addr_length = I2C_ADDR_BIT_LEN_7,
            .scl_speed_hz = 100000,
        };
        CHECK(i2c_master_bus_add_device(bus, &cfg, &dev));
        uint8_t id;
        CHECK(codec_read(0, &id));
        ESP_LOGI(TAG, "I2C 0x%02x ID=0x%02x", a, id);
        if (id == 0x17) {
            address = a;
            return ESP_OK;
        }
        CHECK(i2c_master_bus_rm_device(dev));
        dev = NULL;
    }
    ESP_LOGE(TAG, "No AC101B ID 0x17 at 0x3D/0x3E. Check VCC, GND, SDA2, SCK3, RST5");
    return ESP_ERR_NOT_FOUND;
}

static esp_err_t power_on(void)
{
    CHECK(wr(0x00, 0x34));
    delay_ms(10);
    CHECK(expect(0x00, 0x17));
    CHECK(wr(0x85, 0));     // mute both DAC channels before enabling the outputs
    CHECK(wr(0x86, 0));
    CHECK(wr(0x02, 0x0c));  // oscillator
    CHECK(wr(0x03, 0x5c));  // DLDO normal, default voltage
    CHECK(wr(0x04, 0x91));  // ALDO 2.995 V, analog bias
    CHECK(wr(0x05, 0x19));  // VRP 2.995 V, headphone LDO off
    CHECK(wr(0x06, 0x5d));  // DAC op-amp bias
    CHECK(wr(0x01, 0x40));  // VRA1 buffer with accelerated startup
    for (int i = 0; i < 50; i++) {
        uint8_t val;
        CHECK(codec_read(0x04, &val));
        if (val & 2) {
            CHECK(wr(0x01, 0xc0));
            return ESP_OK;
        }
        delay_ms(10);
    }
    ESP_LOGE(TAG, "AVCC_POR timeout, check AVCC at C9");
    return ESP_ERR_TIMEOUT;
}

esp_err_t codec_init(void)
{
    ready = false;
    permit_pa(false);
    codec_pa(false);
    CHECK(gpio_set_level(RESET_N, 0));
    const gpio_config_t outputs = {
        .pin_bit_mask = (1ULL << PAEN) | (1ULL << RESET_N), .mode = GPIO_MODE_OUTPUT,
    };
    const gpio_config_t input = {.pin_bit_mask = 1ULL << IRQ, .mode = GPIO_MODE_INPUT};
    CHECK(gpio_config(&outputs));
    CHECK(gpio_config(&input));
    delay_ms(10);
    CHECK(gpio_set_level(RESET_N, 1));
    delay_ms(30);
    CHECK(find_chip());
    CHECK(power_on());

    static const uint8_t setup[][2] = {
        {0x07, 0xb0},                 // MBIAS 2.09 V feeds U1 and U2
        {0x08, 0x10},                 // HBIAS off until MIC4 is explicitly selected
        {0x78, 0x01},                 // jack sensing only, no automatic routing
        {0x31, 0x05},                 // falling edge drives, rising edge samples
        {0x32, 0x10}, {0x33, 0x3f},   // frame sync high for 1 of 64 BCLK cycles
        {0x34, 0x04}, {0x35, 0x33},   // PCM A, one-bit offset, 16-bit words and slots
        {0x36, 0x30},                 // MSB first, linear PCM
        {0x38, 0x03}, {0x39, 0x07},   // SDOUT has 4 slots, final slot driven zero
        {0x3b, 0x00}, {0x3c, 0x24},   // MIC1, MIC2, external MIC3 (right PA return)
        {0x40, 0x03}, {0x41, 0x03},   // SDIN has 4 slots, only accept slots 0 and 1
        {0x43, 0x00}, {0x44, 0x10},   // stereo DAC L/R
        {0x60, 0x03},                 // 24.576 MHz / 4 / 128 = 48 kHz
        {0x30, 0x16}, {0x20, 0x01}, {0x30, 0x17}, // SDO+TX+RX, MCLK, global enable
        {0x24, 0x80}, {0x28, 0x80}, {0x2c, 0x80}, // AMIC1..3, no internal SPOR tap
        {0x26, 0xc0}, {0x2a, 0xc0}, {0x2e, 0xc0}, // PGAs initially at unity
        {0x66, 0x07},                 // DC removal on all three ADC channels
        {0x1d, 0x12},                 // extra 12 dB analog attenuation for headphones
        {0x09, 0xc0}, {0x0b, 0xc0},   // stereo DAC and line outputs, PAEN still low
        {0x81, 0x04}, {0x81, 0x07},
    };
    for (size_t i = 0; i < sizeof(setup) / sizeof(setup[0]); i++) {
        CHECK(wr(setup[i][0], setup[i][1]));
    }
    delay_ms(20);
    CHECK(wr(0x61, 0x88));
    CHECK(wr(0x61, 0x8f));
    CHECK(expect(0x30, 0x17));
    CHECK(expect(0x3c, 0x24));
    CHECK(expect(0x60, 0x03));
    CHECK(expect(0x61, 0x8f));
    CHECK(expect(0x81, 0x07));
    hp_active = loopback = eq_active = headset_active = false;
    memset(eq_gain, 0, sizeof(eq_gain));
    volume = 0;
    pga[0] = pga[1] = 0xc0;
    ready = true;
    return ESP_OK;
}

static esp_err_t set_output(bool hp)
{
    // DAC stays clocked for both destinations. Switch only with muted DAC
    // and PAEN low, then allow the charge pump / coupling caps to settle.
    if (hp) {
        CHECK(wr(0x0b, 0));
        CHECK(wr(0x05, 0x99));
        CHECK(wr(0x19, 0x41));
        CHECK(wr(0x1a, 0xf0));
        delay_ms(20);
        CHECK(wr(0x19, 0xc1));
        CHECK(wr(0x19, 0xe1));
    } else {
        CHECK(wr(0x19, 0xc1));
        CHECK(wr(0x19, 0x41));
        CHECK(wr(0x19, 0x01));
        CHECK(wr(0x05, 0x19));
        CHECK(wr(0x0b, 0xc0));
    }
    delay_ms(20);
    hp_active = hp;
    return ESP_OK;
}

static esp_err_t set_volume(uint8_t code)
{
    if (volume == code) return ESP_OK;
    CHECK(wr(0x85, code));
    CHECK(wr(0x86, code));
    volume = code;
    return ESP_OK;
}

static esp_err_t set_pga(int mic, int db)
{
    // Nearest supported gain: 0, 6, 9, 10, ... 36 dB. Preserve OTA bias.
    uint8_t code = 0xc0 | (db < 4 ? 0 : db < 8 ? 1 : db < 9 ? 4 : db - 5);
    if (pga[mic] != code) {
        CHECK(wr(mic ? 0x2a : 0x26, code));
        pga[mic] = code;
    }
    return ESP_OK;
}

static esp_err_t write_band(int band, int db)
{
    static const int hz[] = {63, 125, 250, 500, 1000, 2000, 4000, 8000, 12000, 16000};
    const int unity = 65536;
    int coef[5] = {unity, 0, 0, 0, 0};
    if (db) {
        // Peaking biquad, Q=1.4. Datasheet §7.2.8.1 uses 1+a1*z^-1+a2*z^-2.
        // Enforce b1=a1 and b0+b2=1+a2 after rounding to keep DC gain at unity.
        const float w = 6.28318530718f * hz[band] / 48000.0f;
        const float a = powf(10.0f, db / 40.0f);
        const float alpha = sinf(w) / 2.8f;
        const float scale = unity / (1.0f + alpha / a);
        coef[0] = lroundf((1.0f + alpha * a) * scale);
        coef[1] = coef[3] = lroundf(-2.0f * cosf(w) * scale);
        coef[4] = lroundf((1.0f - alpha / a) * scale);
        coef[2] = unity + coef[4] - coef[0];
    }
    for (int ch = 0; ch < 2; ch++) {
        uint8_t selector = (ch << 7) | band;
        CHECK(wr(0x88, selector));
        CHECK(expect(0x88, selector));
        for (int i = 0; i < 5; i++) {
            uint32_t bits = (uint32_t)coef[i] & 0x1fffff; // signed Q5.16
            uint8_t reg = 0x90 + 3 * i;
            CHECK(wr(reg, bits >> 16));
            CHECK(wr(reg + 1, bits >> 8));
            CHECK(wr(reg + 2, bits));
        }
    }
    eq_gain[band] = db;
    return ESP_OK;
}

// AC101B rev. 1.0 pp. 29, 39-41, 59. MIC4 and the second board mic
// share ADC2, its PGA and slot 1. The headphone DAC is independent.
static esp_err_t select_adc2(bool headset)
{
    if (headset_active == headset) return ESP_OK;
    CHECK(wr(0x61, 0x8d));       // gate only ADC2 digital output
    if (headset) {
        // Manual 2.09 V bias through R15. No button/current-sensing ADC.
        CHECK(wr(0x08, 0x16));
        delay_ms(25);
        CHECK(wr(0x28, 0x81));   // ADC2 on, MIC4P/N
    } else {
        CHECK(wr(0x28, 0x80));   // ADC2 on, MIC2P/N
        CHECK(wr(0x08, 0x10));
    }
    CHECK(expect(0x08, headset ? 0x16 : 0x10));
    CHECK(expect(0x28, headset ? 0x81 : 0x80));
    CHECK(wr(0x61, 0x8f));
    CHECK(expect(0x61, 0x8f));
    headset_active = headset;
    return ESP_OK;
}

static esp_err_t apply_config(bool hp, uint8_t target, int gain1, int gain2,
                              bool eq_on, const int8_t bands[10], bool headset)
{
    bool update_eq = eq_on != eq_active ||
                     (eq_on && memcmp(eq_gain, bands, sizeof(eq_gain)));
    if (!target || hp != hp_active || update_eq || (hp && headset != headset_active)) {
        permit_pa(false);
        CHECK(set_volume(0));
    }
    if (hp != hp_active) {
        delay_ms(10);
        CHECK(set_output(hp));
    }
    CHECK(select_adc2(headset));
    CHECK(set_pga(0, gain1));
    CHECK(set_pga(1, gain2));
    if (update_eq) {
        // Bypass both channels while changing the coefficient window.
        if (eq_active) CHECK(wr(0x87, 0));
        if (eq_on) {
            for (int i = 0; i < 10; i++) {
                if (eq_gain[i] != bands[i]) CHECK(write_band(i, bands[i]));
            }
            CHECK(wr(0x87, 0x33)); // groups 1..5 and 6..10, left and right
        }
        eq_active = eq_on;
    }
    CHECK(set_volume(target));
    permit_pa(!loopback && !hp && target != 0);
    return ESP_OK;
}

static esp_err_t fail_closed(esp_err_t err)
{
    if (err != ESP_OK) {
        // A partial I2C transaction invalidates cached register values.
        permit_pa(false);
        gpio_set_level(RESET_N, 0);
        ready = false;
    }
    return err;
}

esp_err_t codec_config(bool hp, int volume_db, bool mute, int gain1_db, int gain2_db,
                       bool eq_on, const int8_t bands[10], bool headset)
{
    if (!ready) return ESP_ERR_INVALID_STATE;
    if (!bands || volume_db < -60 || volume_db > -6 ||
        gain1_db < 0 || gain1_db > 30 || gain2_db < 0 || gain2_db > 30) {
        return ESP_ERR_INVALID_ARG;
    }
    int boost = 0;
    for (int i = 0; i < 10; i++) {
        if (bands[i] < -9 || bands[i] > 9) return ESP_ERR_INVALID_ARG;
        if (eq_on && bands[i] > boost) boost = bands[i];
    }
    // Reserve extra headroom for adjacent boosted bands. Headphone attenuation
    // is analog (0x1D), the speaker path needs the same 12 dB before the PA.
    int db = volume_db - (hp ? 0 : 12) - 2 * boost;
    if (db < -64) db = -64;
    uint8_t target = mute ? 0 : 0x81 + 2 * db;
    return fail_closed(apply_config(hp, target, gain1_db, gain2_db, eq_on, bands, headset));
}

static esp_err_t select_loopback(bool enable)
{
    // The two digital taps replace the ADC data and leave MIC3 untouched.
    // Keep the digital DAC running but turn both analog DACs off for the test.
    permit_pa(false);
    if (enable) CHECK(wr(0x09, 0));
    CHECK(wr(0x6d, enable ? 0x02 : 0x01));
    CHECK(wr(0x6e, enable ? 0x03 : 0x01));
    if (!enable) CHECK(wr(0x09, 0xc0));
    loopback = enable;
    permit_pa(!loopback && !hp_active && volume != 0);
    return ESP_OK;
}

esp_err_t codec_loopback(bool enable)
{
    if (!ready) return ESP_ERR_INVALID_STATE;
    if (loopback == enable) return ESP_OK;
    return fail_closed(select_loopback(enable));
}

esp_err_t codec_mbias(unsigned choice)
{
    // Off, 1.88, 2.09, 2.33, 2.50 V. Leave the chopper at its reset setting.
    static const uint8_t settings[] = {0x30, 0x90, 0xb0, 0xd0, 0xf0};
    if (!ready) return ESP_ERR_INVALID_STATE;
    if (choice >= sizeof(settings)) return ESP_ERR_INVALID_ARG;
    uint8_t val;
    CHECK(codec_read(0x07, &val));
    if (val != settings[choice]) {
        CHECK(wr(0x07, settings[choice]));
        CHECK(expect(0x07, settings[choice]));
    }
    return ESP_OK;
}
