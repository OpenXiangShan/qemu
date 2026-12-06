#include "virtio_backend_console_telnet.h"

/* IAC WILL BINARY; IAC DO BINARY. The guest provides console echo. */
const uint8_t console_telnet_greeting[6] = { 255, 251, 0, 255, 253, 0 };
size_t console_telnet_encode(uint8_t *dst, const uint8_t *src, size_t len)
{
	size_t i, out = 0;
	for (i = 0; i < len; i++) {
		dst[out++] = src[i];
		if (src[i] == 255)
			dst[out++] = 255;
	}
	return out;
}

size_t console_telnet_decode(struct console_telnet *s, uint8_t *dst,
			     const uint8_t *src, size_t len, uint8_t *reply,
			     size_t *reply_len)
{
	size_t i, out = 0, replies = 0;
	for (i = 0; i < len; i++) {
		uint8_t c = src[i];
		switch (s->state) {
		case 0:
			if (c == 255)
				s->state = 1;
			else
				dst[out++] = c;
			break;
		case 1:
			if (c == 255) {
				dst[out++] = c;
				s->state = 0;
			} else if (c >= 251 && c <= 254) {
				s->command = c;
				s->state = 2;
			} else
				s->state = c == 250 ? 3 : 0;
			break;
		case 2:
			/* BINARY was requested in each direction in the
			 * greeting. */
			if (c != 0 &&
			    (s->command == 251 || s->command == 253)) {
				reply[replies++] = 255;
				reply[replies++] =
				    s->command == 251 ? 254 : 252;
				reply[replies++] = c;
			}
			s->state = 0;
			break;
		case 3:
			if (c == 255)
				s->state = 4;
			break;
		case 4:
			s->state = c == 240 ? 0 : 3;
			break;
		}
	}
	*reply_len = replies;
	return out;
}
