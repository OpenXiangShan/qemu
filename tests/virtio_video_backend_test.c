#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "virtio_backend.h"
#include "virtio_mmio.h"
#include "virtio_video_backend.h"
#include "virtio_video_v10_wire.h"
#include "bosc_video_codec.h"
#include "video_abc_image.h"

#define SLOT (2U * 1024U * 1024U)
#define RAW 0x20000U
#define MEMORY (RAW + 6U * SLOT)
#define QSIZE 128U
#define EVENT 0x8000U

struct fixture {
	uint8_t *memory;
	virtio_handle_t device;
	virtio_backend_handle_t group, backend;
	pthread_t device_thread;
	unsigned notifications, reads, writes, events;
	uint16_t commands, event_avail, event_used;
	uint8_t last[1024];
	struct virtio_video_request submitted;
	bool reject;
};

static uint32_t get32(const uint8_t *p)
{
	return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 |
	       (uint32_t)p[3] << 24;
}

static void put32(uint8_t *p, uint32_t value)
{
	p[0] = value;
	p[1] = value >> 8;
	p[2] = value >> 16;
	p[3] = value >> 24;
}

static void put16(struct fixture *f, size_t offset, uint16_t value)
{
	memcpy(f->memory + offset, &value, sizeof(value));
}

static uint16_t get16(struct fixture *f, size_t offset)
{
	uint16_t value;

	memcpy(&value, f->memory + offset, sizeof(value));
	return value;
}

static uint64_t allocate(int size)
{
	return (uintptr_t)calloc(1, size);
}

static void release(uint64_t p, int size)
{
	(void)size;
	free((void *)(uintptr_t)p);
}

static int guest_read(uint64_t address, void *data, uint32_t size, void *opaque)
{
	struct fixture *f = opaque;

	assert(pthread_equal(pthread_self(), f->device_thread));
	assert(address <= MEMORY && size <= MEMORY - address);
	memcpy(data, f->memory + address, size);
	f->reads++;
	return size;
}

static int guest_write(uint64_t address, void *data, uint32_t size,
		       void *opaque)
{
	struct fixture *f = opaque;

	assert(pthread_equal(pthread_self(), f->device_thread));
	assert(address <= MEMORY && size <= MEMORY - address);
	memcpy(f->memory + address, data, size);
	f->writes++;
	return size;
}

static int backend_write(const struct virtio_backend_io *io, void *opaque)
{
	struct fixture *f = opaque;
	const struct virtio_video_request *r = io->buf;

	if (io->type == VIRTIO_BACKEND_IO_REQUEST && r->type == VIDEO_SUBMIT) {
		f->submitted = *r;
		if (f->reject)
			return -EAGAIN;
	}
	return virtio_backend_write(f->backend, io);
}

static void notify(void *opaque, virtio_backend_handle_t handle,
		   unsigned events)
{
	struct fixture *f = opaque;

	(void)handle;
	assert(events & VIRTIO_BACKEND_EVENT_READABLE);
	__atomic_add_fetch(&f->notifications, 1, __ATOMIC_RELAXED);
}

static void mmio(struct fixture *f, unsigned address, uint32_t value)
{
	int doorbell;

	assert(!virtio_mmio_write(f->device, address, value, 4, &doorbell));
}

static void setup_queue(struct fixture *f, unsigned q, unsigned desc,
			unsigned avail, unsigned used)
{
	mmio(f, VMM_VIRTIO_MMIO_QUEUE_SEL, q);
	mmio(f, VMM_VIRTIO_MMIO_QUEUE_NUM, QSIZE);
	mmio(f, VMM_VIRTIO_MMIO_QUEUE_DESC_LOW, desc);
	mmio(f, VMM_VIRTIO_MMIO_QUEUE_AVAIL_LOW, avail);
	mmio(f, VMM_VIRTIO_MMIO_QUEUE_USED_LOW, used);
	mmio(f, VMM_VIRTIO_MMIO_QUEUE_READY, 1);
}

