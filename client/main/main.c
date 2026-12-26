#include "audio.h"
#include "frame.h"
#include "discovery.h"
#include "wake_prompt.h"
#include <math.h>
#include <stdio.h>
#include <string.h>
#include <stdatomic.h>
#include "esp_log.h"
#include "freertos/semphr.h"
#include "freertos/idf_additions.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "esp_crt_bundle.h"
#include "esp_afe_sr_models.h"
#include "esp_afe_sr_iface.h"
#include "esp_ota_ops.h"
#include "esp_app_desc.h"
#include "esp_task_wdt.h"
#include "cJSON.h"

#ifdef DIAG_CAPTURE
#include "driver/usb_serial_jtag.h"
void diag_set_input_gain(float gain);
#endif

// The low byte selects the media path. Every state change gets a new stream ID.
enum { IDLE, LISTEN, CALL, RECORD, PLAY, THINK, RING, HOLD, NOTICE, UPDATE };
static atomic_uint stream, opus_stream;
int encode_call(uint8_t *src, uint8_t *dst, bool reset);
int decode_call(uint8_t *src, uint32_t n, uint8_t *dst, bool reset);
static atomic_bool linked, muted, authenticated;
static atomic_bool prompting;
static atomic_uint cue_done;
static TaskHandle_t connection_task;
static esp_websocket_client_handle_t ws;
static const esp_afe_sr_iface_t *afe;
static esp_afe_sr_data_t *audio;
static QueueHandle_t output, mic_uplink;
static int mic_samples;
enum { MIC_QUEUE_DEPTH = 6 };
typedef struct {
    uint32_t id;
    int16_t pcm[];
} mic_frame;

static bool raw_mic_mode(unsigned id) {
    int mode = id & 255;
    return mode == RECORD || mode == CALL;
}

static size_t mic_frame_bytes(void) {
    return sizeof(uint32_t) + mic_samples * sizeof(int16_t);
}
static SemaphoreHandle_t speaker_mutex;
static SemaphoreHandle_t prompt_ready;
static atomic_uint frames, fetched;

