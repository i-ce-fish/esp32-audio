#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

// The WebSocket client posts one frame as several events when the payload does not
// arrive in a single read. Collect the chunks by their payload offset and report the
// payload length once it is complete; 0 means "still incomplete or unusable".
// `len` is -1 while no payload is being collected, so a chunk that does not continue
// the previous one can never be stitched onto stale bytes.
static inline int collect(uint8_t *buf, int cap, int *len, int offset, int chunk,
                          int total, const void *data) {
    int have = offset == 0 ? 0 : *len;
    if (total <= 0 || total > cap || have < 0 || offset != have || chunk <= 0 ||
        chunk > total - have) {
        *len = -1;
        return 0;
    }
    memcpy(buf + have, data, chunk);
    have += chunk;
    if (have != total) {
        *len = have;
        return 0;
    }
    *len = -1;
    return total;
}
