/* Copyright (C) 2026 Beijing Institute of Open Source Chip */
#include "virtio_backend.h"

#include <assert.h>
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static void event(void *opaque, virtio_backend_handle_t handle, unsigned events)
{
	(void)handle;
	if (events & VIRTIO_BACKEND_EVENT_ERROR)
		__atomic_add_fetch((int *)opaque, 1, __ATOMIC_RELAXED);
}

static void log_message(void *opaque, int level, const char *fmt, va_list ap)
{
	(void)opaque;
	(void)level;
	vfprintf(stderr, fmt, ap);
	fputc('\n', stderr);
}

static int64_t milliseconds(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec * 1000LL + ts.tv_nsec / 1000000;
}

static void receive(virtio_backend_handle_t backend, const void *expected,
		    size_t len, int retry)
{
	uint8_t buf[65536];
	struct virtio_backend_io io = {
		.type = VIRTIO_BACKEND_IO_PACKET, .buf = buf, .cap = sizeof(buf),
	};
	int64_t end = milliseconds() + 5000;
	int ret;
	uint64_t token;

	while ((ret = virtio_backend_read(backend, &io)) < 0 &&
	       milliseconds() < end)
		usleep(1000);
	assert(ret >= 0 && io.len == len && !memcmp(buf, expected, len));
	token = io.token;
	if (retry) {
		assert(!virtio_backend_read_done(backend, token, 0));
		memset(buf, 0, sizeof(buf));
		assert(virtio_backend_read(backend, &io) >= 0);
		assert(io.token == token && io.len == len);
		assert(!memcmp(buf, expected, len));
	}
	assert(!virtio_backend_read_done(backend, token, 1));
}

int main(int argc, char **argv)
{
	static const struct virtio_backend_callbacks callbacks = {
		.event = event, .log = log_message,
	};
	int errors_a = 0, errors_b = 0;
	struct virtio_backend_config cfg = {
		.type = VIRTIO_BACKEND_NET, .callbacks = &callbacks,
		.callback_opaque = &errors_a,
		.u.net.backend = VIRTIO_BACKEND_NET_VDE,
	};
	virtio_backend_handle_t a, b;
	uint8_t frame[1514];
	struct virtio_backend_io io = {
		.type = VIRTIO_BACKEND_IO_PACKET, .buf = frame, .len = sizeof(frame),
	};
	unsigned int i;
	int64_t end;
	char *vde_url;

	assert(argc == 3);
	assert(!virtio_backend_create(&cfg));
	cfg.u.net.vde_url = "vde://";
	assert(!virtio_backend_create(&cfg));
	cfg.u.net.vde_url = "slirp://";
	assert(!virtio_backend_create(&cfg));
	cfg.u.net.vde_url = "/nonexistent/my-virtio-vde-switch";
	assert(!virtio_backend_create(&cfg));
	cfg.u.net.vde_url = argv[1];
	a = virtio_backend_create(&cfg);
	assert(a);
	vde_url = malloc(strlen(argv[1]) + sizeof("vde://"));
	assert(vde_url);
	sprintf(vde_url, "vde://%s", argv[1]);
	cfg.u.net.vde_url = vde_url;
	cfg.callback_opaque = &errors_b;
	b = virtio_backend_create(&cfg);
	free(vde_url);
	assert(b);
	for (i = 0; i < sizeof(frame); i++)
		frame[i] = i % 251;
	memset(frame, 0xff, 6);
	memcpy(frame + 6, "\x52\x54\x00\x77\x00\x01", 6);
	frame[12] = 0x88;
	frame[13] = 0xb5;
	assert(virtio_backend_write(a, &io) == sizeof(frame));
	receive(b, frame, sizeof(frame), 1);
	memcpy(frame + 6, "\x52\x54\x00\x77\x00\x02", 6);
	assert(virtio_backend_write(b, &io) == sizeof(frame));
	receive(a, frame, sizeof(frame), 0);

	/* A stalled frontend must not block the worker's TX or destruction. */
	for (i = 0; i < 8192; i++)
		assert(!virtio_backend_push_readable(a, frame, 64));
	assert(virtio_backend_push_readable(a, frame, 64) == -ENOSPC);
	assert(virtio_backend_write(a, &io) == sizeof(frame));
	receive(b, frame, sizeof(frame), 0);
	virtio_backend_destroy(a);

	assert(!kill(atoi(argv[2]), SIGTERM));
	end = milliseconds() + 5000;
	while (!__atomic_load_n(&errors_b, __ATOMIC_RELAXED) &&
	       milliseconds() < end)
		usleep(1000);
	assert(__atomic_load_n(&errors_b, __ATOMIC_RELAXED));
	assert(virtio_backend_write(b, &io) < 0);
	virtio_backend_destroy(b);
	puts("PASS: VDE frames, RX retry, queue pressure, disconnect and shutdown");
	return 0;
}
