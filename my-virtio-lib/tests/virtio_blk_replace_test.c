/* SPDX-License-Identifier: GPL-2.0-or-later */
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include "virtio_mmio.h"
#include "virtio_blk.h"
#include "virtio_backend.h"

#define BASE 0x10000000ULL
static int fail_flush, flushes, fail_alloc;

int __real_fsync(int fd);
int __wrap_fsync(int fd)
{
	flushes++;
	if (fail_flush) {
		errno = EIO;
		return -1;
	}
	return __real_fsync(fd);
}

struct fixture {
	unsigned char mem[0x10000];
	virtio_handle_t dev;
	virtio_backend_handle_t backend;
	struct virtio_backend_change change;
	int mode, fail_io, reenter;
};

static uint64_t alloc_mem(int len)
{
	if (fail_alloc && !--fail_alloc)
		return 0;
	return (uintptr_t)calloc(1, len);
}

static void free_mem(uint64_t addr, int len)
{
	(void)len;
	free((void *)(uintptr_t)addr);
}

static int read_mem(uint64_t addr, void *buf, uint32_t len, void *priv)
{
	struct fixture *f = priv;
	if (addr > sizeof(f->mem) || len > sizeof(f->mem) - addr)
		return -EFAULT;
	memcpy(buf, f->mem + addr, len);
	return len;
}

static int write_mem(uint64_t addr, void *buf, uint32_t len, void *priv)
{
	struct fixture *f = priv;
	if (addr > sizeof(f->mem) || len > sizeof(f->mem) - addr)
		return -EFAULT;
	memcpy(f->mem + addr, buf, len);
	return len;
}

static int irq(void *priv)
{
	return 0;
}

static int capacity(uint64_t *sectors, void *priv)
{
	struct fixture *f = priv;
	struct virtio_backend_info info;
	int ret = virtio_backend_get_info(f->backend, &info);
	if (!ret)
		*sectors = info.u.blk.capacity;
	return ret;
}

static int replace(const struct virtio_blk_backend_config *cfg,
		    uint64_t *sectors, void *priv)
{
	struct fixture *f = priv;
	/* A reentrant attempt must be refused even before the backend commits. */
	assert(virtio_replace_backend(f->dev, &f->change) == -EBUSY);
	return virtio_backend_blk_replace(f->backend, cfg->image_path, sectors);
}

static int submit(uint64_t sector, void *buf, int len, uint8_t op, void *priv)
{
	struct fixture *f = priv;
	struct virtio_backend_io io = {
		.type = VIRTIO_BACKEND_IO_BLK, .buf = buf, .len = len,
		.u.blk.sector = sector,
	};
	if (f->reenter) {
		assert(virtio_replace_backend(f->dev, &f->change) == -EBUSY);
		assert(virtio_checkpoint_quiesce(f->dev) != 0);
	}
	if (f->fail_io)
		return -EIO;
	io.u.blk.op = op == MY_BLK_REQ_READ ? VIRTIO_BACKEND_BLK_READ :
		op == MY_BLK_REQ_WRITE ? VIRTIO_BACKEND_BLK_WRITE :
		VIRTIO_BACKEND_BLK_FLUSH;
	return op == MY_BLK_REQ_READ ? virtio_backend_read(f->backend, &io) :
		virtio_backend_write(f->backend, &io);
}

static void reg(struct fixture *f, unsigned off, unsigned value)
{
	int bell;
	assert(!virtio_mmio_write(f->dev, BASE + off, value, 4, &bell));
}

static uint64_t device_capacity(struct fixture *f)
{
	uint32_t low, high;
	assert(!virtio_mmio_read(f->dev, BASE + 0x100, &low, 4));
	assert(!virtio_mmio_read(f->dev, BASE + 0x104, &high, 4));
	return low | ((uint64_t)high << 32);
}

