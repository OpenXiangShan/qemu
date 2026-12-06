/* SPDX-License-Identifier: GPL-2.0-or-later */
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include "virtio_mmio.h"
#include "virtio_perf_internal.h"

struct perf_event {
	uint64_t seq;
	uint64_t request;
	uint64_t parent;
	uint64_t start;
	uint64_t end;
	uint64_t device;
	uint64_t ring;
	uint64_t addr;
	uint64_t physical;
	uint64_t length;
	uint64_t result;
	uint64_t aux;
	uint64_t value;
	uint64_t generation;
	uint64_t avail;
	uint64_t head;
	uint64_t queue;
	uint64_t kind;
	uint64_t phase;
	uint64_t transport;
};

struct virtio_perf {
	struct virtio_perf *next;
	struct perf_event *events;
	FILE *file;
	size_t capacity;
	size_t count;
	size_t flushed;
	uint64_t dropped;
	uint64_t serial;
	uint64_t req_serial;
	uint64_t request;
	uint64_t req_start;
	uint64_t batch;
	uint64_t batch_start;
	uint64_t device;
	uint64_t generation;
	uint64_t ring;
	uint64_t avail;
	uint64_t head;
	uint64_t sector;
	uint64_t bytes;
	uint64_t opcode;
	unsigned level;
	unsigned phase;
	unsigned transport;
	int result;
	struct virtio_queue *vq;
	uint64_t (*clock_ns)(void *);
	void *clock_opaque;
};

static struct virtio_perf *perf_list;
static int exit_registered;

static uint64_t host_clock(void *opaque)
{
	struct timespec ts;

	(void)opaque;
	if (clock_gettime(CLOCK_MONOTONIC_RAW, &ts))
		return 0;
	return (uint64_t)ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}

static int flush_context(struct virtio_perf *p)
{
	size_t i;

	for (i = p->flushed; i < p->count; i++) {
		const struct perf_event *e = &p->events[i];

		if (fprintf(p->file,
			    "{\"seq\":%" PRIu64 ",\"request\":%" PRIu64
			    ",\"parent\":%" PRIu64 ",\"start\":%" PRIu64
			    ",\"end\":%" PRIu64 ",\"device\":%" PRIu64
			    ",\"ring\":%" PRIu64 ",\"addr\":%" PRIu64
			    ",\"physical\":%" PRIu64 ",\"length\":%" PRIu64
			    ",\"result\":%" PRId64 ",\"aux\":%" PRIu64
			    ",\"value\":%" PRIu64 ",\"generation\":%" PRIu64
			    ",\"avail\":%" PRIu64 ",\"head\":%" PRIu64
			    ",\"queue\":%" PRIu64 ",\"kind\":%" PRIu64
			    ",\"phase\":%" PRIu64 ",\"transport\":%" PRIu64
			    "}\n",
			    e->seq, e->request, e->parent, e->start, e->end,
			    e->device, e->ring, e->addr, e->physical, e->length,
			    (int64_t)e->result, e->aux, e->value, e->generation,
			    e->avail, e->head, e->queue, e->kind, e->phase,
			    e->transport) < 0)
			return -EIO;
	}
	p->flushed = p->count;
	if (fprintf(p->file,
		    "{\"checkpoint\":true,\"events\":%" PRIu64
		    ",\"dropped\":%" PRIu64 "}\n",
		    p->serial, p->dropped) < 0 ||
	    fflush(p->file))
		return -EIO;
	/* Reuse the buffer after an explicit flush. */
	p->count = p->flushed = 0;
	return 0;
}

static void flush_at_exit(void)
{
	struct virtio_perf *p;

	for (p = perf_list; p; p = p->next)
		if (flush_context(p))
			fprintf(stderr,
				"my-virtio perf: failed to flush trace\n");
}

int virtio_perf_flush(virtio_handle_t handle)
{
	struct virtio_mmio_dev *mdev = handle;

	return mdev && mdev->dev.perf ? flush_context(mdev->dev.perf) : 0;
}

void virtio_perf_close(virtio_handle_t handle)
{
	struct virtio_mmio_dev *mdev = handle;
	struct virtio_perf **link, *p;

	if (!mdev || !(p = mdev->dev.perf))
		return;
	if (flush_context(p))
		fprintf(stderr, "my-virtio perf: failed to close trace\n");
	for (link = &perf_list; *link && *link != p; link = &(*link)->next)
		;
	if (*link)
		*link = p->next;
	fclose(p->file);
	free(p->events);
	free(p);
	mdev->dev.perf = NULL;
}

