#include "audio.h"
#include <stdio.h>
#include <string.h>
#include <stdatomic.h>
#include "esp_log.h"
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
static atomic_bool linked, muted;
static esp_websocket_client_handle_t ws;
static const esp_afe_sr_iface_t *afe;
static esp_afe_sr_data_t *audio;
static QueueHandle_t output;
static volatile int frames;
static atomic_int wake = 1;
static bool dual_wake;
static char ota_url[512], ota_sha[65];
typedef struct {
    uint32_t id;
    int n;
    uint8_t pcm[3200];
} packet;
static int64_t ms(void) { return esp_timer_get_time() / 1000; }
static void signal_event(const char *event, unsigned id) {
    if (!linked)
        return;
    char text[96];
    int n = snprintf(text, sizeof text, "{\"event\":\"%s\",\"id\":%u}", event, id);
    esp_websocket_client_send_text(ws, text, n, 250);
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
            r->ret_value == ESP_FAIL || id != stream || !linked || muted)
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
                r->wakeup_state == WAKENET_DETECTED && (!dual_wake || r->wakenet_model_index == wake)) {
                signal_event("listen", id);
            }
            continue;
        }
        if (sent)
            continue;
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
            if (n == 640 && stream == p->id && !muted) play(decoded, n);
            continue;
        }
        if (p->n % 2) continue;
        play(p->pcm, p->n);
        if ((p->id & 255) == PLAY && p->id == stream)
        {
            char text[96];
            int n = snprintf(text, sizeof text, "{\"event\":\"ack\",\"id\":%u,\"seq\":%u}", (unsigned)p->id, ++seq);
            esp_websocket_client_send_text(ws, text, n, 250);
        }
    }
}
static void receive(void *arg, esp_event_base_t base, int32_t event, void *ptr) {
    static packet p;
    esp_websocket_event_data_t *d = ptr;
    if (event == WEBSOCKET_EVENT_DISCONNECTED) {
        linked = false;
        stream = 0;
        xQueueReset(output);
        ESP_LOGW("ws", "offline");
        return;
    }
    if (event != WEBSOCKET_EVENT_DATA || !d->data_len || d->data_len != d->payload_len)
        return;
    if (d->op_code == 2 && d->data_len > 4 && d->data_len <= 3204) {
        memcpy(&p.id, d->data_ptr, 4);
        p.n = d->data_len - 4;
        if (p.id != stream)
            return;
        memcpy(p.pcm, d->data_ptr + 4, p.n);
        xQueueSend(output, &p, 0);
        return;
    }
    if (d->op_code != 1)
        return;
    cJSON *j = cJSON_ParseWithLength(d->data_ptr, d->data_len);
    if (!j)
        return;
    cJSON *v = cJSON_GetObjectItem(j, "volume"), *w = cJSON_GetObjectItem(j, "wake"),
          *s = cJSON_GetObjectItem(j, "id");
    if (cJSON_IsNumber(v))
        volume(v->valueint);
    if (cJSON_IsBool(w))
        wake = cJSON_IsTrue(w);
    cJSON *word = cJSON_GetObjectItem(j, "word");
    if (cJSON_IsNumber(word) && dual_wake)
        wake = word->valueint;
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
        linked = true;
        ESP_LOGI("ws", "mode=%u %s", id & 255,
                 cJSON_GetStringValue(cJSON_GetObjectItem(j, "reason")) ?: "");
    }
    cJSON_Delete(j);
}
static void buttons(void) {
    static int64_t down, click;
    static bool held;
    int64_t now = ms();
    unsigned id = stream;
    int mode = id & 255;
    if (pressed()) {
        if (!down) {
            down = now;
            held = false;
        }
        if (!held && now - down > 50 && (mode == CALL || mode == RING || mode == HOLD)) {
            muted = true;
            signal_event("hangup", id);
            held = true;
            click = 0;
        }
        if (!held && now - down > 6000) {
            held = true;
            provision();
            light(0x160016);
        }
    } else if (down) {
        if (!held && now - down > 35) {
            if (now - down > 850) {
                signal_event("record", id);
                click = 0;
            } else if (click) {
                signal_event("dial", id);
                click = 0;
            } else
                click = now;
        }
        down = 0;
    } else if (click && now - click > 350) {
        signal_event(mode == RECORD || mode == LISTEN ? "finish" : "listen", id);
        click = 0;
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
    cfg->wakenet_model_name = esp_srmodel_filter(models, ESP_WN_PREFIX, "nihaoxiaozhi");
    cfg->wakenet_model_name_2 = esp_srmodel_filter(models, ESP_WN_PREFIX, "xiaoaitongxue");
    dual_wake = cfg->wakenet_model_name_2 != NULL;
    assert(cfg->wakenet_model_name);
    cfg->memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
    afe = esp_afe_handle_from_config(cfg);
    audio = afe->create_from_config(cfg);
    assert(audio);
    afe_config_free(cfg);
    output = xQueueCreate(12, sizeof(packet));
    assert(output);
    static char headers[512];
    snprintf(headers, sizeof headers, "Authorization: Bearer %s\r\nX-Role: %s\r\nX-Version: %s\r\nX-Protocol: 2\r\nX-Audio: pcm,opus;16000;20\r\n",
             device_token, ROLE_NAME, esp_app_get_description()->version);
    esp_websocket_client_config_t conf = {.uri = ENDPOINT,
                                          .headers = headers,
                                          .buffer_size = 8192,
                                          .task_stack = 8192,
                                          .reconnect_timeout_ms = 1500,
                                          .network_timeout_ms = 5000,
                                          .ping_interval_sec = 3,
                                          .pingpong_timeout_sec = 4,
                                          .crt_bundle_attach = esp_crt_bundle_attach};
    ws = esp_websocket_client_init(&conf);
    assert(ws);
    esp_websocket_register_events(ws, WEBSOCKET_EVENT_ANY, receive, NULL);
    xTaskCreatePinnedToCore(feed, "mic", 4096, NULL, 6, NULL, 0);
    xTaskCreatePinnedToCore(transmit, "uplink", 32768, NULL, 5, NULL, 1);
    xTaskCreate(playback, "speaker", 24576, NULL, 5, NULL);
    esp_task_wdt_add(NULL);
    int last = -1, previous = 0;
    bool started = false, valid = false;
    int64_t changed = 0, health = 0;
    const uint32_t colors[] = {0x000404, 0x002020, 0x002000, 0x220000, 0x04041a,
                               0x131000, 0x182000, 0x200a00, 0x200002, 0x120022};
    while (1) {
        if (online && !started) {
            ESP_ERROR_CHECK(esp_websocket_client_start(ws));
            started = true;
        }
        unsigned id = stream;
        int mode = id & 255;
        int state = !online ? -2 : !linked ? -1 : mode;
        if (last != state) {
            last = state;
            changed = ms();
            light(!online ? 0x130300 : !linked ? 0x12000a : colors[mode]);
        }
        if (mode == RING)
            light(((ms() - changed) / 180) % 2 ? 0x220f00 : 0x003800);
        if (mode == RING && ms() - changed > 1300) {
            signal_event("ready", id);
            changed = ms();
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
            if (frames != previous) {
                esp_task_wdt_reset();
                previous = frames;
            }
            if (!valid && linked && frames > 150) {
                esp_ota_mark_app_valid_cancel_rollback();
                valid = true;
                ESP_LOGI("health", "ready frames=%d", frames);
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
