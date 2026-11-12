#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "virtio_mmio.h"
#include "virtio_video_v10_queue.h"
#include "virtio_video_v10_wire.h"
#include "virtio_video.h"
#include "bosc_video_v10_caps.h"

static uint64_t allocate(int length)
{
	return (uintptr_t)calloc(1, length);
}

static void release(uint64_t address, int length)
{
	(void)length;
	free((void *)(uintptr_t)address);
}

#define MEMORY_SIZE 4096U
#define DESC_ADDR 0x100U
#define AVAIL_ADDR 0x400U
#define USED_ADDR 0x500U
#define QUEUE_SIZE 8U

struct test_memory {
	uint8_t bytes[MEMORY_SIZE];
	uint64_t fail_read;
	uint64_t fail_write;
	unsigned int irq_count;
};

static int guest_read(uint64_t address, void *buffer, uint32_t length,
		      void *opaque)
{
	struct test_memory *memory = opaque;

	if (address == memory->fail_read || address > MEMORY_SIZE ||
	    length > MEMORY_SIZE - address)
		return -1;
	memcpy(buffer, memory->bytes + address, length);
	return length;
}

static int guest_write(uint64_t address, void *buffer, uint32_t length,
		       void *opaque)
{
	struct test_memory *memory = opaque;

	if (address == memory->fail_write || address > MEMORY_SIZE ||
	    length > MEMORY_SIZE - address)
		return -1;
	memcpy(memory->bytes + address, buffer, length);
	return length;
}

static int notify(struct virtio_device *dev, uint32_t queue_number)
{
	struct test_memory *memory = dev->vn_data;

	assert(queue_number <= 1);
	memory->irq_count++;
	return 0;
}

static void publish(struct test_memory *memory, unsigned int slot,
		    uint16_t head, struct vring_desc desc)
{
	uint16_t index = slot + 1;

	assert(slot < QUEUE_SIZE && head < QUEUE_SIZE);
	memcpy(memory->bytes + DESC_ADDR + head * sizeof(desc), &desc,
	       sizeof(desc));
	memcpy(memory->bytes + AVAIL_ADDR +
		       offsetof(struct vring_avail, ring[slot]),
	       &head, sizeof(head));
	memcpy(memory->bytes + AVAIL_ADDR + offsetof(struct vring_avail, idx),
	       &index, sizeof(index));
}

static uint16_t used_index(const struct test_memory *memory)
{
	uint16_t index;

	memcpy(&index,
	       memory->bytes + USED_ADDR + offsetof(struct vring_used, idx),
	       sizeof(index));
	return index;
}

static struct vring_used_elem used_element(const struct test_memory *memory,
					   unsigned int slot)
{
	struct vring_used_elem element;

	memcpy(&element,
	       memory->bytes + USED_ADDR +
		       offsetof(struct vring_used, ring[slot]),
	       sizeof(element));
	return element;
}

static int mock_backend_write(const struct virtio_backend_io *io, void *opaque)
{
	(void)io;
	(void)opaque;
	return 0;
}

static int irq(void *opaque)
{
	struct test_memory *memory = opaque;

	memory->irq_count++;
	return 0;
}

static void mmio_write(virtio_handle_t handle, uint32_t offset, uint32_t value)
{
	int doorbell;

	assert(!virtio_mmio_write(handle, offset, value, 4, &doorbell));
}

static void setup_queue(virtio_handle_t handle, uint32_t number, uint32_t desc,
			uint32_t avail, uint32_t used)
{
	mmio_write(handle, VMM_VIRTIO_MMIO_QUEUE_SEL, number);
	mmio_write(handle, VMM_VIRTIO_MMIO_QUEUE_NUM, QUEUE_SIZE);
	mmio_write(handle, VMM_VIRTIO_MMIO_QUEUE_DESC_LOW, desc);
	mmio_write(handle, VMM_VIRTIO_MMIO_QUEUE_AVAIL_LOW, avail);
	mmio_write(handle, VMM_VIRTIO_MMIO_QUEUE_USED_LOW, used);
	mmio_write(handle, VMM_VIRTIO_MMIO_QUEUE_READY, 1);
}