static void post_event(struct fixture *f)
{
	struct vring_desc desc = {
		.addr = EVENT,
		.len = sizeof(f->last),
		.flags = VMM_VRING_DESC_F_WRITE,
	};

	assert(f->event_avail == f->event_used);
	memcpy(f->memory + 0x2000, &desc, sizeof(desc));
	put16(f, 0x3004 + 2 * (f->event_avail % QSIZE), 0);
	put16(f, 0x3002, ++f->event_avail);
}

static int take_event(struct fixture *f)
{
	if (get16(f, 0x4002) == f->event_used)
		return 0;
	assert(get16(f, 0x4002) == (uint16_t)(f->event_used + 1));
	memcpy(f->last, f->memory + EVENT, sizeof(f->last));
	f->event_used++;
	f->events++;
	return 1;
}

static struct virtio_backend_io wait_record(struct fixture *f)
{
	struct virtio_backend_io io;
	unsigned i;

	for (i = 0; i < 2000; i++) {
		if (!virtio_backend_read(f->backend, &io))
			return io;
		usleep(1000);
	}
	assert(!"backend completion timed out");
	return (struct virtio_backend_io){ 0 };
}

static void pump(struct fixture *f)
{
	struct virtio_backend_io io;

	while (!virtio_backend_read(f->backend, &io)) {
		assert(virtio_receive(f->device, io.buf, io.len) ==
		       (int)io.len);
		assert(!virtio_backend_read_done(f->backend, io.token, 1));
	}
	virtio_process_req(f->device);
}

static void wait_event(struct fixture *f, uint32_t cookie)
{
	unsigned i;

	for (i = 0; i < 2000; i++) {
		pump(f);
		if (take_event(f)) {
			assert(get32(f->last + 8) == cookie);
			assert(!get32(f->last + 12));
			return;
		}
		usleep(1000);
	}
	assert(!"protocol completion timed out");
}

static void header(uint8_t *b, unsigned type, unsigned queue, unsigned cookie)
{
	memset(b, 0, 1024);
	put32(b, type);
	put32(b + 8, queue);
	put32(b + 12, cookie);
}

static void command(struct fixture *f, const uint8_t *b, unsigned size)
{
	struct vring_desc desc = { .addr = 0x6000, .len = size };

	memcpy(f->memory + desc.addr, b, size);
	memcpy(f->memory + 0x100, &desc, sizeof(desc));
	put16(f, 0x1004 + 2 * (f->commands % QSIZE), 0);
	put16(f, 0x1002, ++f->commands);
	virtio_process_req(f->device);
	assert(get16(f, 0x1802) == f->commands);
}

