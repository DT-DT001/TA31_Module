#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

// Start ESP32-P4 I2S first (MCLK 24.576 MHz, PCM-A, 48 kHz, 4 x 16 bits).
esp_err_t codec_init(void);
uint8_t codec_address(void);
esp_err_t codec_read(uint8_t reg, uint8_t *val);

// Serialize these calls on the control task. Volume -60..-6 dB,
// microphone gains 0..30 dB, EQ gains -9..+9 dB from low to high.
esp_err_t codec_config(bool hp, int volume_db, bool mute, int gain1_db, int gain2_db,
                       bool eq_on, const int8_t bands[10], bool headset);
esp_err_t codec_loopback(bool enable);
esp_err_t codec_mbias(unsigned choice);

// Safe on the streaming task. This only requests PAEN, subject to output
// selection, mute, loopback and protection during codec reconfiguration.
void codec_pa(bool enable);
bool codec_pa_active(void);