static void test_device(void)
{
	static struct libvirtio_ops ops = {
		.mm_alloc = allocate,
		.mm_free = release,
		.guest_mem_read = guest_read,
		.guest_mem_write = guest_write,
		.set_irq = irq,
		.backend_write = mock_backend_write,
	};
	struct virtio_mmio_options options = { .modern = true };
	struct test_memory memory = {
		.fail_read = UINT64_MAX,
		.fail_write = UINT64_MAX,
	};
	struct vring_desc command = { .addr = 0x800, .len = 20 };
	struct vring_desc event_desc = { .addr = 0xa00,
					 .len = 512,
					 .flags = VMM_VRING_DESC_F_WRITE };
	uint8_t open[20] = { 0, 2, 0, 0, 0, 0, 0, 0, 0, 0,
			     0, 0, 0, 0, 0, 0, 1, 0, 0, 0 };
	uint16_t index = 1, event_used = 0;
	uint32_t value;
	virtio_handle_t handle = virtio_mmio_create_ex(
		VIRTIO_EMU_NAME_VIDEO, 0, 0x1000, &ops, &memory, &options);

	assert(handle);
	assert(!virtio_mmio_read(handle, VMM_VIRTIO_MMIO_DEVICE_ID, &value,
				 4) &&
	       value == 50);
	assert(!virtio_mmio_read(handle, VMM_VIRTIO_MMIO_VERSION, &value, 4) &&
	       value == 2);
	assert(!virtio_mmio_read(handle, 0x100, &value, 4) && value == 1);
	assert(!virtio_mmio_read(handle, 0x104, &value, 4) &&
	       value == BOSC_VIDEO_V10_CAPS_LENGTH);
	setup_queue(handle, 0, DESC_ADDR, AVAIL_ADDR, USED_ADDR);
	setup_queue(handle, 1, 0x600, 0x700, 0x780);
	mmio_write(handle, VMM_VIRTIO_MMIO_STATUS, 15);
	memcpy(memory.bytes + 0x600, &event_desc, sizeof(event_desc));
	memcpy(memory.bytes + 0x702, &index, sizeof(index));
	memcpy(memory.bytes + command.addr, open, sizeof(open));
	publish(&memory, 0, 0, command);
	memory.fail_write = USED_ADDR + offsetof(struct vring_used, idx);
	virtio_process_req(handle);
	assert(!used_index(&memory));
	virtio_process_req(handle);
	virtio_process_req(handle);
	memcpy(&event_used, memory.bytes + 0x782, sizeof(event_used));
	assert(event_used == 1 && !memory.bytes[0xa0c] && !used_index(&memory));
	memory.fail_write = UINT64_MAX;
	virtio_process_req(handle);
	assert(used_index(&memory) == 1);
	memcpy(&event_used, memory.bytes + 0x782, sizeof(event_used));
	assert(event_used == 1);
	index = 2;
	memcpy(memory.bytes + 0x702, &index, sizeof(index));
	open[12] = 1;
	memcpy(memory.bytes + command.addr, open, sizeof(open));
	publish(&memory, 1, 0, command);
	virtio_process_req(handle);
	assert(used_index(&memory) == 2 &&
	       memory.bytes[0xa0c] == VIRTIO_VIDEO_EVENT_FLAG_ERROR);
	mmio_write(handle, VMM_VIRTIO_MMIO_STATUS, 0);
	assert(!virtio_mmio_read(handle, VMM_VIRTIO_MMIO_STATUS, &value, 4) &&
	       !value);
	virtio_mmio_destroy(handle);
	puts("VIDEO_V10_MMIO_PASS id=features=config=open=used_dma_retry=single_dispatch=reset=pass");
}