static void setup_protocol(struct fixture *f, unsigned width, unsigned height)
{
	static struct libvirtio_ops ops = {
		.mm_alloc = allocate,
		.mm_free = release,
		.guest_mem_read = guest_read,
		.guest_mem_write = guest_write,
		.backend_write = backend_write,
	};
	struct virtio_mmio_options options = { .modern = true };
	uint8_t b[1024];
	unsigned i;

	memset(f->memory, 0, RAW);
	f->commands = f->event_avail = f->event_used = 0;
	f->device = virtio_mmio_create_ex(VIRTIO_EMU_NAME_VIDEO, 0, 0x1000,
					  &ops, f, &options);
	assert(f->device);
	setup_queue(f, 0, 0x100, 0x1000, 0x1800);
	setup_queue(f, 1, 0x2000, 0x3000, 0x4000);
	mmio(f, VMM_VIRTIO_MMIO_STATUS, 15);
	post_event(f);
	header(b, VIRTIO_VIDEO_CMD_STREAM_OPEN, 0, 0);
	put32(b + 16, 1);
	command(f, b, 20);
	wait_event(f, 0);
	post_event(f);
	header(b, VIRTIO_VIDEO_CMD_STREAM_SET_PARAMS, 0, 1);
	put32(b + 16, VIRTIO_VIDEO_TLV_RAW_SET);
	put32(b + 20, 44);
	put32(b + 24, VIRTIO_VIDEO_TLV_RAW_FORMAT);
	put32(b + 28, 36);
	put32(b + 32, 1);
	put32(b + 36, 0x3231564eU);
	put32(b + 48, width);
	put32(b + 52, height);
	put32(b + 56, 1);
	put32(b + 60, 1);
	put32(b + 64, 1);
	command(f, b, 68);
	wait_event(f, 1);
	for (i = 0; i < 6; i++) {
		post_event(f);
		header(b, VIRTIO_VIDEO_CMD_STREAM_SET_PARAMS, 0, 2 + i);
		put32(b + 16, i < 3 ? VIRTIO_VIDEO_TLV_RAW_SET :
				      VIRTIO_VIDEO_TLV_CODED_SET);
		put32(b + 20, 64);
		put32(b + 24, VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES);
		put32(b + 28, 56);
		put32(b + 32, i % 3);
		put32(b + 40, 1);
		put32(b + 72, RAW + i * SLOT);
		put32(b + 80, SLOT);
		command(f, b, 88);
		wait_event(f, 2 + i);
	}
}

static void initialize(struct fixture *f, unsigned width, unsigned height)
{
	static const struct virtio_backend_callbacks cb = { .event = notify };
	struct virtio_backend_config config = {
		.type = VIRTIO_BACKEND_VIDEO_GROUP
	};
	struct virtio_backend_io runtime = {
		.type = VIRTIO_BACKEND_IO_RUNTIME,
		.u.runtime.running = 1,
	};

	memset(f, 0, sizeof(*f));
	f->device_thread = pthread_self();
	f->memory = calloc(1, MEMORY);
	f->group = virtio_backend_create(&config);
	assert(f->memory && f->group);
	config = (struct virtio_backend_config){
		.type = VIRTIO_BACKEND_VIDEO,
		.callbacks = &cb,
		.callback_opaque = f,
		.u.video = { .group = f->group,
			     .role = VIRTIO_BACKEND_VIDEO_ENCODER },
	};
	f->backend = virtio_backend_create(&config);
	assert(f->backend && !virtio_backend_create(&config));
	assert(!virtio_backend_write(f->backend, &runtime));
	setup_protocol(f, width, height);
}

static void queue_buffer(struct fixture *f, unsigned output, unsigned index,
			 unsigned cookie, unsigned width, unsigned height)
{
	uint8_t b[1024];

	header(b, VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE, output ? 2 : 1,
	       cookie);
	put32(b + 16, index);
	put32(b + 24, cookie * 33333);
	if (!output) {
		put32(b + 36, width * height);
		put32(b + 64, width * height);
		put32(b + 68, width * height / 2);
	}
	command(f, b, 96);
}

static void destroy(struct fixture *f)
{
	virtio_mmio_destroy(f->device);
	/* Owner-first destruction is supported while endpoints retain the group. */
	virtio_backend_destroy(f->group);
	virtio_backend_destroy(f->backend);
	free(f->memory);
}

