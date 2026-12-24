// Headless Waveshare variant: upstream duplex codec, no camera/display/cloud initialization.
#include "config.h"
#include "codecs/box_audio_codec.h"
#include "esp_opus_enc.h"
#include "esp_opus_dec.h"
#include <cstring>

static BoxAudioCodec *codec;
static void *encoder, *decoder;
extern "C" void start_codec(void *bus) {
    codec = new BoxAudioCodec(bus, 16000, 16000, AUDIO_I2S_GPIO_MCLK, AUDIO_I2S_GPIO_BCLK,
                              AUDIO_I2S_GPIO_WS, AUDIO_I2S_GPIO_DOUT, AUDIO_I2S_GPIO_DIN,
                              AUDIO_CODEC_PA_PIN, AUDIO_CODEC_ES8311_ADDR, AUDIO_CODEC_ES7210_ADDR,
                              AUDIO_INPUT_REFERENCE);
    codec->Start();
    // ES7210 上限；此前 27 dB 时实机通话电平偏低。
    codec->SetInputGain(37.5);
    codec->EnableInput(true);
    codec->EnableOutput(true);
    esp_opus_enc_config_t enc = {.sample_rate = ESP_AUDIO_SAMPLE_RATE_16K,
                                 .channel = ESP_AUDIO_MONO, .bits_per_sample = ESP_AUDIO_BIT16,
                                 .bitrate = 24000, .frame_duration = ESP_OPUS_ENC_FRAME_DURATION_20_MS,
                                 .application_mode = ESP_OPUS_ENC_APPLICATION_AUDIO,
                                 .complexity = 0, .enable_fec = false, .enable_dtx = false, .enable_vbr = true};
    esp_opus_dec_cfg_t dec = {.sample_rate = 16000, .channel = ESP_AUDIO_MONO,
        .frame_duration = ESP_OPUS_DEC_FRAME_DURATION_20_MS, .self_delimited = false};
    ESP_ERROR_CHECK(esp_opus_enc_open(&enc, sizeof enc, &encoder));
    ESP_ERROR_CHECK(esp_opus_dec_open(&dec, sizeof dec, &decoder));
}
extern "C" void volume(int v) { codec->SetOutputVolume(v); }
extern "C" void capture(int16_t *dst, int bytes) {
    static std::vector<int16_t> pcm;
    pcm.resize(bytes/2);
    if (codec->InputData(pcm)) memcpy(dst, pcm.data(), bytes);
}
extern "C" void play(void *src, int bytes) {
    static std::vector<int16_t> pcm;
    pcm.resize(bytes/2);
    memcpy(pcm.data(), src, bytes);
    codec->OutputData(pcm);
}
extern "C" int encode_call(uint8_t *src, uint8_t *dst, bool reset) {
    if (reset) esp_opus_enc_reset(encoder);
    esp_audio_enc_in_frame_t in = {.buffer=src,.len=640};
    esp_audio_enc_out_frame_t out = {.buffer=dst,.len=1275};
    return esp_opus_enc_process(encoder,&in,&out)==ESP_AUDIO_ERR_OK ? out.encoded_bytes : 0;
}
extern "C" int decode_call(uint8_t *src, uint32_t n, uint8_t *dst, bool reset) {
    if (reset) esp_opus_dec_reset(decoder);
    esp_audio_dec_in_raw_t in = {.buffer=src,.len=n,.consumed=0,.frame_recover=ESP_AUDIO_DEC_RECOVERY_NONE};
    esp_audio_dec_out_frame_t out = {.buffer=dst,.len=640};
    esp_audio_dec_info_t info = {};
    return esp_opus_dec_decode(decoder,&in,&out,&info)==ESP_AUDIO_ERR_OK ? out.decoded_size : 0;
}

extern "C" void diag_set_input_gain(float gain) {
    codec->EnableInput(false);
    codec->SetInputGain(gain);
    codec->EnableInput(true);
}
