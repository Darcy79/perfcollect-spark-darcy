/* Screen complete little-endian LP64 kd_buf records. Python owns framing. */
#include <stddef.h>
#include <stdint.h>

#define EXPORT __declspec(dllexport)
#define RECORD_BYTES 64u
#define DEBUGID_OFFSET 48u
#define MAX_RECORDS 1024u

EXPORT uint32_t ios_graphics_filter_abi(void) { return 1; }

EXPORT int32_t ios_graphics_filter(const uint8_t *records, size_t bytes,
                                   uint32_t graphics, uint32_t lost,
                                   uint16_t *positions, uint32_t capacity) {
    if (!records || !positions || !bytes || bytes % RECORD_BYTES ||
        bytes > MAX_RECORDS * RECORD_BYTES)
        return -1;
    uint32_t count = (uint32_t)(bytes / RECORD_BYTES);
    if (capacity < count) return -1;
    uint32_t written = 0;
    for (uint32_t i = 0; i < count; ++i) {
        const uint8_t *id = records + i * RECORD_BYTES + DEBUGID_OFFSET;
        uint32_t code = ((uint32_t)id[0] & 0xfcu) | ((uint32_t)id[1] << 8) |
                        ((uint32_t)id[2] << 16) | ((uint32_t)id[3] << 24);
        if (code == graphics || code == lost)
            positions[written++] = (uint16_t)i;
    }
    return (int32_t)written;
}
