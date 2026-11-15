#ifndef MY_VIRTIO_CHECKPOINT_H
#define MY_VIRTIO_CHECKPOINT_H

#include <stdint.h>
#include <stddef.h>

#define MY_VIRTIO_CPT_MAGIC 0x4d565243U /* MVRC */
#define MY_VIRTIO_CPT_VERSION 2U

static inline void my_cpt_put_le16(uint8_t *p, uint16_t v)
{
    p[0] = v;
    p[1] = v >> 8;
}

static inline void my_cpt_put_le32(uint8_t *p, uint32_t v)
{
    for (unsigned int i = 0; i < 4; i++) {
        p[i] = v >> (i * 8);
    }
}

static inline void my_cpt_put_le64(uint8_t *p, uint64_t v)
{
    for (unsigned int i = 0; i < 8; i++) {
        p[i] = v >> (i * 8);
    }
}

static inline uint16_t my_cpt_get_le16(const uint8_t *p)
{
    return (uint16_t)p[0] | ((uint16_t)p[1] << 8);
}

static inline uint32_t my_cpt_get_le32(const uint8_t *p)
{
    uint32_t v = 0;
    for (unsigned int i = 0; i < 4; i++) {
        v |= (uint32_t)p[i] << (i * 8);
    }
    return v;
}

static inline uint64_t my_cpt_get_le64(const uint8_t *p)
{
    uint64_t v = 0;
    for (unsigned int i = 0; i < 8; i++) {
        v |= (uint64_t)p[i] << (i * 8);
    }
    return v;
}

#endif
