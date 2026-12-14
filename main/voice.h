#pragma once

#include <stdbool.h>
#include <stdint.h>

// One stream, mono signed PCM at 16 kHz. Call only from the audio worker.
// Reset before first use and after a microphone or reference source change.
void voice_reset(void);
void voice_process(const int16_t mic[160], const int16_t ref[160], int16_t out[160],
                   bool aec, bool ns, bool agc);