int virtio_perf_configure(virtio_handle_t handle,
			  const struct virtio_perf_config *cfg)
{
	struct virtio_mmio_dev *mdev = handle;
	struct virtio_perf *p;
	size_t i;
	uint64_t before;
	uint64_t after;
	uint64_t minimum = UINT64_MAX;
	uint64_t cost = UINT64_MAX;
	int fd;

	if (!mdev || (cfg && cfg->level > VPERF_MEMORY))
		return -EINVAL;
	if (!cfg || !cfg->level) {
		virtio_perf_close(handle);
		return 0;
	}
	if (!cfg->path || mdev->dev.perf)
		return -EINVAL;
	p = calloc(1, sizeof(*p));
	if (!p)
		return -ENOMEM;
	p->capacity = cfg->capacity ? cfg->capacity : 524288;
	if (p->capacity > SIZE_MAX / sizeof(*p->events)) {
		free(p);
		return -EINVAL;
	}
	p->events = calloc(p->capacity, sizeof(*p->events));
	if (!p->events) {
		free(p);
		return -ENOMEM;
	}
	/* Fault in trace pages before measured device work. */
	for (i = 0; i < p->capacity * sizeof(*p->events); i += 4096)
		((volatile unsigned char *)p->events)[i] = 0;
	fd = open(cfg->path, O_WRONLY | O_CREAT | O_EXCL, 0600);
	if (fd < 0) {
		int error = -errno;

		free(p->events);
		free(p);
		return error;
	}
	p->file = fdopen(fd, "w");
	if (!p->file) {
		close(fd);
		free(p->events);
		free(p);
		return -EIO;
	}
	p->clock_ns = cfg->clock_ns ? cfg->clock_ns : host_clock;
	p->clock_opaque = cfg->clock_opaque;
	p->device = mdev->start;
	p->transport =
	    mdev->dev.vn && !strcmp(mdev->dev.vn->name, "virtio_gbus");
	p->level = cfg->level;
	p->head = UINT16_MAX;
	for (i = 0; i < 10000; i++) {
		before = p->clock_ns(p->clock_opaque);
		after = p->clock_ns(p->clock_opaque);
		if (after >= before && after - before < cost)
			cost = after - before;
		if (after > before && after - before < minimum)
			minimum = after - before;
	}
	fprintf(p->file,
		"{\"format\":\"my-virtio-perf\",\"version\":1,"
		"\"clock\":\"%s\",\"clock_pair_min_ns\":%" PRIu64
		",\"clock_min_positive_ns\":%" PRIu64 ",\"level\":%u,"
		"\"capacity\":%zu,\"callback_completion\":"
		"\"platform-defined\"}\n",
		cfg->clock_ns ? "custom-ns" : "monotonic_raw", cost,
		minimum == UINT64_MAX ? 0 : minimum, p->level, p->capacity);
	fflush(p->file);
	p->next = perf_list;
	perf_list = p;
	mdev->dev.perf = p;
	if (!exit_registered) {
		atexit(flush_at_exit);
		exit_registered = 1;
	}
	return 0;
}

void vperf_auto(struct virtio_device *dev)
{
	const char *level = getenv("MY_VIRTIO_PERF");
	const char *path = getenv("MY_VIRTIO_PERF_FILE");
	struct virtio_perf_config cfg = { 0 };
	struct virtio_mmio_dev *mdev =
	    container_of(dev, struct virtio_mmio_dev, dev);

	if (strcmp(dev->name, VIRTIO_EMU_NAME_BLK) || !level ||
	    !strcmp(level, "off"))
		return;
	if (!strcmp(level, "request"))
		cfg.level = VPERF_REQUEST;
	else if (!strcmp(level, "memory"))
		cfg.level = VPERF_MEMORY;
	else {
		fprintf(stderr, "my-virtio perf: invalid MY_VIRTIO_PERF\n");
		abort();
	}
	cfg.path = path;
	/* Use the explicit API when devices need distinct output paths. */
	if (virtio_perf_configure(mdev, &cfg)) {
		fprintf(stderr, "my-virtio perf: cannot create trace file\n");
		abort();
	}
}

uint64_t vperf_now(struct virtio_device *dev, unsigned level)
{
	struct virtio_perf *p = dev ? dev->perf : NULL;

	return p && p->level >= level ? p->clock_ns(p->clock_opaque)
				      : UINT64_MAX;
}

static unsigned memory_phase(struct virtio_perf *p, uint64_t addr)
{
	struct virtio_queue *q = p->vq;

	if (q) {
		if (addr >= q->vring.desc_pa &&
		    addr < q->vring.desc_pa + q->desc_count * 16ULL)
			return VPERF_DESC;
		if (addr >= q->vring.avail_pa &&
		    addr < q->vring.avail_pa + 6 + q->desc_count * 2ULL)
			return VPERF_AVAIL;
		if (addr >= q->vring.used_pa &&
		    addr < q->vring.used_pa + 6 + q->desc_count * 8ULL)
			return VPERF_USED_RING;
	}
	return p->phase;
}

