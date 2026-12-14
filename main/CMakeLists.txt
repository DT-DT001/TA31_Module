idf_component_register(SRCS "audio.c" "codec.c" "capture.c" "voice.c"
    INCLUDE_DIRS "."
    PRIV_REQUIRES esp_driver_uart esp_driver_gpio esp_driver_i2s esp_driver_i2c esp_timer esp_rom)
