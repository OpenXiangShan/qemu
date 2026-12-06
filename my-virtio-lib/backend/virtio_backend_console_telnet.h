#ifndef VIRTIO_BACKEND_CONSOLE_TELNET_H
#define VIRTIO_BACKEND_CONSOLE_TELNET_H
#include <stddef.h>
#include <stdint.h>

struct console_telnet {
	unsigned char state, command;
};
/* Refuse unsupported options; negotiate binary mode in both directions. */
extern const uint8_t console_telnet_greeting[6];
size_t console_telnet_encode(uint8_t *dst, const uint8_t *src, size_t len);
size_t console_telnet_decode(struct console_telnet *state, uint8_t *dst,
			     const uint8_t *src, size_t len, uint8_t *reply,
			     size_t *reply_len);
#endif