void vperf_span(struct virtio_device *dev, unsigned kind, uint64_t start,
		uint64_t addr, uint64_t physical, uint64_t length,
		int64_t result, uint64_t aux, uint64_t value)
{
	struct virtio_perf *p = dev ? dev->perf : NULL;
	struct perf_event *e;
	uint64_t end;

	if (!p || start == UINT64_MAX)
		return;
	end = p->clock_ns(p->clock_opaque);
	p->serial++;
	if (p->count == p->capacity) {
		p->dropped++;
		return;
	}
	e = &p->events[p->count++];
	*e = (struct perf_event){
		.seq = p->serial,
		.request = p->request,
		.parent = p->batch,
		.start = start,
		.end = end,
		.device = p->device,
		.ring = p->ring,
		.addr = addr,
		.physical = physical,
		.length = length,
		.result = result,
		.aux = aux,
		.value = value,
		.generation = p->generation,
		.avail = p->avail,
		.head = p->head,
		.kind = kind,
		.phase = memory_phase(p, addr),
		.transport = p->transport,
	};
}

void vperf_batch_begin(struct virtio_device *dev)
{
	struct virtio_perf *p = dev->perf;

	if (p) {
		p->batch_start = vperf_now(dev, VPERF_REQUEST);
		p->batch = p->serial + 1;
	}
}

void vperf_batch_end(struct virtio_device *dev)
{
	struct virtio_perf *p = dev->perf;

	if (p) {
		vperf_span(dev, VPERF_BATCH, p->batch_start, 0, 0, 0, 0, 0, 0);
		p->batch = 0;
	}
}

void vperf_req_begin(struct virtio_device *dev, struct virtio_queue *vq)
{
	struct virtio_perf *p = dev->perf;

	if (p) {
		p->request = ++p->req_serial;
		p->req_start = vperf_now(dev, VPERF_REQUEST);
		p->vq = vq;
		p->ring = vq->vring.desc_pa;
		p->avail = vq->last_avail_idx;
		p->head = UINT16_MAX;
		p->sector = p->bytes = p->opcode = 0;
		p->phase = VPERF_OTHER;
		p->result = -EIO;
	}
}

void vperf_req_head(struct virtio_device *dev, uint16_t head)
{
	struct virtio_perf *p = dev->perf;

	if (p && p->request) {
		p->head = head;
		vperf_span(dev, VPERF_CONSUME, vperf_now(dev, VPERF_REQUEST), 0,
			   0, 0, 0, 0, 0);
	}
}

void vperf_req_meta(struct virtio_device *dev, uint64_t sector, uint32_t bytes,
		    uint32_t opcode)
{
	struct virtio_perf *p = dev->perf;

	if (p) {
		p->sector = sector;
		p->bytes = bytes;
		p->opcode = opcode;
		vperf_span(dev, VPERF_META, vperf_now(dev, VPERF_REQUEST), 0, 0,
			   bytes, 0, sector, opcode);
	}
}

void vperf_req_result(struct virtio_device *dev, int result)
{
	if (dev->perf)
		dev->perf->result = result;
}

void vperf_req_end(struct virtio_device *dev)
{
	struct virtio_perf *p = dev->perf;

	if (p && p->request) {
		vperf_span(dev, VPERF_REQ, p->req_start, 0, 0, p->bytes,
			   p->result, p->sector, p->opcode);
		p->request = 0;
		p->phase = VPERF_OTHER;
	}
}

void vperf_phase(struct virtio_device *dev, unsigned phase)
{
	if (dev->perf)
		dev->perf->phase = phase;
}

void vperf_reset(struct virtio_device *dev)
{
	if (dev && dev->perf) {
		vperf_req_end(dev);
		vperf_span(dev, VPERF_RESET, vperf_now(dev, VPERF_REQUEST), 0,
			   0, 0, 0, 0, 0);
		dev->perf->generation++;
		dev->perf->vq = NULL;
		dev->perf->ring = 0;
	}
}

void vperf_transport(struct virtio_device *dev, unsigned transport)
{
	if (dev->perf)
		dev->perf->transport = transport;
}

int vperf_mem_read(struct virtio_device *dev, uint64_t logical,
		   uint64_t physical, void *buf, uint32_t len)
{
	struct virtio_mmio_dev *m =
	    container_of(dev, struct virtio_mmio_dev, dev);
	uint64_t start = vperf_now(dev, VPERF_MEMORY);
	int ret;

	ret = m->ops->guest_mem_read(physical, buf, len, m->priv);
	vperf_span(dev, VPERF_DMA_READ, start, logical, physical, len,
		   ret, 0, 0);
	return ret;
}

int vperf_mem_write(struct virtio_device *dev, uint64_t logical,
		    uint64_t physical, void *buf, uint32_t len)
{
	struct virtio_mmio_dev *m =
	    container_of(dev, struct virtio_mmio_dev, dev);
	uint64_t start = vperf_now(dev, VPERF_MEMORY);
	int ret;

	ret = m->ops->guest_mem_write(physical, buf, len, m->priv);
	vperf_span(dev, VPERF_DMA_WRITE, start, logical, physical, len,
		   ret, 0, 0);
	return ret;
}