static void test_pixels(unsigned width, unsigned height)
{
	struct fixture f;
	BoscVideoCodec *decoder = bosc_video_codec_new(width, height, false);
	unsigned frame;
	size_t raw = (size_t)width * height * 3 / 2;

	initialize(&f, width, height);
	assert(decoder);
	for (frame = 0; frame < 64; frame++) {
		BoscVideoImage image;
		struct abc_identity identity = { .session = 130,
						 .frame = frame };
		struct abc_quality quality;
		struct virtio_backend_io io, again;
		struct virtio_video_backend_completion saved;
		unsigned writes;
		unsigned index = frame % 3;
		unsigned a = 100 + 2 * frame, b = a + 1;

		assert(!bosc_video_source_nv12(f.memory + RAW + index * SLOT,
					       raw, width, height, 130, frame));
		queue_buffer(&f, 0, index, a, width, height);
		io = wait_record(&f);
		assert(!virtio_backend_read(f.backend, &again) &&
		       again.token == io.token);
		assert(virtio_backend_read_done(f.backend, io.token + 999, 1) ==
		       -ESTALE);
		assert(!virtio_backend_read_done(f.backend, io.token, 0));
		saved = *(struct virtio_video_backend_completion *)io.buf;
		assert(saved.resource_token == f.submitted.buffer.token);
		/* No posted eventq buffer: read_done must not return A to the guest. */
		assert(virtio_receive(f.device, io.buf, io.len) == (int)io.len);
		assert(!virtio_backend_read_done(f.backend, io.token, 1));
		writes = f.writes;
		virtio_process_req(f.device);
		assert(!take_event(&f) && f.writes == writes);
		/* Duplicate and old-generation callbacks are consumed without events. */
		assert(virtio_receive(f.device, &saved, sizeof(saved)) ==
		       sizeof(saved));
		saved.generation--;
		assert(virtio_receive(f.device, &saved, sizeof(saved)) ==
		       sizeof(saved));
		post_event(&f);
		wait_event(&f, a);
		/* A is independently returned before any B submission. */
		memset(f.memory + RAW + index * SLOT, 0xa5, raw);
		queue_buffer(&f, 1, index, b, width, height);
		io = wait_record(&f);
		assert(virtio_receive(f.device, io.buf, io.len) == (int)io.len);
		assert(!virtio_backend_read_done(f.backend, io.token, 1));
		virtio_process_req(f.device);
		writes = f.writes;
		virtio_process_req(f.device);
		assert(!take_event(&f) && f.writes == writes);
		post_event(&f);
		wait_event(&f, b);
		assert(get32(f.last + 64) > 3 && get32(f.last + 64) < raw);
		assert(!bosc_video_decode(
			decoder, f.memory + RAW + (3 + index) * SLOT,
			get32(f.last + 64), b * 33333, &image));
		assert(!abc_validate_nv12(image.data, image.size, width, height,
					  identity, &quality));
		assert(quality.psnr[0] >= 35 && quality.psnr[1] >= 35 &&
		       quality.psnr[2] >= 35);
		free(image.data);
	}
	assert(__atomic_load_n(&f.notifications, __ATOMIC_RELAXED));
	destroy(&f);
	bosc_video_codec_free(decoder);
	printf("VIDEO_DUAL_HANDLE_PASS width=%u height=%u frames=64 ack=retry=starve=duplicate=early_a=pass\n",
	       width, height);
}

static void test_cancel_reset(void)
{
	struct fixture f;
	struct virtio_video_backend_completion late;
	struct virtio_backend_io io;
	unsigned i;

	initialize(&f, 320, 240);
	memset(f.memory + RAW, 0x80, SLOT);
	queue_buffer(&f, 0, 0, 100, 320, 240);
	io = wait_record(&f);
	late = *(struct virtio_video_backend_completion *)io.buf;
	/* Keep an unacknowledged record over transport reset. */
	mmio(&f, VMM_VIRTIO_MMIO_STATUS, 0);
	assert(virtio_backend_read_done(f.backend, io.token, 1) == -ESTALE);
	assert(virtio_receive(f.device, &late, sizeof(late)) == sizeof(late));
	destroy(&f);
	for (i = 0; i < 12; i++) {
		initialize(&f, 320, 240);
		memset(f.memory + RAW, 0x80, SLOT);
		queue_buffer(&f, 0, 0, 100, 320, 240);
		queue_buffer(&f, 0, 1, 101, 320, 240);
		queue_buffer(&f, 0, 2, 102, 320, 240);
		/* Stops with A and B still owned by workers, including active encode. */
		queue_buffer(&f, 1, 0, 103, 320, 240);
		destroy(&f);
	}
	puts("VIDEO_DUAL_LIFETIME_PASS unacked_reset=late=active_destroy=owner_first=pass");
}

