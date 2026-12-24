#include "audio.h"
#include "frame.h"
#include "discovery.h"
#include "wake_prompt.h"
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

// The low byte selects the media path. Every state change gets a new stream ID.
enum { IDLE, LISTEN, CALL, RECORD, PLAY, THINK, RING, HOLD, NOTICE, UPDATE };
static atomic_uint stream, opus_stream;
int encode_call(uint8_t *src, uint8_t *dst, bool reset);
int decode_call(uint8_t *src, uint32_t n, uint8_t *dst, bool reset);
static atomic_bool linked, muted, authenticated;
static atomic_bool prompting;
static TaskHandle_t connection_task;
static esp_websocket_client_handle_t ws;
static const esp_afe_sr_iface_t *afe;
static esp_afe_sr_data_t *audio;
static QueueHandle_t output;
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
static void prompt(void *arg) {
    for (;;) {
        xSemaphoreTake(prompt_ready, portMAX_DELAY);
        int mode = stream & 255;
        if (linked && !muted && mode != CALL && mode != RECORD) {
            xSemaphoreTake(speaker_mutex, portMAX_DELAY);
            if (linked && !muted && (int)(stream & 255) != CALL && (int)(stream & 255) != RECORD)
                play((void *)wake_prompt_pcm, (int)wake_prompt_pcm_bytes);
            xSemaphoreGive(speaker_mutex);
        }
        atomic_store(&prompting, false);
    }
}
static void feed(void *arg) {
    int bytes = afe->get_feed_chunksize(audio) * 4;
    int16_t *buf = malloc(bytes);
    assert(buf);
    for (;;) {
        capture(buf, bytes);
        afe->feed(audio, buf);
        frames++;
    }
}
static void transmit(void *arg) {
    unsigned last = 0;
    int speech = 0, silence = 0;
    bool sent = false, reset = true;
    static uint8_t raw[640] __attribute__((aligned(4))), compressed[1280];
    int used = 0;
    uint8_t *buf = malloc(4 + afe->get_fetch_chunksize(audio) * 2);
    assert(buf);
    for (;;) {
        unsigned id = stream;
        afe_fetch_result_t *r = afe->fetch(audio);
        if (!r || r->data_size <= 0 || r->data_size > afe->get_fetch_chunksize(audio) * 2 ||
            r->ret_value == ESP_FAIL)
            continue;
        fetched++;
        if (id != stream || !linked || muted)
            continue;
        int mode = id & 255;
        if (last != id) {
            last = id;
            used = 0;
            reset = true;
            speech = silence = 0;
            sent = false;
        }
        if (mode != CALL && mode != RECORD && mode != LISTEN) {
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
        if (mode == LISTEN && atomic_load(&prompting)) {
            speech = silence = 0;
            continue;
        }
        if (mode == LISTEN) {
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
        }
        if (mode == CALL && opus_stream == id) {
            memcpy(compressed, &id, 4);
            for (int pos = 0; pos < r->data_size;) {
                int n = r->data_size - pos;
                if (n > 640 - used) n = 640 - used;
                memcpy(raw + used, (uint8_t *)r->data + pos, n);
                used += n;
                pos += n;
                if (used == 640) {
                    int len = encode_call(raw, compressed + 4, reset);
                    used = 0;
                    reset = false;
                    if (len > 0 && id == stream && !muted)
                        esp_websocket_client_send_bin(ws, (char *)compressed, len + 4, 100);
                }
            }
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
        stream = id;
        muted = false;
        authenticated = true;
        linked = true;
        ESP_LOGI("ws", "mode=%u %s", id & 255,
                 cJSON_GetStringValue(cJSON_GetObjectItem(j, "reason")) ?: "");
    }
    cJSON_Delete(j);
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
            signal_event("finish", id);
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
        if (!consumed && linked && now - down >= 1500) {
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
                signal_event("finish", id);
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
        signal_event(mode == RECORD || mode == LISTEN ? "finish" : "listen", id);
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
    network_init();
    board_init();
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
    output = xQueueCreate(12, sizeof(packet));
    assert(output);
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
    int64_t changed = 0, health = 0, breath_at = 0;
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
            changed = breath_at = now;
            if (!breathing)
                light(!online ? 0x1c0a02 : !linked ? 0x160e04 : colors[mode]);
        }
        if (breathing)
            light(scale_rgb(colors[state], breath_level(now - breath_at)));
        if (mode == RING && now - changed > 1300) {
            signal_event("ready", id);
            changed = now;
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
