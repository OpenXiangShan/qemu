/* SPDX-License-Identifier: GPL-2.0-or-later */
#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "virtio_mmio.h"
#include "virtio_blk.h"
#include "virtio_perf.h"

#define BASE 0x10000000ULL
#define MEM_SIZE 0x20000

struct fixture {
	unsigned char mem[MEM_SIZE];
	uint64_t clock;
	uint64_t fail;
	uint32_t update;
	uint32_t notify;
	uint32_t interrupts;
	int writes;
};

static uint64_t alloc_mem(int n)
{
	return (uintptr_t)calloc(1, n);
}

static void free_mem(uint64_t p, int n)
{
	(void)n;
	free((void *)(uintptr_t)p);
}

static uint64_t clock_ns(void *opaque)
{
	struct fixture *f = opaque;

	return f->clock += 17;
}

static int read_mem(uint64_t addr, void *buf, uint32_t len, void *opaque)
{
	struct fixture *f = opaque;

	f->clock += 997;
	if (addr > MEM_SIZE || len > MEM_SIZE - addr)
		return -EFAULT;
	if (addr == f->fail)
		len /= 2;
	memcpy(buf, f->mem + addr, len);
	return len;
}

static int write_mem(uint64_t addr, void *buf, uint32_t len, void *opaque)
{
	struct fixture *f = opaque;

	f->clock += 1997;
	if (addr > MEM_SIZE || len > MEM_SIZE - addr)
		return -EFAULT;
	memcpy(f->mem + addr, buf, len);
	return len;
}

static int capacity(void *opaque)
{
	(void)opaque;
	return 4096;
}

static int submit(uint64_t sector, void *buf, int len, uint8_t flags,
		  void *opaque)
{
	struct fixture *f = opaque;

	(void)sector;
	f->clock += 4997;
	if (flags == MY_BLK_REQ_READ)
		memset(buf, 0x5a, len);
	else if (flags == MY_BLK_REQ_WRITE)
		f->writes++;
	return 0;
}

static int irq(void *opaque)
{
	((struct fixture *)opaque)->interrupts++;
	return 0;
}

static void reg(virtio_handle_t h, unsigned off, uint32_t val)
{
	int bell;

	assert(!virtio_mmio_write(h, BASE + off, val, 4, &bell));
}

static int csr_value(struct fixture *f, uint32_t addr, uint32_t *value)
{
	uint32_t off = addr - VIRTIO_GBUS_CSR_QUEUE_BASE;

	*value = 0;
	if (addr == VIRTIO_GBUS_CSR_UPDATE_SEQ)
		*value = f->update;
	else if (addr == VIRTIO_GBUS_CSR_STATUS)
		*value = 15;
	else if (addr == VIRTIO_GBUS_CSR_DRIVER_FEATURES_1)
		*value = 1;
	else if (addr == VIRTIO_GBUS_CSR_GUEST_PAGE_SIZE)
		*value = 4096;
	else if (addr >= VIRTIO_GBUS_CSR_QUEUE_BASE &&
		 off < VIRTIO_GBUS_CSR_QUEUE_STRIDE) {
		switch (off) {
		case VIRTIO_GBUS_CSR_QUEUE_NUM:
			*value = 128;
			break;
		case VIRTIO_GBUS_CSR_QUEUE_READY:
			*value = 1;
			break;
		case VIRTIO_GBUS_CSR_QUEUE_DESC_LOW:
			*value = 0x1000;
			break;
		case VIRTIO_GBUS_CSR_QUEUE_AVAIL_LOW:
			*value = 0x2000;
			break;
		case VIRTIO_GBUS_CSR_QUEUE_USED_LOW:
			*value = 0x3000;
			break;
		case VIRTIO_GBUS_CSR_QUEUE_NOTIFY_SEQ:
			*value = f->notify;
			break;
		}
	}
	return 0;
}

static int csr_read(void *opaque, uint32_t addr, uint32_t *value)
{
	struct fixture *f = opaque;

	f->clock += 2997;
	return csr_value(f, addr, value);
}

static int csr_read_buf(void *opaque, uint32_t addr, void *buf, uint32_t size)
{
	struct fixture *f = opaque;
	uint8_t *bytes = buf;
	uint32_t offset;
	uint32_t value;
	unsigned int i;

	assert(addr == 0 && size == 0x200);
	f->clock += 5997;
	for (offset = 0; offset < size; offset += 4) {
		csr_value(f, addr + offset, &value);
		for (i = 0; i < 4; i++) {
			bytes[offset + i] = value >> (8 * i);
		}
	}
	return 0;
}

static int csr_write(void *opaque, uint32_t addr, uint32_t value)
{
	struct fixture *f = opaque;

	f->clock += 3997;
	if (addr == VIRTIO_GBUS_CSR_HOST_IRQ_SET && value)
		f->interrupts++;
	return 0;
}