static void start_audio_task(TaskFunction_t fn, const char *name, unsigned stack, int priority, int core) {
    BaseType_t result = xTaskCreatePinnedToCore(fn, name, stack, NULL, priority, NULL, core);
    if (result != pdPASS) {
        ESP_LOGW("audio", "%s: internal stack allocation failed (%u bytes), using PSRAM", name, stack);
        result = xTaskCreatePinnedToCoreWithCaps(fn, name, stack, NULL, priority, NULL, core,
                                                MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    ESP_ERROR_CHECK(result == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
}
static atomic_int wake = 1;
// AFE holds two WakeNet models at once: bank 0 is 1/2, bank 1 is 3/4.
static int wake_bank;
static bool dual_wake;
static char ota_url[512], ota_sha[65];
typedef struct {
    uint32_t id;
    int n;
    uint8_t pcm[3200];
} packet;
static int64_t ms(void) { return esp_timer_get_time() / 1000; }
// Smooth 0→255→0 breath, 3 s per full cycle, with smoothstep easing.
static unsigned breath_level(int64_t elapsed) {
    const unsigned period = 3000, half = period / 2;
    unsigned phase = elapsed % period;
    unsigned x = (phase < half ? phase : period - phase) * 255 / half;
    return x * x * (765 - 2 * x) / 65025;
}
static uint32_t scale_rgb(uint32_t rgb, unsigned level) {
    unsigned r = ((rgb >> 16) & 255) * level / 255;
    unsigned g = ((rgb >> 8) & 255) * level / 255;
    unsigned b = (rgb & 255) * level / 255;
    return (r << 16) | (g << 8) | b;
}
static int default_wake(void) {
    return strcmp(ROLE_NAME, "client1") == 0 ? 3 : 4;
}
static int wake_local(int word) {
    return word >= 3 ? word - 2 : word;
}
static const char *wake_model(int word) {
    switch (word) {
    case 1: return "nihaoxiaozhi";
    case 2: return "xiaoaitongxue";
    case 3: return "xiaobinxiaobin";
    case 4: return "xiaomingtongxue";
    }
    return NULL;
}
static void signal_event(const char *event, unsigned id) {
    if (!linked)
        return;
    char text[96];
    int n = snprintf(text, sizeof text, "{\"event\":\"%s\",\"id\":%u}", event, id);
    esp_websocket_client_send_text(ws, text, n, 250);
}
static void play_audio(const void *data, int bytes) {
    xSemaphoreTake(speaker_mutex, portMAX_DELAY);
    play((void *)data, bytes);
    xSemaphoreGive(speaker_mutex);
}
static bool cue_active(unsigned id) {
    return linked && !muted && stream == id;
}

// 16 kHz，每块 20 ms。两个频率在每块内均为完整周期。
static bool cue_segment(unsigned id, int hz, int blocks) {
    int16_t pcm[320] = {0};
    for (int block = 0; block < blocks; ++block) {
        if (!cue_active(id))
            return false;
        if (hz) {
            for (int i = 0; i < 320; ++i) {
                // 首尾各 10 ms 淡入淡出。
                int gain = 160;
                if (block == 0 && i < 160) gain = i;
                if (block == blocks - 1 && i >= 160) gain = 319 - i;
                pcm[i] = (int16_t)(37.f * gain * sinf(i * (6.2831853f * hz / 16000.f)));
            }
        }
        play(pcm, sizeof pcm);
    }
    return true;
}

static void play_cue(unsigned id) {
    if ((id & 255) == RING && (!cue_segment(id, 600, 8) || !cue_segment(id, 0, 6)))
        return;
    // 末尾静音覆盖 BoxAudioCodec 的 6 × 240 帧输出缓冲（90 ms），留出回采余量。
    if (cue_segment(id, 800, 8) && cue_segment(id, 0, 7) && cue_active(id))
        cue_done = id;
}

static void prompt(void *arg) {
    for (;;) {
        xSemaphoreTake(prompt_ready, portMAX_DELAY);
        xSemaphoreTake(speaker_mutex, portMAX_DELAY);
        unsigned id = stream;
        int mode = id & 255;
        if (cue_active(id)) {
            if (mode == RING || mode == RECORD) {
                if (cue_done != id)
                    play_cue(id);
            } else if (mode != CALL && prompting) {
                play((void *)wake_prompt_pcm, (int)wake_prompt_pcm_bytes);
            }
        }
        xSemaphoreGive(speaker_mutex);
        atomic_store(&prompting, false);
    }
}

#ifdef DIAG_CAPTURE
static void diag_send(const void *data, size_t size) {
    static const char hex[] = "0123456789abcdef";
    const uint8_t *p = data;
    char buf[4096];
    while (size) {
        size_t n = size > 2048 ? 2048 : size;
        for (size_t i = 0; i < n; i++) {
            buf[2 * i] = hex[p[i] >> 4];
            buf[2 * i + 1] = hex[p[i] & 15];
        }
        fwrite(buf, 1, 2 * n, stdout);
        fflush(stdout);
        p += n;
        size -= n;
    }
}
static int16_t *diag_raw, *diag_afe;
static size_t diag_raw_n, diag_afe_n, diag_raw_cap, diag_afe_cap;
static atomic_bool diag_save, diag_stop;
static void diag_feed(void *arg) {
    ESP_LOGI("diag", "feed start");
    int feed = afe->get_feed_chunksize(audio);
    int bytes = feed * 4;
    int16_t *in = heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!in) {
        ESP_LOGE("diag", "feed no mem");
        vTaskDelete(NULL);
    }
    ESP_LOGI("diag", "feed running");
    for (;;) {
        if (atomic_load(&diag_stop))
            break;
        capture(in, bytes);
        if (atomic_load(&diag_save) && diag_raw_n < diag_raw_cap)
            for (int j = 0; j < feed; j++)
                diag_raw[diag_raw_n++] = in[2 * j];
        afe->feed(audio, in);
    }
    vTaskDelete(NULL);
}
static void diag_capture(void) {
    ESP_LOGI("diag", "capture init");
    int feed = afe->get_feed_chunksize(audio);
    int fetch = afe->get_fetch_chunksize(audio);
    int frame_ms = feed * 1000 / 16000;
    int settle = 8000 / frame_ms;
    int frames = 2000 / frame_ms;
    diag_raw_cap = (size_t)frames * feed;
    diag_afe_cap = (size_t)frames * fetch;
    diag_raw = heap_caps_malloc(diag_raw_cap * sizeof(int16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    diag_afe = heap_caps_malloc(diag_afe_cap * sizeof(int16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!diag_raw || !diag_afe) {
        diag_send("DIAG_ALLOC_FAIL\n", 16);
        for (;;)
            vTaskDelay(pdMS_TO_TICKS(1000));
    }
    ESP_LOGI("diag", "buffers %u/%u", (unsigned)diag_raw_cap, (unsigned)diag_afe_cap);
    atomic_store(&diag_save, false);
    atomic_store(&diag_stop, false);
    BaseType_t task_rc = xTaskCreatePinnedToCore(diag_feed, "diagfeed", 8192, NULL, 6, NULL, 0);
    ESP_LOGI("diag", "feed task rc=%d", (int)task_rc);
    for (int i = 0; i < settle; i++) {
        afe->fetch(audio);
        if (i == 0)
            ESP_LOGI("diag", "settle first fetch");
    }
    ESP_LOGI("diag", "settled");
    atomic_store(&diag_save, true);
    for (int i = 0; i < frames; i++) {
        afe_fetch_result_t *r = afe->fetch_with_delay(audio, pdMS_TO_TICKS(500));
        if (r && r->data_size > 0) {
            size_t n = (size_t)r->data_size / sizeof(int16_t);
            if (n > diag_afe_cap - diag_afe_n)
                n = diag_afe_cap - diag_afe_n;
            memcpy(diag_afe + diag_afe_n, r->data, n * sizeof(int16_t));
            diag_afe_n += n;
        }
    }
    atomic_store(&diag_save, false);
    vTaskDelay(pdMS_TO_TICKS(200));
    ESP_LOGI("diag", "captured raw=%u afe=%u", (unsigned)diag_raw_n, (unsigned)diag_afe_n);
    esp_log_level_set("*", ESP_LOG_NONE);
    printf("\nDSH_DIAG_BEGIN\nRAW %u\n", (unsigned)(diag_raw_n * 2));
    fflush(stdout);
    diag_send(diag_raw, diag_raw_n * sizeof(int16_t));
    printf("\nAFE %u\n", (unsigned)(diag_afe_n * 2));
    fflush(stdout);
    diag_send(diag_afe, diag_afe_n * sizeof(int16_t));
    printf("\nDSH_PHASE_END\nDSH_DIAG_DONE\n");
    fflush(stdout);
    atomic_store(&diag_stop, true);
    for (;;)
        vTaskDelay(pdMS_TO_TICKS(1000));
}
#endif

static void feed(void *arg) {
    int bytes = mic_samples * 2 * sizeof(int16_t);
    int16_t *buf = calloc(1, bytes);
    mic_frame *p = malloc(mic_frame_bytes());
    assert(buf && p);
    for (;;) {
        unsigned id = stream;
        bool allow_capture = (id & 255) != RECORD || cue_done == id;
        capture(buf, bytes);
        // MR: take only the microphone channel, before AFE can add a Nyquist tone.
        if (allow_capture && raw_mic_mode(id) && linked && !muted && id == stream) {
            p->id = id;
            for (int i = 0; i < mic_samples; i++)
                p->pcm[i] = buf[2 * i];
            // Never let a slow network block capture or AFE feeding.
            xQueueSend(mic_uplink, p, 0);
        }
        afe->feed(audio, buf);
        frames++;
    }
}

static bool can_send_mic(uint32_t id) {
    return linked && !muted && id == stream;
}

static void send_raw_mic(const mic_frame *p) {
    static uint32_t last;
    static int used;
    static bool reset;
    static uint8_t raw[640] __attribute__((aligned(4))), compressed[1280];
    uint32_t id = p->id;
    if (!can_send_mic(id))
        return;
    if (id != opus_stream) {
        esp_websocket_client_send_bin(ws, (const char *)p, mic_frame_bytes(), 100);
        return;
    }
    if (last != id) {
        last = id;
        used = 0;
        reset = true;
    }
    memcpy(compressed, &id, sizeof id);
    const uint8_t *src = (const uint8_t *)p->pcm;
    int bytes = mic_samples * sizeof(int16_t);
    for (int pos = 0; pos < bytes;) {
        int n = bytes - pos;
        if (n > 640 - used) n = 640 - used;
        memcpy(raw + used, src + pos, n);
        used += n;
        pos += n;
        if (used == 640) {
            int len = encode_call(raw, compressed + sizeof id, reset);
            used = 0;
            reset = false;
            if (len > 0 && can_send_mic(id))
                esp_websocket_client_send_bin(ws, (const char *)compressed, len + sizeof id, 100);
        }
    }
}

static void transmit(void *arg) {
    unsigned last = 0;
    int speech = 0, silence = 0;
    bool sent = false;
    int fetch_bytes = afe->get_fetch_chunksize(audio) * sizeof(int16_t);
    uint8_t *buf = malloc(4 + fetch_bytes);
    mic_frame *p = malloc(mic_frame_bytes());
    assert(buf && p);
    for (;;) {
        for (int i = 0; i < MIC_QUEUE_DEPTH && xQueueReceive(mic_uplink, p, 0); i++)
            send_raw_mic(p);
        unsigned id = stream;
        // Keep AFE warm and monitor its health, but don't use its output for calls or messages.
        afe_fetch_result_t *r = raw_mic_mode(id)
            ? afe->fetch_with_delay(audio, pdMS_TO_TICKS(50)) : afe->fetch(audio);
        if (!r || r->data_size <= 0 || r->data_size > fetch_bytes || r->ret_value == ESP_FAIL)
            continue;
        fetched++;
        if (raw_mic_mode(id) || !can_send_mic(id))
            continue;
        int mode = id & 255;
        if (last != id) {
            last = id;
            speech = silence = 0;
            sent = false;
        }
        if (mode != LISTEN) {
            if ((mode == IDLE || mode == PLAY || mode == THINK) && wake &&
                r->wakeup_state == WAKENET_DETECTED) {
                int local = wake_local(wake);
                if (r->wakenet_model_index == local && (local == 1 || dual_wake) &&
                    !atomic_load(&prompting)) {
                    atomic_store(&prompting, true);
                    xSemaphoreGive(prompt_ready);
                    signal_event("listen", id);
                }
            }
            continue;
        }
        if (sent)
            continue;
        if (atomic_load(&prompting)) {
            speech = silence = 0;
            continue;
        }
        if (r->vad_state == VAD_SPEECH) {
            speech += r->data_size;
            silence = 0;
        } else
            silence += r->data_size;
        if (speech >= 4800 && silence >= 24000) {
            sent = true;
            signal_event("finish", id);
            continue;
        }
        memcpy(buf, &id, 4);
        memcpy(buf + 4, r->data, r->data_size);
        if (id == stream && !muted)
            esp_websocket_client_send_bin(ws, (char *)buf, r->data_size + 4, 100);
    }
}
static void playback(void *arg) {
    packet *p = malloc(sizeof(packet));
    assert(p);
    unsigned last = 0, seq = 0;
    static int16_t decoded[320];
    for (;;) {
        if (!xQueueReceive(output, p, portMAX_DELAY) || p->id != stream || muted)
            continue;
        bool reset = last != p->id;
        if (reset) { last = p->id; seq = 0; }
        if (p->id == opus_stream) {
            int n = decode_call(p->pcm, p->n, (uint8_t *)decoded, reset);
            if (n == 640 && stream == p->id && !muted) play_audio(decoded, n);
            continue;
        }
        if (p->n % 2) continue;
        play_audio(p->pcm, p->n);
        if ((p->id & 255) == PLAY && p->id == stream)
        {
            char text[96];
            int n = snprintf(text, sizeof text, "{\"event\":\"ack\",\"id\":%u,\"seq\":%u}", (unsigned)p->id, ++seq);
            if (esp_websocket_client_send_text(ws, text, n, 250) < 0)
                ESP_LOGW("ws", "ack %u not sent", seq);
        }
    }
}
static void receive(void *arg, esp_event_base_t base, int32_t event, void *ptr) {
    static packet p;
    static uint8_t raw[3204], msg[2048];
    static int raw_len = -1, msg_len = -1;
    esp_websocket_event_data_t *d = ptr;
    if (event == WEBSOCKET_EVENT_FINISH) {
        xTaskNotifyGive(connection_task);
        return;
    }
    if (event == WEBSOCKET_EVENT_DISCONNECTED || event == WEBSOCKET_EVENT_CLOSED) {
        linked = false;
        stream = 0;
        raw_len = msg_len = -1;
        xQueueReset(output);
        ESP_LOGW("ws", "offline");
        return;
    }
    if (event != WEBSOCKET_EVENT_DATA || !d->data_len)
        return;
    // A frame can arrive as several events; keep its chunks until the payload is complete.
    if (d->op_code == 2) {
        int size = collect(raw, (int)sizeof raw, &raw_len, d->payload_offset, d->data_len, d->payload_len, d->data_ptr);
        if (size <= 4)
            return;
        memcpy(&p.id, raw, 4);
        p.n = size - 4;
        if (p.id != stream)
            return;
        memcpy(p.pcm, raw + 4, p.n);
        xQueueSend(output, &p, 0);
        return;
    }
    if (d->op_code != 1)
        return;
    int length = collect(msg, (int)sizeof msg, &msg_len, d->payload_offset, d->data_len, d->payload_len, d->data_ptr);
    if (!length)
        return;
    cJSON *j = cJSON_ParseWithLength((const char *)msg, length);
    if (!j)
        return;
    cJSON *v = cJSON_GetObjectItem(j, "volume"), *w = cJSON_GetObjectItem(j, "wake"),
          *s = cJSON_GetObjectItem(j, "id");
    if (cJSON_IsNumber(v))
        volume(v->valueint);
    if (cJSON_IsBool(w)) {
        if (!cJSON_IsTrue(w))
            wake = 0;
        else if (!wake)
            wake = default_wake();
    }
    cJSON *word = cJSON_GetObjectItem(j, "word");
    if (cJSON_IsNumber(word)) {
        int selected = word->valueint;
        if (selected < 0 || selected > 4) {
            cJSON_Delete(j);
            return;
        }
        if (selected && (selected >= 3) != wake_bank) {
            wake_word_set(selected);
            ESP_LOGI("audio", "wake word bank changed, restarting");
            vTaskDelay(pdMS_TO_TICKS(100));
            esp_restart();
        }
        if (selected != wake) {
            wake = selected;
            wake_word_set(selected);
        }
    }
    if (cJSON_IsNumber(s)) {
        if (s->valuedouble < 0 || s->valuedouble > UINT32_MAX) {
            cJSON_Delete(j);
            return;
        }
        unsigned id = (unsigned)s->valuedouble;
        if ((id & 255) > UPDATE) {
            cJSON_Delete(j);
            return;
        }
        if ((id & 255) == UPDATE) {
            char *url = cJSON_GetStringValue(cJSON_GetObjectItem(j, "url")),
                 *sha = cJSON_GetStringValue(cJSON_GetObjectItem(j, "sha"));
            if (!url || !sha) {
                cJSON_Delete(j);
                return;
            }
            strlcpy(ota_url, url, sizeof ota_url);
            strlcpy(ota_sha, sha, sizeof ota_sha);
        }
        xQueueReset(output);
        const char *format = cJSON_GetStringValue(cJSON_GetObjectItem(j, "codec"));
        opus_stream = ((id & 255) == CALL && format && !strcmp(format, "opus")) ? id : 0;
        bool new_cue = id != stream && ((id & 255) == RING || (id & 255) == RECORD);
        if (new_cue)
            cue_done = 0;
        stream = id;
        muted = false;
        authenticated = true;
        linked = true;
        if (new_cue)
            xSemaphoreGive(prompt_ready);
        ESP_LOGI("ws", "mode=%u %s", id & 255,
                 cJSON_GetStringValue(cJSON_GetObjectItem(j, "reason")) ?: "");
    }
    cJSON_Delete(j);
}
static void finish_input(unsigned id) {
    if ((id & 255) == RECORD && cue_done != id)
        muted = true;
    signal_event("finish", id);
}

static void buttons(void) {
    static int64_t down, click, finish_at;
    static bool consumed, recording, finish_pending;
    int64_t now = ms();
    unsigned id = stream;
    int mode = id & 255;
    // A very short hold can release before the gateway's RECORD state arrives.
    if (finish_pending) {
        if (!linked || now >= finish_at)
            finish_pending = false;
        else if (mode == RECORD) {
            finish_input(id);
            finish_pending = false;
            click = 0;
        }
    }
    if (pressed()) {
        if (!down) {
            down = now;
            consumed = false;
            recording = false;
        }
        if (!consumed && now - down > 50 && (mode == CALL || mode == RING || mode == HOLD)) {
            muted = true;
            signal_event("hangup", id);
            consumed = true;
            click = 0;
        }
        if (!consumed && linked && now - down >= 750) {
            signal_event("record", id);
            consumed = recording = true;
            click = 0;
        }
        // Recording needs the gateway. Without a link, keep the original setup gesture.
        if (!consumed && !linked && now - down >= 6000) {
            consumed = true;
            provision();
            light(0x1c1204);
            click = 0;
        }
    } else if (down) {
        if (recording) {
            recording = false;
            if (mode == RECORD) {
                finish_input(id);
            } else {
                finish_pending = true;
                finish_at = now + 5000;
            }
        } else if (!consumed && now - down > 35) {
            if (click) {
                signal_event("dial", id);
                click = 0;
            } else
                click = now;
        }
        down = 0;
        consumed = false;
    } else if (click && now - click > 350) {
        if (mode == RECORD || mode == LISTEN)
            finish_input(id);
        else
            signal_event("listen", id);
        click = 0;
    }
}
static void connect_gateway(void *arg) {
    connection_task = xTaskGetCurrentTaskHandle();
    static char headers[512];
    snprintf(headers, sizeof headers, "Authorization: Bearer %s\r\nX-Role: %s\r\nX-Version: %s\r\nX-Protocol: 2\r\nX-Audio: pcm,opus;16000;20\r\n",
             device_token, ROLE_NAME, esp_app_get_description()->version);
    unsigned failures = 0;
    for (;;) {
        while (!online) vTaskDelay(pdMS_TO_TICKS(500));
        const char *uri = service_endpoint(failures >= 3);
        if (failures >= 3) failures = 0;
        if (!uri) {
            vTaskDelay(pdMS_TO_TICKS(15000));
            continue;
        }
        // 保持同一个句柄，音频任务只在收到有效网关状态后发送数据。
        if (!ws) {
            esp_websocket_client_config_t conf = {
                .uri = uri, .headers = headers, .buffer_size = 8192, .task_stack = 8192,
                .disable_auto_reconnect = true, .network_timeout_ms = 5000,
                .ping_interval_sec = 3, .pingpong_timeout_sec = 4,
                .crt_bundle_attach = esp_crt_bundle_attach,
            };
            ws = esp_websocket_client_init(&conf);
            assert(ws);
            ESP_ERROR_CHECK(esp_websocket_register_events(ws, WEBSOCKET_EVENT_ANY, receive, NULL));
        }
        authenticated = false;
        if (online && esp_websocket_client_set_uri(ws, uri) == ESP_OK &&
            esp_websocket_client_start(ws) == ESP_OK) {
            // FINISH 每轮只触发一次。等旧任务退出后才能重设地址。
            ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
            esp_websocket_client_stop(ws);
            if (authenticated)
                failures = 0;
            else if (online)
                ++failures;
        }
        vTaskDelay(pdMS_TO_TICKS(1500));
    }
}

void app_main(void) {
#ifdef DIAG_CAPTURE
    board_init();
#else
    network_init();
    board_init();
#endif
    srmodel_list_t *models = esp_srmodel_init("model");
    assert(models && models->num);
    afe_config_t *cfg = afe_config_init("MR", models, AFE_TYPE_SR, AFE_MODE_LOW_COST);
    cfg->aec_init = true;
    cfg->vad_init = true;
    cfg->wakenet_init = true;
    int selected = wake_word_get(default_wake());
    if (selected < 0 || selected > 4)
        selected = default_wake();
    wake = selected;
    wake_bank = (selected ? selected : default_wake()) >= 3;
    int base = wake_bank ? 3 : 1;
    cfg->wakenet_model_name =
        esp_srmodel_filter(models, ESP_WN_PREFIX, wake_model(base));
    cfg->wakenet_model_name_2 =
        esp_srmodel_filter(models, ESP_WN_PREFIX, wake_model(base + 1));
    dual_wake = cfg->wakenet_model_name_2 != NULL;
    if (!cfg->wakenet_model_name) {
        ESP_LOGE("audio", "no wake model available");
        cfg->wakenet_init = false;
        wake = 0;
    }
    ESP_LOGI("audio", "wake=%d bank=%d", (int)wake, wake_bank);
    cfg->memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
    afe = esp_afe_handle_from_config(cfg);
    audio = afe->create_from_config(cfg);
    assert(audio);
    afe_config_free(cfg);
#ifdef DIAG_CAPTURE
    diag_capture();
#endif
    mic_samples = afe->get_feed_chunksize(audio);
    // Raw PCM frames must fit the same gateway limit as playback PCM.
    assert(mic_samples > 0 && mic_samples <= sizeof(((packet *)0)->pcm) / sizeof(int16_t));
    mic_uplink = xQueueCreate(MIC_QUEUE_DEPTH, mic_frame_bytes());
    output = xQueueCreate(12, sizeof(packet));
    assert(mic_uplink && output);
    speaker_mutex = xSemaphoreCreateMutex();
    prompt_ready = xSemaphoreCreateBinary();
    assert(speaker_mutex && prompt_ready);
    // NVS 写入需要内部 RAM 栈。
    ESP_ERROR_CHECK(xTaskCreate(connect_gateway, "gateway", 8192, NULL, 4, NULL) == pdPASS
                        ? ESP_OK : ESP_ERR_NO_MEM);
    start_audio_task(feed, "mic", 4096, 6, 0);
    start_audio_task(transmit, "uplink", 32768, 5, 1);
    start_audio_task(playback, "speaker", 24576, 5, tskNO_AFFINITY);
    start_audio_task(prompt, "prompt", 8192, 5, tskNO_AFFINITY);
    esp_task_wdt_add(NULL);
    int last = -1;
    unsigned previous = 0, previous_fetch = 0;
    bool valid = false;
    unsigned ringing = 0;
    int64_t ready_at = 0, health = 0, breath_at = 0;
    // Bedtime: dim warm colours. IDLE/PLAY are halved; THINK/RING breathe slowly.
    const uint32_t colors[] = {0x030202, 0x0e0b06, 0x120e08, 0x161006, 0x080604,
                               0x0c0a08, 0x241c0a, 0x100a04, 0x18140c, 0x1a1408};
    while (1) {
        unsigned id = stream;
        int mode = id & 255;
        int state = !online ? -2 : !linked ? -1 : mode;
        int64_t now = ms();
        bool breathing = state == THINK || state == RING;
        if (last != state) {
            last = state;
            breath_at = now;
            if (!breathing)
                light(!online ? 0x1c0a02 : !linked ? 0x160e04 : colors[mode]);
        }
        if (breathing)
            light(scale_rgb(colors[state], breath_level(now - breath_at)));
        if (state != RING) {
            ringing = 0;
        } else if (ringing != id) {
            ringing = id;
            ready_at = now + 1300;
        } else if (now >= ready_at && cue_done == id && cue_active(id)) {
            signal_event("ready", id);
            ready_at = now + 1300;
        }
        if (mode == UPDATE) {
            esp_task_wdt_delete(NULL);
            upgrade(ota_url, ota_sha);
            esp_task_wdt_add(NULL);
            signal_event("failed", id);
            vTaskDelay(1000);
            if (stream == id)
                esp_restart();
        }
        buttons();
        if (ms() - health > 2000) {
            health = ms();
            unsigned in = frames, out = fetched;
            if (in != previous && out != previous_fetch) {
                esp_task_wdt_reset();
            } else {
                ESP_LOGE("audio", "stalled: feed=%u fetch=%u", in, out);
            }
            previous = in;
            previous_fetch = out;
            if (!valid && linked && in > 150 && out > 0) {
                esp_ota_mark_app_valid_cancel_rollback();
                valid = true;
                ESP_LOGI("health", "ready feed=%u fetch=%u", in, out);
            }
            if (!valid && ms() > 90000) {
                esp_ota_img_states_t check;
                if (esp_ota_get_state_partition(esp_ota_get_running_partition(), &check) == ESP_OK &&
                    check == ESP_OTA_IMG_PENDING_VERIFY)
                    esp_ota_mark_app_invalid_rollback_and_reboot();
            }
        }
        vTaskDelay(20);
    }
}
