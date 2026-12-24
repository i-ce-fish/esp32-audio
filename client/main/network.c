#include "esp_timer.h"
#include "audio.h"
#include <string.h>
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_http_server.h"
#include "esp_crt_bundle.h"
#include "esp_https_ota.h"
#include "esp_ota_ops.h"
#include "esp_app_desc.h"
#include "esp_sntp.h"
#include "esp_log.h"
#include "nvs_flash.h"
#include "cJSON.h"

volatile bool online;
char device_token[129];
static char setup_password[13];

// Built-in fallback for an unprovisioned or disconnected device. This password
// is readable in app/OTA images; NVS and per-device identity take priority.
#define FIRMWARE_WIFI_SSID "HOMEWIFI"
#define FIRMWARE_WIFI_PASSWORD "HOMEWIFI0727"
#define NET_COUNT (sizeof nets / sizeof nets[0])
// Keep the three-slot on-disk layout so app-only OTA rollback remains compatible.
#define STORED_NET_COUNT (NET_COUNT - 1)

// Per-unit credentials live in NVS and survive app-only OTA.
static void identity_string(nvs_handle_t h, const char *name, char *out, size_t size, bool required) {
    esp_err_t err = nvs_get_str(h, name, out, &size);
    if (!required && err == ESP_ERR_NVS_NOT_FOUND) return;
    ESP_ERROR_CHECK(err);
}
static volatile bool ap;
static wifi_config_t nets[4];
static int index_now, failures;
static nvs_handle_t store;
static esp_timer_handle_t retry;
static int next_network(void) {
    for (int i = 1; i <= (int)NET_COUNT; i++) {
        int candidate = (index_now + i) % (int)NET_COUNT;
        if (nets[candidate].sta.ssid[0])
            return candidate;
    }
    return -1;
}
static void connect_next(void *arg) {
    if (ap || online)
        return;
    if (++failures % 2 == 0) {
        int next = next_network();
        if (next >= 0)
            index_now = next;
    }
    esp_wifi_set_config(WIFI_IF_STA, &nets[index_now]);
    esp_wifi_connect();
}
static void event(void *arg, esp_event_base_t base, int32_t id, void *data) {
    if (base == IP_EVENT) {
        online = true;
        failures = 0;
        ESP_LOGI("net", "connected " IPSTR, IP2STR(&((ip_event_got_ip_t *)data)->ip_info.ip));
    } else if (id == WIFI_EVENT_STA_DISCONNECTED) {
        online = false;
        esp_timer_start_once(retry, 2000000);
    }
}
static esp_err_t page(httpd_req_t *r) {
    httpd_resp_set_type(r, "text/html;charset=utf-8");
    return httpd_resp_sendstr(
        r, "<meta name=viewport content='width=device-width'><h2>连接 Wi-Fi</h2><input id=s "
           "placeholder=SSID><input type=password id=p placeholder=密码><button "
           "onclick=\"fetch('/"
           "',{method:'POST',body:JSON.stringify([s.value,p.value])}).then(r=>alert(r.ok?'"
           "已保存，即将重启':'请检查输入'))\">保存</button>");
}
static bool setnet(int i, const char *s, const char *p) {
    if (!s || !p || !*s || strlen(s) > 32 || strlen(p) > 63)
        return false;
    memset(&nets[i], 0, sizeof(wifi_config_t));
    memcpy(nets[i].sta.ssid, s, strlen(s));
    strcpy((char *)nets[i].sta.password, p);
    return true;
}
static esp_err_t save(httpd_req_t *r) {
    char buf[512] = {0};
    int n = 0;
    if (r->content_len >= sizeof buf)
        return ESP_FAIL;
    while (n < r->content_len) {
        int k = httpd_req_recv(r, buf + n, r->content_len - n);
        if (k <= 0)
            return ESP_FAIL;
        n += k;
    }
    cJSON *j = cJSON_Parse(buf);
    bool ok = setnet(0, cJSON_GetStringValue(cJSON_GetArrayItem(j, 0)),
                     cJSON_GetStringValue(cJSON_GetArrayItem(j, 1)));
    cJSON_Delete(j);
    if (!ok || nvs_set_blob(store, "wifi", nets, sizeof(wifi_config_t) * STORED_NET_COUNT) ||
        nvs_commit(store))
        return httpd_resp_send_500(r);
    httpd_resp_sendstr(r, "OK");
    vTaskDelay(500);
    esp_restart();
    return ESP_OK;
}
void provision(void) {
    if (ap)
        return;
    ap = true;
    online = false;
    esp_wifi_disconnect();
    esp_netif_create_default_wifi_ap();
    wifi_config_t c = {.ap = {.ssid = "Audio-Setup",
                              .authmode = WIFI_AUTH_WPA2_PSK,
                              .max_connection = 1}};
    strlcpy((char *)c.ap.password, setup_password, sizeof c.ap.password);
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_APSTA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP, &c));
    httpd_config_t h = HTTPD_DEFAULT_CONFIG();
    httpd_handle_t server;
    ESP_ERROR_CHECK(httpd_start(&server, &h));
    httpd_uri_t uri = {.uri = "/", .method = HTTP_GET, .handler = page};
    httpd_register_uri_handler(server, &uri);
    uri.method = HTTP_POST;
    uri.handler = save;
    httpd_register_uri_handler(server, &uri);
}
void network_init(void) {
    ESP_ERROR_CHECK(nvs_flash_init());
    ESP_ERROR_CHECK(nvs_open("audio", NVS_READWRITE, &store));
    memset(nets, 0, sizeof nets);
    size_t size = sizeof(wifi_config_t) * STORED_NET_COUNT;
    if (nvs_get_blob(store, "wifi", nets, &size) != ESP_OK)
        index_now = 1;
    nvs_handle_t identity;
    ESP_ERROR_CHECK(nvs_open("identity", NVS_READONLY, &identity));
    char role[16], ssid[33] = {0}, password[64] = {0};
    identity_string(identity, "role", role, sizeof role, true);
    ESP_ERROR_CHECK(strcmp(role, ROLE_NAME) ? ESP_ERR_INVALID_STATE : ESP_OK);
    identity_string(identity, "token", device_token, sizeof device_token, true);
    identity_string(identity, "setup", setup_password, sizeof setup_password, true);
    for (int i = 1; i <= 2; i++) {
        ssid[0] = password[0] = 0;
        identity_string(identity, i == 1 ? "WIFI_SSID" : "WIFI2", ssid, sizeof ssid, false);
        identity_string(identity, i == 1 ? "WIFI_PASSWORD" : "PASS2", password, sizeof password, false);
        setnet(i, ssid, password);
    }
    nvs_close(identity);
    setnet((int)NET_COUNT - 1, FIRMWARE_WIFI_SSID, FIRMWARE_WIFI_PASSWORD);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    esp_wifi_set_storage(WIFI_STORAGE_RAM);
    esp_timer_create_args_t args = {.callback = connect_next, .name = "retry"};
    ESP_ERROR_CHECK(esp_timer_create(&args, &retry));
    esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, event, NULL);
    esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, event, NULL);
    esp_wifi_set_mode(WIFI_MODE_STA);
    esp_wifi_start();
    esp_wifi_set_ps(WIFI_PS_NONE);
    esp_sntp_setoperatingmode(SNTP_OPMODE_POLL);
    esp_sntp_setservername(0, "ntp.aliyun.com");
    esp_sntp_init();
    if (!nets[index_now].sta.ssid[0]) {
        int next = next_network();
        if (next >= 0)
            index_now = next;
    }
    if (!nets[index_now].sta.ssid[0])
        provision();
    else
        connect_next(NULL);
}
int wake_word_get(int fallback) {
    uint8_t value;
    if (nvs_get_u8(store, "wake", &value) == ESP_OK && value <= 4)
        return value;
    return fallback;
}
void wake_word_set(int value) {
    if (value < 0 || value > 4 || nvs_set_u8(store, "wake", (uint8_t)value) ||
        nvs_commit(store))
        ESP_LOGW("net", "wake word not saved");
}
// Hash the exact downloaded binary, not the image digest embedded by IDF.
#include "mbedtls/sha256.h"
void upgrade(const char *url, const char *sha) {
    if (!url || strncmp(url, "https://", 8) || !sha || strlen(sha) != 64)
        return;
    esp_http_client_config_t cfg = {.url = url,
                                    .crt_bundle_attach = esp_crt_bundle_attach,
                                    .timeout_ms = 15000,
                                    .disable_auto_redirect = true};
    esp_http_client_handle_t h = esp_http_client_init(&cfg);
    if (!h)
        return;
    esp_ota_handle_t ota = 0;
    const esp_partition_t *part = esp_ota_get_next_update_partition(NULL);
    uint8_t buf[2048], digest[32];
    char hex[65];
    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    mbedtls_sha256_starts(&ctx, 0);
    if (esp_http_client_open(h, 0) || esp_http_client_fetch_headers(h) < 0 ||
        esp_http_client_get_status_code(h) != 200 ||
        esp_ota_begin(part, OTA_WITH_SEQUENTIAL_WRITES, &ota))
        goto done;
    int n;
    while ((n = esp_http_client_read(h, (char *)buf, sizeof buf)) > 0) {
        if (esp_ota_write(ota, buf, n))
            goto done;
        mbedtls_sha256_update(&ctx, buf, n);
    }
    if (n < 0 || !esp_http_client_is_complete_data_received(h))
        goto done;
    mbedtls_sha256_finish(&ctx, digest);
    for (int i = 0; i < 32; i++)
        sprintf(hex + 2 * i, "%02x", digest[i]);
    if (strcmp(hex, sha))
        goto done;
    esp_err_t result = esp_ota_end(ota);
    ota = 0;
    esp_app_desc_t desc;
    if (!result && !esp_ota_get_partition_description(part, &desc) &&
        !strcmp(desc.project_name, ROLE_NAME) && !esp_ota_set_boot_partition(part))
        esp_restart();
done:
    if (ota)
        esp_ota_abort(ota);
    mbedtls_sha256_free(&ctx);
    esp_http_client_cleanup(h);
    ESP_LOGE("ota", "upgrade rejected");
}