static int request(virtio_backend_handle_t backend,
		   struct virtio_video_request *r)
{
	struct virtio_backend_io io = {
		.type = VIRTIO_BACKEND_IO_REQUEST,
		.buf = r,
		.len = sizeof(*r),
	};

	r->magic = VIRTIO_VIDEO_MESSAGE_MAGIC;
	return virtio_backend_write(backend, &io);
}

static void test_backend_ownership(void)
{
	struct virtio_backend_config config = {
		.type = VIRTIO_BACKEND_VIDEO_GROUP
	};
	virtio_backend_handle_t group = virtio_backend_create(&config);
	virtio_backend_handle_t backend;
	struct virtio_video_request r = {
		.type = VIDEO_CONFIGURE,
		.generation = 1000,
		.input = { .width = 320,
			   .height = 240,
			   .format = VIRTIO_VIDEO_PIX_NV12,
			   .sizeimage = 320 * 240 * 3 / 2 },
		.output = { .width = 320,
			    .height = 240,
			    .format = VIRTIO_VIDEO_PIX_VP8,
			    .sizeimage = SLOT },
	};
	struct virtio_backend_io runtime = {
        .type = VIRTIO_BACKEND_IO_RUNTIME, .u.runtime.running = 1,
    }, io;
	struct fixture f = { 0 };
	uint8_t *accepted[12];
	unsigned i, count;

	assert(group);
	config = (struct virtio_backend_config){
		.type = VIRTIO_BACKEND_VIDEO,
		.u.video = { .group = group,
			     .role = VIRTIO_BACKEND_VIDEO_ENCODER },
	};
	backend = virtio_backend_create(&config);
	assert(backend && !request(backend, &r));
	assert(!virtio_backend_write(backend, &runtime));
	r.type = VIDEO_START;
	assert(!request(backend, &r));
	r.type = VIDEO_SUBMIT;
	r.buffer.direction = VIRTIO_VIDEO_HOST_READ;
	r.buffer.capacity = r.buffer.bytesused = 320 * 240 * 3 / 2;
	for (count = 0; count < 12; count++) {
		int ret;

		r.buffer.token = count + 1;
		r.buffer.data = malloc(r.buffer.capacity);
		assert(r.buffer.data);
		memset(r.buffer.data, 0x80, r.buffer.capacity);
		ret = request(backend, &r);
		if (ret == -EAGAIN) {
			/* Rejected memory is freed immediately, while workers stay active. */
			free(r.buffer.data);
			break;
		}
		assert(!ret);
		accepted[count] = r.buffer.data;
	}
	assert(count >= 3 && count < 12);
	for (i = 0; i < count; i++) {
		r.type = VIDEO_CANCEL;
		r.buffer.token = i + 1;
		assert(!request(backend, &r));
		memset(accepted[i], 0xa5, r.buffer.capacity);
		free(accepted[i]);
	}
	r.type = VIDEO_STOP;
	assert(!request(backend, &r));
	assert(virtio_backend_read(backend, &io) == -EAGAIN);
	r.type = VIDEO_CONFIGURE;
	r.generation++;
	assert(!request(backend, &r));
	r.type = VIDEO_START;
	assert(!request(backend, &r));
	r.type = VIDEO_SUBMIT;
	r.buffer.token = 50;
	r.buffer.data = calloc(1, r.buffer.capacity);
	assert(r.buffer.data && !request(backend, &r));
	f.backend = backend;
	io = wait_record(&f);
	runtime.u.runtime.running = 0;
	assert(!virtio_backend_write(backend, &runtime));
	assert(virtio_backend_read(backend, &io) == -EAGAIN);
	runtime.u.runtime.running = 1;
	assert(!virtio_backend_write(backend, &runtime));
	assert(!virtio_backend_read(backend, &io));
	assert(((struct virtio_video_backend_completion *)io.buf)
		       ->resource_token == 50);
	assert(!virtio_backend_read_done(backend, io.token, 1));
	r.type = VIDEO_CANCEL;
	assert(!request(backend, &r));
	free(r.buffer.data);
	r.type = VIDEO_STOP;
	assert(!request(backend, &r));
	r.type = VIDEO_SUBMIT;
	r.generation--;
	assert(request(backend, &r) == -ESTALE);
	virtio_backend_destroy(group);
	virtio_backend_destroy(backend);
	puts("VIDEO_BACKEND_OWNERSHIP_PASS eagain=backpressure=cancel_barrier=pause=restart=pass");
}

