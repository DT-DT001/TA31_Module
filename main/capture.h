#pragma once
#include <stdint.h>
#include <stdbool.h>

#define BLOCK_FRAMES 240
void capture_init(void);
// A nonzero ID is valid only while the PC keeps refreshing it.
void capture_command(uint32_t id, uint8_t mode, uint8_t mic, uint8_t flags);
void capture_resend(uint32_t id, uint32_t seq);
void capture_feed(const int16_t input[BLOCK_FRAMES][4], const int16_t output[BLOCK_FRAMES][4],
                  uint32_t offset, uint8_t tag, unsigned frames);