static void request(struct fixture *f, unsigned type, uint64_t sector,
		    unsigned status)
{
	struct virtio_blk_outhdr *hdr = (void *)(f->mem + 0x4000);
	unsigned n = type == VMM_VIRTIO_BLK_T_FLUSH ? 2 : 3;
	unsigned used = 1 + (type == VMM_VIRTIO_BLK_T_IN && !status ? 512 : 0);
	reg(f, VMM_VIRTIO_MMIO_STATUS, 0);
	memset(f->mem, 0, 0x4000);
	reg(f, VMM_VIRTIO_MMIO_GUEST_FEATURES_SEL, 1);
	reg(f, VMM_VIRTIO_MMIO_GUEST_FEATURES,
	    f->mode ? 1 | (f->mode == 2 ? 4 : 0) : 0);
	reg(f, VMM_VIRTIO_MMIO_STATUS, 15);
	reg(f, VMM_VIRTIO_MMIO_QUEUE_NUM, 8);
	if (f->mode) {
		reg(f, VMM_VIRTIO_MMIO_QUEUE_DESC_LOW, 0x1000);
		reg(f, VMM_VIRTIO_MMIO_QUEUE_AVAIL_LOW, 0x2000);
		reg(f, VMM_VIRTIO_MMIO_QUEUE_USED_LOW, 0x3000);
		reg(f, VMM_VIRTIO_MMIO_QUEUE_READY, 1);
	} else {
		reg(f, VMM_VIRTIO_MMIO_GUEST_PAGE_SIZE, 4096);
		reg(f, VMM_VIRTIO_MMIO_QUEUE_ALIGN, 4096);
		reg(f, VMM_VIRTIO_MMIO_QUEUE_PFN, 1);
	}
	*hdr = (struct virtio_blk_outhdr){ .type = type, .sector = sector };
	f->mem[0x6000] = 0xff;
	for (unsigned i = 0; i < n; i++) {
		uint64_t addr = i == 0 ? 0x4000 : i == n - 1 ? 0x6000 : 0x5000;
		unsigned len = i == 0 ? sizeof(*hdr) : i == n - 1 ? 1 : 512;
		unsigned flags = i == n - 1 ? 2 : 1;
		if (i == 1 && n == 3 && type == VMM_VIRTIO_BLK_T_IN)
			flags |= 2;
		if (f->mode == 2) {
			struct vring_packed_desc *d = (void *)(f->mem + 0x1000);
			d[i] = (struct vring_packed_desc){
				.addr = addr, .len = len, .id = 0,
				.flags = flags | (1 << VMM_VRING_PACKED_DESC_F_AVAIL),
			};
		} else {
			struct vring_desc *d = (void *)(f->mem + 0x1000);
			d[i] = (struct vring_desc){
				.addr = addr, .len = len, .flags = flags, .next = i + 1,
			};
		}
	}
	if (f->mode != 2) {
		struct vring_avail *a = (void *)(f->mem + (f->mode ? 0x2000 : 0x1080));
		a->ring[0] = 0;
		a->idx = 1;
	}
	reg(f, VMM_VIRTIO_MMIO_QUEUE_NOTIFY, 0);
	virtio_process_req(f->dev);
	assert(f->mem[0x6000] == status);
	if (f->mode == 2) {
		struct vring_packed_desc *d = (void *)(f->mem + 0x1000);
		assert(d[0].flags & (1 << VMM_VRING_PACKED_DESC_F_USED));
		assert(d[0].len == used);
	} else {
		struct vring_used *u = (void *)(f->mem + (f->mode ? 0x3000 : 0x2000));
		assert(u->idx == 1 && u->ring[0].len == used);
	}
}