static void test_recreated_transport(void)
{
	struct fixture f;
	struct virtio_backend_io io;
	struct virtio_video_backend_completion late;

	initialize(&f, 320, 240);
	memset(f.memory + RAW, 0x80, SLOT);
	queue_buffer(&f, 0, 0, 100, 320, 240);
	io = wait_record(&f);
	late = *(struct virtio_video_backend_completion *)io.buf;
	virtio_mmio_destroy(f.device);
	assert(virtio_backend_read_done(f.backend, io.token, 1) == -ESTALE);
	setup_protocol(&f, 320, 240);
	memset(f.memory + RAW, 0x80, SLOT);
	queue_buffer(&f, 0, 0, 200, 320, 240);
	io = wait_record(&f);
	assert(late.resource_token == f.submitted.buffer.token);
	assert(late.generation != f.submitted.generation);
	assert(virtio_receive(f.device, &late, sizeof(late)) == sizeof(late));
	post_event(&f);
	virtio_process_req(f.device);
	assert(!take_event(&f));
	assert(virtio_receive(f.device, io.buf, io.len) == (int)io.len);
	assert(!virtio_backend_read_done(f.backend, io.token, 1));
	wait_event(&f, 200);
	destroy(&f);
	puts("VIDEO_RECREATED_TRANSPORT_PASS old_token_collision=ignored");
}

static void test_error_flush(void)
{
	struct fixture f;
	struct virtio_backend_io io;
	struct virtio_video_backend_completion fatal;

	initialize(&f, 320, 240);
	memset(f.memory + RAW, 0x80, SLOT);
	queue_buffer(&f, 0, 0, 100, 320, 240);
	io = wait_record(&f);
	fatal = *(struct virtio_video_backend_completion *)io.buf;
	assert(virtio_receive(f.device, io.buf, io.len) == (int)io.len);
	assert(!virtio_backend_read_done(f.backend, io.token, 1));
	fatal.fatal = true;
	fatal.status = -EIO;
	fatal.resource_token = 0;
	assert(virtio_receive(f.device, &fatal, sizeof(fatal)) ==
	       sizeof(fatal));
	virtio_process_req(f.device);
	assert(!take_event(&f));
	post_event(&f);
	/* A's completed success must survive a fatal event while eventq is empty. */
	wait_event(&f, 100);
	post_event(&f);
	pump(&f);
	assert(take_event(&f));
	assert(get32(f.last) == VIRTIO_VIDEO_CMD_STREAM_CLOSE);
	assert(get32(f.last + 12) == (VIRTIO_VIDEO_EVENT_FLAG_ERROR |
				      VIRTIO_VIDEO_EVENT_FLAG_STANDALONE));
	destroy(&f);
	puts("VIDEO_ERROR_FLUSH_PASS completed_success=preserved fatal=observable");
}

int main(void)
{
	test_error_flush();
	test_pixels(320, 240);
	test_pixels(640, 480);
	test_cancel_reset();
	test_backend_ownership();
	test_recreated_transport();
	return 0;
}
