#pragma once
#include <stdint.h>
#include <stdbool.h>
#include "esp_websocket_client.h"
#include "local.h"
void board_init(void);
void light(uint32_t rgb);
void volume(int value);
void capture(int16_t *data, int bytes);
void play(void *data, int bytes);
bool pressed(void);
void network_init(void);
extern char device_token[129];
void provision(void);
void upgrade(const char *url, const char *sha);
extern volatile bool online;
