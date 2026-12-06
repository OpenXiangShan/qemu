/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef MY_VIRTIO_PERF_H
#define MY_VIRTIO_PERF_H

#include <stddef.h>
#include <stdint.h>
#include "virtio_wrapper.h"

enum virtio_perf_level {
	VPERF_OFF,
	VPERF_REQUEST,
	VPERF_MEMORY,
};

enum virtio_perf_kind {
	VPERF_BATCH = 1,
	VPERF_REQ,
	VPERF_CONSUME,
	VPERF_META,
	VPERF_MEM_READ,
	VPERF_MEM_WRITE,
	VPERF_DMA_READ,
	VPERF_DMA_WRITE,
	VPERF_BACKEND,
	VPERF_USED,
	VPERF_NOTIFY,
	VPERF_GBUS_POLL,
	VPERF_CSR_READ,
	VPERF_CSR_WRITE,
	VPERF_RESET,
};

enum virtio_perf_phase {
	VPERF_OTHER,
	VPERF_DESC,
	VPERF_AVAIL,
	VPERF_USED_RING,
	VPERF_HEADER,
	VPERF_PAYLOAD,
	VPERF_STATUS,
};

struct virtio_perf_config {
	enum virtio_perf_level level;
	const char
	    *path; /* New JSONL file; an existing file is never overwritten. */
	size_t capacity; /* Events retained until flush; zero selects 524288. */
	uint64_t (*clock_ns)(void *opaque); /* Monotonic nanoseconds. */
	void *clock_opaque;
};

/*
 * Configure before device work starts, on the device's owning thread.
 * No libvirtio_ops or transport ABI changes are required. NULL disables it.
 * Explicit flush is useful for long-running FPGA servers; it does file I/O.
 */
int virtio_perf_configure(virtio_handle_t handle,
			  const struct virtio_perf_config *config);
int virtio_perf_flush(virtio_handle_t handle);
void virtio_perf_close(virtio_handle_t handle);

#endif
