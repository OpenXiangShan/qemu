/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef MY_VIRTIO_PERF_INTERNAL_H
#define MY_VIRTIO_PERF_INTERNAL_H

#include "virtio_perf.h"
#include "virtio.h"

uint64_t vperf_now(struct virtio_device *dev, unsigned level);
void vperf_span(struct virtio_device *dev, unsigned kind, uint64_t start,
		uint64_t addr, uint64_t physical, uint64_t length,
		int64_t result, uint64_t aux, uint64_t value);
void vperf_auto(struct virtio_device *dev);
void vperf_batch_begin(struct virtio_device *dev);
void vperf_batch_end(struct virtio_device *dev);
void vperf_req_begin(struct virtio_device *dev, struct virtio_queue *vq);
void vperf_req_head(struct virtio_device *dev, uint16_t head);
void vperf_req_meta(struct virtio_device *dev, uint64_t sector, uint32_t bytes,
		    uint32_t opcode);
void vperf_req_result(struct virtio_device *dev, int result);
void vperf_req_end(struct virtio_device *dev);
void vperf_phase(struct virtio_device *dev, unsigned phase);
void vperf_reset(struct virtio_device *dev);
void vperf_transport(struct virtio_device *dev, unsigned transport);
int vperf_mem_read(struct virtio_device *dev, uint64_t logical,
		   uint64_t physical, void *buf, uint32_t len);
int vperf_mem_write(struct virtio_device *dev, uint64_t logical,
		    uint64_t physical, void *buf, uint32_t len);

#endif
