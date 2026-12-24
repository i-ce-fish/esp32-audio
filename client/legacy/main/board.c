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
static esp_codec_dev_handle_t mic, speaker;
void light(uint32_t rgb) {
    for (int i = 0; i < 6; i++)
        led_strip_set_pixel(leds, i, rgb >> 16, (rgb >> 8) & 255, rgb & 255);
    led_strip_refresh(leds);
}
bool pressed(void) { return !gpio_get_level(GPIO_NUM_0); }
void capture(int16_t *data, int bytes) { ESP_ERROR_CHECK(esp_codec_dev_read(mic, data, bytes)); }
void play(void *data, int bytes) { ESP_ERROR_CHECK(esp_codec_dev_write(speaker, data, bytes)); }
void volume(int value) { esp_codec_dev_set_out_vol(speaker, value); }

void board_init(void) {
    gpio_config_t key = {.pin_bit_mask = 1, .mode = GPIO_MODE_INPUT, .pull_up_en = 1};
    ESP_ERROR_CHECK(gpio_config(&key));
    led_strip_config_t strip = {.strip_gpio_num = 38, .max_leds = 6};
    led_strip_rmt_config_t rmt = {.resolution_hz = 10000000};
    ESP_ERROR_CHECK(led_strip_new_rmt_device(&strip, &rmt, &leds));
    light(0x150500);
    i2c_master_bus_handle_t bus;
    i2c_master_bus_config_t cfg = {.i2c_port = 0,
                                   .clk_source = I2C_CLK_SRC_DEFAULT,
                                   .sda_io_num = 11,
                                   .scl_io_num = 10,
                                   .glitch_ignore_cnt = 7,
                                   .flags.enable_internal_pullup = true};
    ESP_ERROR_CHECK(i2c_new_master_bus(&cfg, &bus));
    // TCA9555 P10 drives PA enable. Preserve unrelated pins.
    i2c_master_dev_handle_t pa;
    i2c_device_config_t io = {.device_address = 0x20, .scl_speed_hz = 100000};
    ESP_ERROR_CHECK(i2c_master_bus_add_device(bus, &io, &pa));
    for (uint8_t reg = 3; reg <= 7; reg += 4) {
        uint8_t w[2] = {reg, 0};
        ESP_ERROR_CHECK(i2c_master_transmit_receive(pa, w, 1, w + 1, 1, 250));
        w[1] = reg == 3 ? w[1] | 1 : w[1] & ~1;
        ESP_ERROR_CHECK(i2c_master_transmit(pa, w, 2, 250));
    }
    i2s_chan_handle_t tx, rx;
    i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    chan.auto_clear = true;
    chan.dma_frame_num = 160;
    ESP_ERROR_CHECK(i2s_new_channel(&chan, &tx, &rx));
    i2s_std_config_t dac = {.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(16000),
                            .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(16, I2S_SLOT_MODE_STEREO),
                            .gpio_cfg = {.mclk = 12, .bclk = 13, .ws = 14, .dout = 16, .din = -1}};
    i2s_tdm_config_t adc = {.clk_cfg = I2S_TDM_CLK_DEFAULT_CONFIG(16000),
                            .slot_cfg =
                                I2S_TDM_PHILIPS_SLOT_DEFAULT_CONFIG(16, I2S_SLOT_MODE_STEREO, 15),
                            .gpio_cfg = {.mclk = 12, .bclk = 13, .ws = 14, .dout = -1, .din = 15}};
    adc.slot_cfg.left_align = false;
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(tx, &dac));
    ESP_ERROR_CHECK(i2s_channel_init_tdm_mode(rx, &adc));
    ESP_ERROR_CHECK(i2s_channel_enable(tx));
    ESP_ERROR_CHECK(i2s_channel_enable(rx));
    audio_codec_i2s_cfg_t data = {.port = 0, .rx_handle = rx, .tx_handle = tx};
    audio_codec_i2c_cfg_t ctrl = {.bus_handle = bus, .addr = ES8311_CODEC_DEFAULT_ADDR};
    es8311_codec_cfg_t out = {.ctrl_if = audio_codec_new_i2c_ctrl(&ctrl),
                              .gpio_if = audio_codec_new_gpio(),
                              .codec_mode = ESP_CODEC_DEV_WORK_MODE_DAC,
                              .pa_pin = -1,
                              .use_mclk = true,
                              .hw_gain = {.pa_voltage = 5, .codec_dac_voltage = 3.3}};
    esp_codec_dev_cfg_t dev = {.dev_type = ESP_CODEC_DEV_TYPE_OUT,
                               .codec_if = es8311_codec_new(&out),
                               .data_if = audio_codec_new_i2s_data(&data)};
    speaker = esp_codec_dev_new(&dev);
    ctrl.addr = ES7210_CODEC_DEFAULT_ADDR;
    es7210_codec_cfg_t in = {.ctrl_if = audio_codec_new_i2c_ctrl(&ctrl), .mic_selected = 15};
    dev.dev_type = ESP_CODEC_DEV_TYPE_IN;
    dev.codec_if = es7210_codec_new(&in);
    mic = esp_codec_dev_new(&dev);
    esp_codec_dev_sample_info_t fs = {
        .sample_rate = 16000, .bits_per_sample = 16, .channel = 4, .channel_mask = 3};
    ESP_ERROR_CHECK(esp_codec_dev_open(mic, &fs));
    ESP_ERROR_CHECK(esp_codec_dev_set_in_channel_gain(mic, 1, 27));
    fs.channel = 1;
    fs.channel_mask = 0;
    ESP_ERROR_CHECK(esp_codec_dev_open(speaker, &fs));
    volume(45);
    ESP_LOGI("board", "ES7210 + ES8311 ready");
}