static void exercise(int mode, const char *a, const char *b, const char *bad)
{
	struct fixture f = { .mode = mode, .change = {
		.type = VIRTIO_BACKEND_CHANGE_BLK, .u.blk.image_path = b,
	} };
	struct virtio_backend_config cfg = { .type = VIRTIO_BACKEND_BLK,
		.u.blk.image_path = a };
	struct libvirtio_ops ops = {
		.mm_alloc = alloc_mem, .mm_free = free_mem,
		.guest_mem_read = read_mem, .guest_mem_write = write_mem,
		.set_irq = irq, .blk_ops = { .get_capacity = capacity,
			.submit_blk_io = submit, .replace_backend = replace },
	};
	struct virtio_mmio_options opts = { .modern = mode != 0, .packed = mode == 2 };
	struct virtio_mmio_dev *m;
	uint64_t sectors;
	f.backend = virtio_backend_create(&cfg);
	assert(f.backend);
	f.dev = virtio_mmio_create_ex(VIRTIO_EMU_NAME_BLK, BASE, 0x1000, &ops, &f, &opts);
	assert(f.dev);
	m = f.dev;
	assert(device_capacity(&f) == 8);
	assert(virtio_replace_backend(NULL, &f.change) == -EINVAL);
	assert(virtio_replace_backend(f.dev, NULL) == -EINVAL);
	assert(virtio_replace_backend((void *)1, &f.change) == -EOPNOTSUPP);
	f.change.u.blk.image_path = NULL;
	assert(virtio_replace_backend(f.dev, &f.change) == -EINVAL);
	f.change.u.blk.image_path = "";
	assert(virtio_replace_backend(f.dev, &f.change) == -EINVAL);
	f.change.u.blk.image_path = b;
	f.change.type = 99;
	assert(virtio_replace_backend(f.dev, &f.change) == -EOPNOTSUPP);
	f.change.type = VIRTIO_BACKEND_CHANGE_BLK;
	ops.blk_ops.replace_backend = NULL;
	assert(virtio_replace_backend(f.dev, &f.change) == -EOPNOTSUPP);
	ops.blk_ops.replace_backend = replace;
	reg(&f, VMM_VIRTIO_MMIO_STATUS, 15);
	assert(virtio_replace_backend(f.dev, &f.change) == -EBUSY);
	reg(&f, VMM_VIRTIO_MMIO_STATUS, 0);
	reg(&f, VMM_VIRTIO_MMIO_QUEUE_NUM, 8);
	assert(virtio_replace_backend(f.dev, &f.change) == -EBUSY);
	reg(&f, VMM_VIRTIO_MMIO_STATUS, 0);
	m->processing_depth++;
	assert(virtio_replace_backend(f.dev, &f.change) == -EBUSY);
	m->processing_depth--;
	assert(!virtio_checkpoint_quiesce(f.dev));
	assert(virtio_replace_backend(f.dev, &f.change) == -EBUSY);
	assert(!virtio_checkpoint_resume(f.dev));
	f.change.u.blk.image_path = bad;
	assert(virtio_replace_backend(f.dev, &f.change) < 0);
	f.change.u.blk.image_path = "/no-such-virtio-blk-image";
	assert(virtio_replace_backend(f.dev, &f.change) == -ENOENT);
	f.change.u.blk.image_path = b;
	fail_flush = 1;
	assert(virtio_replace_backend(f.dev, &f.change) == -EIO);
	assert(device_capacity(&f) == 8);
	fail_flush = 0;
	reg(&f, VMM_VIRTIO_MMIO_STATUS, 1); /* Linux unbind leaves ACKNOWLEDGE. */
	assert(!virtio_replace_backend(f.dev, &f.change));
	assert(device_capacity(&f) == 16);
	/* Replacement leaves the existing checkpoint byte format usable. */
	size_t state_size = virtio_checkpoint_size(f.dev);
	void *state = calloc(1, state_size);
	assert(state && !virtio_checkpoint_quiesce(f.dev));
	assert(!virtio_checkpoint_save(f.dev, state, state_size));
	assert(!virtio_checkpoint_load(f.dev, state, state_size));
	assert(device_capacity(&f) == 16);
	assert(!virtio_checkpoint_resume(f.dev));
	free(state);
	f.reenter = 1;
	memset(f.mem + 0x5000, 0xa5, 512);
	request(&f, VMM_VIRTIO_BLK_T_IN, 0, 0);
	assert(f.mem[0x5000] == 'B');
	f.fail_io = 1;
	memset(f.mem + 0x5000, 0xa5, 512);
	request(&f, VMM_VIRTIO_BLK_T_IN, 0, 1);
	for (unsigned i = 0; i < 512; i++)
		assert(f.mem[0x5000 + i] == 0xa5);
	request(&f, VMM_VIRTIO_BLK_T_OUT, 0, 1);
	request(&f, VMM_VIRTIO_BLK_T_FLUSH, 0, 1);
	f.fail_io = 0;
	for (unsigned i = 1; i <= 2; i++) {
		fail_alloc = i;
		request(&f, VMM_VIRTIO_BLK_T_IN, 0, 1);
	}
	assert(!fail_alloc);
	fail_flush = 1;
	request(&f, VMM_VIRTIO_BLK_T_FLUSH, 0, 1);
	fail_flush = 0;
	int before = flushes;
	request(&f, VMM_VIRTIO_BLK_T_FLUSH, 0, 0);
	assert(flushes == before + 1);
	request(&f, VMM_VIRTIO_BLK_T_OUT, UINT64_MAX, 1);
	request(&f, VMM_VIRTIO_BLK_T_OUT, 16, 1);
	request(&f, VMM_VIRTIO_BLK_T_IN, 0, 0);
	reg(&f, VMM_VIRTIO_MMIO_STATUS, 0);
	assert(!virtio_checkpoint_inflight(f.dev));
	f.change.u.blk.image_path = a;
	assert(!virtio_replace_backend(f.dev, &f.change));
	assert(device_capacity(&f) == 8);
	assert(!capacity(&sectors, &f) && sectors == 8);
	virtio_mmio_destroy(f.dev);
	virtio_backend_destroy(f.backend);
}