static void setup(virtio_handle_t h)
{
	reg(h, VMM_VIRTIO_MMIO_STATUS, 0);
	reg(h, VMM_VIRTIO_MMIO_GUEST_FEATURES_SEL, 1);
	reg(h, VMM_VIRTIO_MMIO_GUEST_FEATURES, 1);
	reg(h, VMM_VIRTIO_MMIO_STATUS, 15);
	reg(h, VMM_VIRTIO_MMIO_QUEUE_SEL, 0);
	reg(h, VMM_VIRTIO_MMIO_QUEUE_NUM, 128);
	reg(h, VMM_VIRTIO_MMIO_QUEUE_DESC_LOW, 0x1000);
	reg(h, VMM_VIRTIO_MMIO_QUEUE_AVAIL_LOW, 0x2000);
	reg(h, VMM_VIRTIO_MMIO_QUEUE_USED_LOW, 0x3000);
	reg(h, VMM_VIRTIO_MMIO_QUEUE_READY, 1);
}

static void exercise(const char *out, int gbus, int small)
{
	struct fixture f = {
		.clock = 100000,
		.fail = UINT64_MAX,
		.update = 1,
	};
	struct libvirtio_ops ops = {
		.mm_alloc = alloc_mem,
		.mm_free = free_mem,
		.guest_mem_read = read_mem,
		.guest_mem_write = write_mem,
		.set_irq = irq,
		.blk_ops = {
			.get_blk_capacity = capacity,
			.submit_blk_io = submit,
		},
	};
	const struct virtio_gbus_ops gops = {
		.read = csr_read,
		.write = csr_write,
		.read_buf = csr_read_buf,
	};
	struct virtio_mmio_options opts = { .modern = true };
	virtio_handle_t h =
	    gbus ? virtio_gbus_create_ex(VIRTIO_EMU_NAME_BLK, BASE, 0x1000,
					 &ops, &f, &gops, &f, &opts)
		 : virtio_mmio_create_ex(VIRTIO_EMU_NAME_BLK, BASE, 0x1000,
					 &ops, &f, &opts);
	struct virtio_mmio_dev *m = h;
	struct virtio_queue *q;
	char path[4096];
	struct virtio_perf_config cfg = {
		.level = VPERF_MEMORY,
		.clock_ns = clock_ns,
		.clock_opaque = &f,
		.capacity = small ? 4 : 4096,
	};

	assert(h);
	snprintf(path, sizeof(path), "%s/%s%s.jsonl", out,
		 gbus ? "gbus" : "mmio", small ? "-overflow" : "");
	cfg.path = path;
	assert(!virtio_perf_configure(h, &cfg));
	/* Configuration after create tags GBUS without platform hooks. */
	if (gbus)
		assert(!virtio_gbus_poll(h));
	else
		setup(h);
	/* A head is deliberately reused and the 16-bit indices cross zero. */
	for (unsigned i = 0; i < 8; i++) {
		struct vring_desc *d = (void *)(f.mem + 0x1000);
		struct vring_avail *a = (void *)(f.mem + 0x2000);
		struct vring_used *u = (void *)(f.mem + 0x3000);
		struct virtio_blk_outhdr *hdr = (void *)(f.mem + 0x4000);
		uint16_t seq;

		if (!i) {
			/* vqs follows vdev in the private blk object. */
			q = (void *)((char *)m->dev.emu_data + sizeof(void *));
			q->last_avail_idx = 65534;
			u->idx = 65534;
		}
		d[0] = (struct vring_desc) {
			.addr = 0x4000,
			.len = 16,
			.flags = 1,
			.next = 1,
		};
		d[1] = (struct vring_desc) {
			.addr = 0x5000,
			.len = 512,
			.flags = 1 | ((i & 1) ? 2 : 0),
			.next = 2,
		};
		d[2] = (struct vring_desc) {
			.addr = 0x5200,
			.len = 512,
			.flags = 1 | ((i & 1) ? 2 : 0),
			.next = 3,
		};
		d[3] = (struct vring_desc) {
			.addr = 0x6000,
			.len = 1,
			.flags = 2,
		};
		hdr->type = (i & 1) ? 0 : 1;
		hdr->sector = i * 2;
		f.mem[0x6000] = 0xff;
		seq = (uint16_t)(65534 + i);
		a->ring[seq % 128] = 0;
		a->idx = (uint16_t)(seq + 1);
		if (i == 6)
			f.fail = 0x5000;
		else
			f.fail = UINT64_MAX;
		if (gbus) {
			f.update++;
			f.notify++;
			assert(!virtio_gbus_poll(h));
		} else {
			reg(h, VMM_VIRTIO_MMIO_QUEUE_NOTIFY, 0);
			virtio_process_req(h);
		}
		assert(u->idx == (uint16_t)(seq + 1));
		assert(f.mem[0x6000] == (i == 6 ? 1 : 0));
	}
	if (!gbus)
		setup(h); /* Explicit reset must advance the trace epoch. */
	assert(!virtio_perf_flush(h));
	/* Existing files cannot be silently overwritten. */
	virtio_perf_close(h);
	assert(virtio_perf_configure(h, &cfg) == -EEXIST);
	virtio_mmio_destroy(h);
}

int main(int argc, char **argv)
{
	char temporary[] = "/tmp/virtio-perf-test-XXXXXX";
	const char *out = argc > 1 ? argv[1] : mkdtemp(temporary);

	assert(out);
	exercise(out, 0, 0);
	exercise(out, 1, 0);
	exercise(out, 0, 1);
	printf("VIRTIO_PERF_PASS %s\n", out);
	return 0;
}
