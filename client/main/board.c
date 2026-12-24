#include "audio.h"
#include "driver/gpio.h"
#include "esp_codec_dev.h"
#include "driver/i2c_master.h"
#include "driver/i2s_std.h"
#include "driver/i2s_tdm.h"
#include "esp_codec_dev_defaults.h"
#include "led_strip.h"
#include "esp_log.h"

static led_strip_handle_t leds;
static i2c_master_dev_handle_t expander;
#include "config.h"
void start_codec(void *bus);
void light(uint32_t rgb) {
    for (int i = 0; i < 6; i++)
        led_strip_set_pixel(leds, i, rgb >> 16, (rgb >> 8) & 255, rgb & 255);
    led_strip_refresh(leds);
}
// KEY1-KEY3 are active-low inputs on TCA9555 port 1 bits 1-3.
static bool expander_pressed(void) {
    if (!expander)
        return false;
    uint8_t reg = 1, in;
    if (i2c_master_transmit_receive(expander, &reg, 1, &in, 1, 50) != ESP_OK)
        return false;
    return (in & 0x0e) != 0x0e;
}
bool pressed(void) {
    return !gpio_get_level(BOOT_BUTTON_GPIO) || expander_pressed();
}
void board_init(void) {
    gpio_config_t key = {.pin_bit_mask = 1, .mode = GPIO_MODE_INPUT, .pull_up_en = 1};
    ESP_ERROR_CHECK(gpio_config(&key));
    led_strip_config_t strip = {.strip_gpio_num = BUILTIN_LED_GPIO, .max_leds = 6};
    led_strip_rmt_config_t rmt = {.resolution_hz = 10000000};
    ESP_ERROR_CHECK(led_strip_new_rmt_device(&strip, &rmt, &leds));
    light(0x140e06);
    i2c_master_bus_handle_t bus;
    i2c_master_bus_config_t cfg = {.i2c_port = 0,
                                   .clk_source = I2C_CLK_SRC_DEFAULT,
                                   .sda_io_num = I2C_SDA_IO,
                                   .scl_io_num = I2C_SCL_IO,
                                   .glitch_ignore_cnt = 7,
                                   .flags.enable_internal_pullup = true};
    ESP_ERROR_CHECK(i2c_new_master_bus(&cfg, &bus));
    // TCA9555 P10 drives PA enable. P11-P13 are active-low KEY1-KEY3 inputs.
    // Preserve unrelated pins.
    i2c_device_config_t io = {.device_address = 0x20, .scl_speed_hz = 100000};
    ESP_ERROR_CHECK(i2c_master_bus_add_device(bus, &io, &expander));
    for (uint8_t reg = 3; reg <= 7; reg += 4) {
        uint8_t w[2] = {reg, 0};
        ESP_ERROR_CHECK(i2c_master_transmit_receive(expander, w, 1, w + 1, 1, 250));
        w[1] = reg == 3 ? w[1] | 1 : (w[1] | 0x0e) & ~1;
        ESP_ERROR_CHECK(i2c_master_transmit(expander, w, 2, 250));
    }
    start_codec(bus);
}
