/* Copyright (C) 2026 Beijing Institute of Open Source Chip */
#include "virtio_backend.h"

#include <stdint.h>
#include <stdio.h>
#include <string.h>

/* An idle real backend: status must work before any guest frames exist. */
int main(int argc, char **argv)
{
	struct virtio_backend_config config = {
		.type = VIRTIO_BACKEND_NET,
		.u.net.backend = VIRTIO_BACKEND_NET_VDE,
	};
	virtio_backend_handle_t backend;
	unsigned int bytes[6];
	uint8_t mac[6];
	int i;

	if (argc != 3)
		return 2;
	config.u.net.vde_url = argv[1];
	if (strcmp(argv[2], "-")) {
		if (sscanf(argv[2], "%x:%x:%x:%x:%x:%x",
			   &bytes[0], &bytes[1], &bytes[2],
			   &bytes[3], &bytes[4], &bytes[5]) != 6)
			return 2;
		for (i = 0; i < 6; i++) {
			if (bytes[i] > 255)
				return 2;
			mac[i] = bytes[i];
		}
		config.u.net.mac = mac;
	}
	backend = virtio_backend_create(&config);
	if (!backend)
		return 1;
	puts("READY");
	fflush(stdout);
	(void)getchar();
	virtio_backend_destroy(backend);
	return 0;
}