static void test_query_caps(void)
{
	static struct libvirtio_ops ops = {
		.guest_mem_read = guest_read,
		.guest_mem_write = guest_write,
	};
	static struct virtio_notify notification = { .notify = notify };
	struct test_memory memory = {
		.fail_read = UINT64_MAX,
		.fail_write = UINT64_MAX,
	};
	struct virtio_mmio_dev device = { .ops = &ops, .priv = &memory };
	struct virtio_queue queue = {
		.layout = VIRTIO_QUEUE_LAYOUT_SPLIT,
		.desc_count = QUEUE_SIZE,
		.vring = { .num = QUEUE_SIZE,
			   .desc_pa = DESC_ADDR,
			   .avail_pa = AVAIL_ADDR,
			   .used_pa = USED_ADDR },
		.vdev = &device.dev,
	};
	struct vring_desc command = { .addr = 0x800,
				      .len = 4,
				      .flags = VMM_VRING_DESC_F_NEXT,
				      .next = 1 };
	struct vring_desc response = { .addr = 0x900,
				       .len = 8,
				       .flags = VMM_VRING_DESC_F_NEXT |
						VMM_VRING_DESC_F_WRITE,
				       .next = 2 };
	struct vring_desc response_tail = { .addr = 0x910,
					    .len = 8,
					    .flags = VMM_VRING_DESC_F_WRITE };
	uint8_t caps[16] = { 0, 0, 0, 0, 0, 0, 0, 0, 4, 3, 2, 1 };
	uint8_t query[4] = { 0, 1, 0, 0 };
	struct vring_used_elem used;

	device.dev.vn = &notification;
	device.dev.vn_data = &memory;
	memcpy(memory.bytes + command.addr, query, sizeof(query));
	publish(&memory, 0, 0, command);
	memcpy(memory.bytes + DESC_ADDR + sizeof(response), &response,
	       sizeof(response));
	memcpy(memory.bytes + DESC_ADDR + 2 * sizeof(response_tail),
	       &response_tail, sizeof(response_tail));
	assert(!virtio_video_v10_query_caps_step(&device.dev, &queue, 0, caps,
						 sizeof(caps)));
	used = used_element(&memory, 0);
	assert(used_index(&memory) == 1 && used.id == 0 &&
	       used.len == sizeof(caps));
	assert(!memcmp(memory.bytes + response.addr, caps, response.len));
	assert(!memcmp(memory.bytes + response_tail.addr, caps + response.len,
		       response_tail.len));
	assert(memory.irq_count == 1);
	assert(virtio_video_v10_query_caps_step(&device.dev, &queue, 0, caps,
						sizeof(caps)) == -EAGAIN);
	response.len = 4;
	response_tail.len = 4;
	memcpy(memory.bytes + DESC_ADDR + sizeof(response), &response,
	       sizeof(response));
	memcpy(memory.bytes + DESC_ADDR + 2 * sizeof(response_tail),
	       &response_tail, sizeof(response_tail));
	publish(&memory, 1, 0, command);
	assert(!virtio_video_v10_query_caps_step(&device.dev, &queue, 0, caps,
						 sizeof(caps)));
	used = used_element(&memory, 1);
	assert(used.len == 8 && used_index(&memory) == 2 &&
	       memory.bytes[response.addr] == 1 &&
	       memory.bytes[response.addr + 1] == 0 &&
	       memory.bytes[response_tail.addr] == 0);
	query[0] = 0;
	query[1] = 2;
	memcpy(memory.bytes + command.addr, query, sizeof(query));
	publish(&memory, 2, 0, command);
	assert(virtio_video_v10_query_caps_step(&device.dev, &queue, 0, caps,
						sizeof(caps)) == -EOPNOTSUPP);
	assert(queue.last_avail_idx == 2 && used_index(&memory) == 2);
	query[1] = 1;
	memcpy(memory.bytes + command.addr, query, sizeof(query));
	memory.fail_read = DESC_ADDR;
	assert(virtio_video_v10_query_caps_step(&device.dev, &queue, 0, caps,
						sizeof(caps)) == -EAGAIN);
	assert(queue.last_avail_idx == 2 && used_index(&memory) == 2);
	memory.fail_read = command.addr;
	assert(virtio_video_v10_query_caps_step(&device.dev, &queue, 0, caps,
						sizeof(caps)) == -EAGAIN);
	assert(queue.last_avail_idx == 2 && used_index(&memory) == 2);
	memory.fail_read = UINT64_MAX;
	response.len = sizeof(caps);
	response.flags = 0;
	memcpy(memory.bytes + DESC_ADDR + sizeof(response), &response,
	       sizeof(response));
	assert(virtio_video_v10_query_caps_step(&device.dev, &queue, 0, caps,
						sizeof(caps)) == -EBADMSG);
	used = used_element(&memory, 2);
	assert(used.len == 0 && used_index(&memory) == 3);
	my_virtio_queue_reset(&queue);
	assert(virtio_video_v10_query_caps_step(&device.dev, &queue, 0, caps,
						sizeof(caps)) == -EINVAL);
	puts("VIDEO_V10_QUERY_CAPS_PASS full=short=retry=unsupported=bad_chain=reset=pass");
}

