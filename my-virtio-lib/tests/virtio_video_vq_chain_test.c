#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "virtio_mmio.h"

#define TEST_MEMORY_SIZE 4096U
#define TEST_DESC_ADDR 0x100U
#define TEST_AVAIL_ADDR 0x400U
#define TEST_USED_ADDR 0x500U
#define TEST_QUEUE_SIZE 8U

struct test_memory {
	uint8_t bytes[TEST_MEMORY_SIZE];
	uint64_t fail_read;
};

static int guest_read(uint64_t address, void *buffer, uint32_t length,
		      void *opaque)
{
	struct test_memory *memory = opaque;

	if (address == memory->fail_read || address > TEST_MEMORY_SIZE ||
	    length > TEST_MEMORY_SIZE - address)
		return -1;
	memcpy(buffer, memory->bytes + address, length);
	return length;
}

static int guest_write(uint64_t address, void *buffer, uint32_t length,
		       void *opaque)
{
	struct test_memory *memory = opaque;

	if (address > TEST_MEMORY_SIZE || length > TEST_MEMORY_SIZE - address)
		return -1;
	memcpy(memory->bytes + address, buffer, length);
	return length;
}

static void store_desc(struct test_memory *memory, unsigned int index,
		       uint64_t address, uint32_t length, uint16_t flags,
		       uint16_t next)
{
	struct vring_desc desc = {
		.addr = address,
		.len = length,
		.flags = flags,
		.next = next,
	};

	assert(index < TEST_QUEUE_SIZE);
	memcpy(memory->bytes + TEST_DESC_ADDR + index * sizeof(desc), &desc,
	       sizeof(desc));
}

int main(void)
{
	static struct libvirtio_ops ops = {
		.guest_mem_read = guest_read,
		.guest_mem_write = guest_write,
	};
	struct test_memory memory = { .fail_read = UINT64_MAX };
	struct virtio_mmio_dev device = { .ops = &ops, .priv = &memory };
	struct virtio_queue queue = {
		.layout = VIRTIO_QUEUE_LAYOUT_SPLIT,
		.desc_count = TEST_QUEUE_SIZE,
		.vring = { .num = TEST_QUEUE_SIZE,
			   .desc_pa = TEST_DESC_ADDR,
			   .avail_pa = TEST_AVAIL_ADDR,
			   .used_pa = TEST_USED_ADDR },
		.vdev = &device.dev,
	};
	struct virtio_iovec iov[TEST_QUEUE_SIZE];
	uint32_t count, total;
	uint16_t head;
	uint16_t available_head = 0;
	unsigned int index;

	store_desc(&memory, 0, 0x800, 16, 0, 0);
	assert(!virtio_queue_get_head_iovec(&queue, 0, iov, &count, &total,
					    &head));
	assert(count == 1 && total == 16 && head == 0 && iov[0].addr == 0x800);
	store_desc(&memory, 0, 0x800, 16, VMM_VRING_DESC_F_NEXT, 1);
	store_desc(&memory, 1, 0x810, 16, VMM_VRING_DESC_F_NEXT, 0);
	assert(virtio_queue_get_head_iovec(&queue, 0, iov, &count, &total,
					   &head) == VIRTIO_EOVERFLOW);
	assert(!count && !total);
	store_desc(&memory, 1, 0x810, 16, 0, 0);
	assert(!virtio_queue_get_head_iovec(&queue, 0, iov, &count, &total,
					    &head));
	assert(count == 2 && total == 32);
	store_desc(&memory, 0, 0x800, 16, VMM_VRING_DESC_F_NEXT, 9);
	assert(virtio_queue_get_head_iovec(&queue, 0, iov, &count, &total,
					   &head) == VIRTIO_EOVERFLOW);
	store_desc(&memory, 0, 0x800, 16, VMM_VRING_DESC_F_INDIRECT, 0);
	assert(virtio_queue_get_head_iovec(&queue, 0, iov, &count, &total,
					   &head) == VIRTIO_ENOTSUPP);
	store_desc(&memory, 0, 0x800, UINT32_MAX, VMM_VRING_DESC_F_NEXT, 1);
	store_desc(&memory, 1, 0x810, 1, 0, 0);
	assert(virtio_queue_get_head_iovec(&queue, 0, iov, &count, &total,
					   &head) == VIRTIO_EOVERFLOW);
	for (index = 0; index < TEST_QUEUE_SIZE; index++)
		store_desc(&memory, index, 0x800 + index * 16, 16,
			   index + 1 < TEST_QUEUE_SIZE ? VMM_VRING_DESC_F_NEXT :
							 0,
			   index + 1);
	assert(!virtio_queue_get_head_iovec(&queue, 0, iov, &count, &total,
					    &head));
	assert(count == TEST_QUEUE_SIZE && total == TEST_QUEUE_SIZE * 16);
	memory.fail_read = TEST_DESC_ADDR + sizeof(struct vring_desc);
	assert(virtio_queue_get_head_iovec(&queue, 0, iov, &count, &total,
					   &head));
	assert(!count && !total);
	assert(virtio_queue_get_head_iovec(&queue, TEST_QUEUE_SIZE, iov, &count,
					   &total, &head) == VIRTIO_EINVALID);
	memory.fail_read = UINT64_MAX;
	store_desc(&memory, 0, 0x800, 16, 0, 0);
	memcpy(memory.bytes + TEST_AVAIL_ADDR +
		       offsetof(struct vring_avail, ring[0]),
	       &available_head, sizeof(available_head));
	queue.last_avail_idx = 0;
	memory.fail_read =
		TEST_AVAIL_ADDR + offsetof(struct vring_avail, ring[0]);
	assert(virtio_queue_get_iovec(&queue, iov, &count, &total, &head) ==
	       VIRTIO_EIO);
	assert(!queue.last_avail_idx && !count && !total);
	memory.fail_read = UINT64_MAX;
	assert(!virtio_queue_get_iovec(&queue, iov, &count, &total, &head));
	assert(queue.last_avail_idx == 1 && count == 1 && total == 16);
	available_head = TEST_QUEUE_SIZE;
	memcpy(memory.bytes + TEST_AVAIL_ADDR +
		       offsetof(struct vring_avail, ring[0]),
	       &available_head, sizeof(available_head));
	queue.last_avail_idx = 0;
	assert(virtio_queue_pop_checked(&queue, &head) == VIRTIO_EINVALID);
	assert(queue.last_avail_idx == 1);
	puts("VIDEO_VQ_CHAIN_PASS loop=range=indirect=overflow=dma_error=pop_retry=pass");
	return 0;
}
