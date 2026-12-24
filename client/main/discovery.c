#include "discovery.h"
#include "local.h"

#ifdef LAN_ENDPOINT
const char *service_endpoint(bool refresh) {
    return LAN_ENDPOINT;
}
#else
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "nvs.h"

#define CONFIG_URL "https://config.binyu.org/services.json"
#define SERVICE_NAME "esp32-audio"
#define MAX_BODY 4096

typedef struct {
    int version;
    int port;
    char host[254];
} service_t;

static bool valid(const service_t *s) {
    size_t n = strnlen(s->host, sizeof s->host);
    if (s->version <= 0 || s->port < 1 || s->port > 65535 || !n || n == sizeof s->host)
        return false;
    // 只允许 IPv4 或 DNS 主机名，拒绝凭据、路径及其他 URI 字段。
    size_t label = 0;
    for (size_t i = 0; i < n; ++i) {
        char c = s->host[i];
        if (c == '.') {
            if (!label || s->host[i - 1] == '-') return false;
            label = 0;
        } else {
            if (!(c >= 'a' && c <= 'z') && !(c >= 'A' && c <= 'Z') &&
                !(c >= '0' && c <= '9') && !(c == '-' && label)) return false;
            if (++label > 63) return false;
        }
    }
    return label && s->host[n - 1] != '-';
}

static bool parse(const char *body, service_t *out) {
    cJSON *root = cJSON_ParseWithOpts(body, NULL, true);
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(root, SERVICE_NAME);
    const cJSON *version = cJSON_GetObjectItemCaseSensitive(item, "version");
    const cJSON *port = cJSON_GetObjectItemCaseSensitive(item, "port");
    const char *protocol = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(item, "protocol"));
    const char *host = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(item, "host"));
    bool ok = cJSON_IsObject(root) && cJSON_IsObject(item) &&
              cJSON_IsNumber(version) && version->valuedouble == version->valueint &&
              cJSON_IsNumber(port) && port->valuedouble == port->valueint &&
              protocol && !strcmp(protocol, "wss") && host && strlen(host) < sizeof out->host;
    if (ok) {
        out->version = version->valueint;
        out->port = port->valueint;
        strcpy(out->host, host);
        ok = valid(out);
    }
    cJSON_Delete(root);
    return ok;
}

static bool fetch(service_t *out) {
    esp_http_client_config_t cfg = {
        .url = CONFIG_URL, .crt_bundle_attach = esp_crt_bundle_attach,
        .timeout_ms = 8000, .disable_auto_redirect = true,
    };
    esp_http_client_handle_t h = esp_http_client_init(&cfg);
    if (!h) return false;
    char *body = malloc(MAX_BODY + 1);
    bool ok = false;
    if (body && esp_http_client_open(h, 0) == ESP_OK &&
        esp_http_client_fetch_headers(h) >= 0 && esp_http_client_get_status_code(h) == 200) {
        int n = esp_http_client_read_response(h, body, MAX_BODY + 1);
        if (n > 0 && n <= MAX_BODY && esp_http_client_is_complete_data_received(h) &&
            !memchr(body, 0, n)) {
            body[n] = 0;
            ok = parse(body, out);
        }
    }
    free(body);
    esp_http_client_cleanup(h);
    return ok;
}

const char *service_endpoint(bool refresh) {
    static service_t cached;
    static char uri[280];
    static bool loaded;
    if (!loaded) {
        loaded = true;
        nvs_handle_t h;
        size_t len = sizeof cached;
        if (nvs_open("audio", NVS_READONLY, &h) == ESP_OK) {
            if (nvs_get_blob(h, "service", &cached, &len) != ESP_OK ||
                len != sizeof cached || !valid(&cached))
                cached = (service_t){0};
            nvs_close(h);
        }
    }
    if (!cached.version || refresh) {
        ESP_LOGI("config", "fetching %s", SERVICE_NAME);
        service_t next = {0};
        if (!fetch(&next)) {
            ESP_LOGW("config", "fetch failed, keeping previous endpoint");
        } else if (next.version != cached.version || next.port != cached.port ||
                   strcmp(next.host, cached.host)) {
            cached = next;
            nvs_handle_t h;
            esp_err_t err = nvs_open("audio", NVS_READWRITE, &h);
            if (err == ESP_OK) {
                err = nvs_set_blob(h, "service", &cached, sizeof cached);
                if (err == ESP_OK) err = nvs_commit(h);
                nvs_close(h);
            }
            if (err != ESP_OK) ESP_LOGW("config", "NVS: %s", esp_err_to_name(err));
        }
    }
    if (!cached.version) return NULL;
    snprintf(uri, sizeof uri, "wss://%s:%d/device", cached.host, cached.port);
    ESP_LOGI("config", "v%d %s", cached.version, uri);
    return uri;
}
#endif