int main(void)
{
	static struct libvirtio_ops ops = {
		.guest_mem_read = guest_read,
		.guest_mem_write = guest_write,
	};
	static struct virtio_notify notification = { .notify = notify };
	struct test_memory memory = {
		.fail_read = UINT64_MAX,
		.fail_write = UINT64_MAX,
	};
	struct virtio_mmio_dev device = { .ops = &ops, .priv = &memory };
	struct virtio_queue queue = {
		.layout = VIRTIO_QUEUE_LAYOUT_SPLIT,
		.desc_count = QUEUE_SIZE,
		.vring = { .num = QUEUE_SIZE,
			   .desc_pa = DESC_ADDR,
			   .avail_pa = AVAIL_ADDR,
			   .used_pa = USED_ADDR },
		.vdev = &device.dev,
	};
	uint8_t event[sizeof(struct virtio_video_v10_resource_event)];
	struct vring_desc desc = { .addr = 0x800,
				   .len = sizeof(event),
				   .flags = VMM_VRING_DESC_F_WRITE };
	struct vring_used_elem used;

	device.dev.vn = &notification;
	device.dev.vn_data = &memory;
	assert(virtio_video_v10_pack_resource_event(
		       event, sizeof(event), 0, 0, 0, 1,
		       VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME, 1234,
		       256) == (int)sizeof(event));
	assert(virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					    sizeof(event)) == -EAGAIN);
	publish(&memory, 0, 0, desc);
	assert(!virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					     sizeof(event)));
	assert(queue.last_avail_idx == 1 && used_index(&memory) == 1);
	used = used_element(&memory, 0);
	assert(used.id == 0 && used.len == sizeof(event));
	assert(!memcmp(memory.bytes + 0x800, event, sizeof(event)));
	assert(memory.irq_count == 1);
	assert(virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					    sizeof(event)) == -EAGAIN);
	desc.addr = 0x900;
	desc.flags = 0;
	publish(&memory, 1, 1, desc);
	assert(virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					    sizeof(event)) == -EAGAIN);
	used = used_element(&memory, 1);
	assert(used.id == 1 && used.len == 0 && used_index(&memory) == 2);
	desc.addr = 0xa00;
	desc.flags = VMM_VRING_DESC_F_WRITE;
	desc.len = 8;
	publish(&memory, 2, 2, desc);
	assert(virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					    sizeof(event)) == -EAGAIN);
	used = used_element(&memory, 2);
	assert(used.id == 2 && used.len == 0 && used_index(&memory) == 3);
	desc.addr = 0xb00;
	desc.len = sizeof(event);
	publish(&memory, 3, 3, desc);
	memory.fail_write = desc.addr;
	assert(virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					    sizeof(event)) == -EAGAIN);
	assert(used_index(&memory) == 4 && !used_element(&memory, 3).len);
	memory.fail_write = UINT64_MAX;
	desc.addr = 0xc00;
	publish(&memory, 4, 4, desc);
	assert(!virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					     sizeof(event)));
	assert(used_index(&memory) == 5 &&
	       !memcmp(memory.bytes + 0xc00, event, sizeof(event)));
	desc.addr = 0xd00;
	publish(&memory, 5, 5, desc);
	memory.fail_write = USED_ADDR + offsetof(struct vring_used, idx);
	assert(virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					    sizeof(event)) == -EAGAIN);
	assert(queue.last_avail_idx == 5 && used_index(&memory) == 5);
	memory.fail_write = UINT64_MAX;
	assert(!virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					     sizeof(event)));
	assert(queue.last_avail_idx == 6 && used_index(&memory) == 6);
	desc.addr = 0xe00;
	desc.flags |= VMM_VRING_DESC_F_NEXT;
	desc.next = 6;
	publish(&memory, 6, 6, desc);
	assert(virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					    sizeof(event)) == -EAGAIN);
	used = used_element(&memory, 6);
	assert(used.id == 6 && !used.len && used_index(&memory) == 7);
	my_virtio_queue_reset(&queue);
	assert(virtio_video_v10_eventq_send(&device.dev, &queue, 1, event,
					    sizeof(event)) == -EINVAL);
	test_query_caps();
	test_device();
	puts("VIDEO_V10_EVENTQ_PASS starvation=bad_desc=dma_retry=used_retry=irq=reset=pass");
	return 0;
}