int main(void)
{
	char a[] = "/tmp/virtio-replace-a-XXXXXX";
	char b[] = "/tmp/virtio-replace-b-XXXXXX";
	char bad[] = "/tmp/virtio-replace-invalid-XXXXXX";
	int fa = mkstemp(a), fb = mkstemp(b), fc = mkstemp(bad);
	assert(fa >= 0 && fb >= 0 && fc >= 0);
	assert(!ftruncate(fa, 4096) && !ftruncate(fb, 8192));
	assert(write(fa, "A", 1) == 1 && write(fb, "B", 1) == 1);
	assert(write(fc, "x", 1) == 1);
	for (int mode = 0; mode < 3; mode++)
		exercise(mode, a, b, bad);
	/* A sparse image proves the query and protocol do not truncate at int. */
	uint64_t sectors = (uint64_t)INT_MAX + 17;
	assert(!ftruncate(fb, sectors * 512));
	struct fixture f = {0};
	struct virtio_backend_config cfg = { .type = VIRTIO_BACKEND_BLK,
		.u.blk.image_path = b };
	f.backend = virtio_backend_create(&cfg);
	assert(f.backend);
	struct libvirtio_ops ops = { .mm_alloc = alloc_mem, .mm_free = free_mem,
		.blk_ops.get_capacity = capacity };
	f.dev = virtio_mmio_create(VIRTIO_EMU_NAME_BLK, BASE, 0x1000, &ops, &f);
	assert(f.dev && device_capacity(&f) == sectors);
	virtio_mmio_destroy(f.dev);
	virtio_backend_destroy(f.backend);
	close(fa); close(fb); close(fc);
	unlink(a); unlink(b); unlink(bad);
	puts("VIRTIO_BLK_REPLACE_PASS legacy=modern=packed rollback=ioerr=flush=capacity64=pass");
	return 0;
}
