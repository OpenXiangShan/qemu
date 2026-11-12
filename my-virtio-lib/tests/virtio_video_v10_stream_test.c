#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "virtio_video_v10_stream.h"
#include "virtio_video_v10_wire.h"

#define BUFFER_SIZE VIRTIO_VIDEO_SIZE_LIMIT
#define MEMORY_SIZE (6U * BUFFER_SIZE)

struct fixture {
	uint8_t *memory;
	struct virtio_video_host_buffer borrowed[6];
	uint8_t events[128][VIRTIO_VIDEO_V10_REPLY_SIZE];
	size_t event_lengths[128];
	unsigned int event_count, reads, writes, stops, cancels, resets;
	bool starve, reject, started;
	bool local;
};

static uint32_t get32(const uint8_t *bytes)
{
	return (uint32_t)bytes[0] | (uint32_t)bytes[1] << 8 |
	       (uint32_t)bytes[2] << 16 | (uint32_t)bytes[3] << 24;
}

static void put32(uint8_t *bytes, uint32_t value)
{
	bytes[0] = value;
	bytes[1] = value >> 8;
	bytes[2] = value >> 16;
	bytes[3] = value >> 24;
}

static int read_dma(void *opaque, uint64_t address, void *bytes, size_t length)
{
	struct fixture *fixture = opaque;

	assert(address <= MEMORY_SIZE && length <= MEMORY_SIZE - address);
	memcpy(bytes, fixture->memory + address, length);
	fixture->reads++;
	return 0;
}

static int write_dma(void *opaque, uint64_t address, const void *bytes,
		     size_t length)
{
	struct fixture *fixture = opaque;

	assert(address <= MEMORY_SIZE && length <= MEMORY_SIZE - address);
	memcpy(fixture->memory + address, bytes, length);
	fixture->writes++;
	return 0;
}

static int event(void *opaque, const uint8_t *bytes, size_t length)
{
	struct fixture *fixture = opaque;

	if (fixture->starve)
		return -EAGAIN;
	assert(fixture->event_count < 128 &&
	       length <= VIRTIO_VIDEO_V10_REPLY_SIZE);
	memcpy(fixture->events[fixture->event_count], bytes, length);
	fixture->event_lengths[fixture->event_count++] = length;
	return 0;
}

static int configure(void *opaque, const struct virtio_video_params *input,
		     const struct virtio_video_params *output)
{
	struct fixture *fixture = opaque;

	assert(!fixture->started && input->width == output->width);
	if (fixture->local)
		assert(input->format == output->format && input->session == 42);
	else
		assert(input->format == VIRTIO_VIDEO_PIX_NV12 &&
		       output->format == VIRTIO_VIDEO_PIX_VP8);
	return 0;
}

static int start(void *opaque)
{
	struct fixture *fixture = opaque;

	fixture->started = true;
	return 0;
}

static int submit(void *opaque, const struct virtio_video_host_buffer *buffer)
{
	struct fixture *fixture = opaque;
	unsigned int index;

	assert(fixture->started);
	if (fixture->reject)
		return -EAGAIN;
	for (index = 0; index < 6; index++) {
		if (fixture->borrowed[index].data)
			continue;
		fixture->borrowed[index] = *buffer;
		return 0;
	}
	return -EAGAIN;
}

static void cancel(void *opaque, uint64_t token)
{
	struct fixture *fixture = opaque;
	unsigned int index;

	for (index = 0; index < 6; index++)
		if (fixture->borrowed[index].token == token)
			fixture->borrowed[index] =
				(struct virtio_video_host_buffer){ 0 };
	fixture->cancels++;
}

static void stop(void *opaque)
{
	struct fixture *fixture = opaque;

	memset(fixture->borrowed, 0, sizeof(fixture->borrowed));
	fixture->started = false;
	fixture->stops++;
}

static int drain(void *opaque)
{
	struct fixture *fixture = opaque;
	unsigned int index;

	for (index = 0; index < 6; index++)
		if (fixture->borrowed[index].data &&
		    fixture->borrowed[index].direction ==
			    VIRTIO_VIDEO_HOST_READ)
			return -EAGAIN;
	return 0;
}

static int reset_queue(void *opaque, enum virtio_video_direction direction)
{
	struct fixture *fixture = opaque;

	assert(direction == VIRTIO_VIDEO_HOST_READ ||
	       direction == VIRTIO_VIDEO_HOST_WRITE);
	fixture->resets++;
	return 0;
}

static void header(uint8_t *bytes, uint32_t type, uint32_t queue,
		   uint32_t cookie)
{
	memset(bytes, 0, VIRTIO_VIDEO_V10_COMMAND_SIZE);
	put32(bytes, type);
	put32(bytes + 8, queue);
	put32(bytes + 12, cookie);
}

static void send(struct virtio_video_v10_stream *stream, uint8_t *bytes,
		 size_t length)
{
	assert(!virtio_video_v10_stream_command(stream, bytes, length));
	assert(virtio_video_v10_stream_poll(stream) >= 0);
}

static void attach(struct virtio_video_v10_stream *stream, uint32_t queue,
		   uint32_t resource, uint32_t cookie)
{
	uint8_t bytes[VIRTIO_VIDEO_V10_COMMAND_SIZE];
	uint32_t address = ((queue - 1) * 3 + resource) * BUFFER_SIZE;

	header(bytes, VIRTIO_VIDEO_CMD_STREAM_SET_PARAMS, 0, cookie);
	put32(bytes + 16, queue == 1 ? VIRTIO_VIDEO_TLV_RAW_SET :
				       VIRTIO_VIDEO_TLV_CODED_SET);
	put32(bytes + 20, 64);
	put32(bytes + 24, VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES);
	put32(bytes + 28, 56);
	put32(bytes + 32, resource);
	put32(bytes + 40, 1);
	put32(bytes + 72, address);
	put32(bytes + 80, BUFFER_SIZE);
	send(stream, bytes, 88);
}

static void queue(struct virtio_video_v10_stream *stream, uint32_t direction,
		  uint32_t resource, uint32_t cookie)
{
	uint8_t bytes[VIRTIO_VIDEO_V10_COMMAND_SIZE];

	header(bytes, VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE, direction,
	       cookie);
	put32(bytes + 16, resource);
	put32(bytes + 24, 1234 + resource);
	if (direction == 1) {
		put32(bytes + 36, 320 * 240);
		put32(bytes + 64, 320 * 240);
		put32(bytes + 68, 320 * 240 / 2);
	}
	send(stream, bytes, 96);
}

static uint64_t complete(struct virtio_video_v10_stream *stream,
			 struct fixture *fixture, bool output)
{
	unsigned int index;

	for (index = 0; index < 6; index++) {
		struct virtio_video_host_buffer *buffer =
			&fixture->borrowed[index];
		uint64_t token;

		if (!buffer->data ||
		    buffer->direction != (output ? VIRTIO_VIDEO_HOST_WRITE :
						   VIRTIO_VIDEO_HOST_READ))
			continue;
		token = buffer->token;
		if (output)
			memset(buffer->data, 0xa5, 128);
		else
			assert(buffer->data[0] == 0x5a);
		assert(!virtio_video_v10_stream_complete(
			stream, token, 0, output ? 128 : buffer->bytesused,
			buffer->timestamp,
			output ? VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME : 0));
		*buffer = (struct virtio_video_host_buffer){ 0 };
		return token;
	}
	abort();
}

int main(void)
{
	static const struct virtio_video_v10_stream_ops ops = {
		.read = read_dma,
		.write = write_dma,
		.event = event,
	};
	static const struct virtio_video_backend_ops backend = {
		.configure = configure,
		.start = start,
		.submit = submit,
		.drain = drain,
		.cancel = cancel,
		.stop = stop,
		.reset_queue = reset_queue,
	};
	struct fixture fixture = { 0 };
	struct virtio_video_v10_stream *stream;
	uint8_t bytes[VIRTIO_VIDEO_V10_COMMAND_SIZE];
	unsigned int index, before, writes;
	uint64_t stale;

	fixture.memory = calloc(1, MEMORY_SIZE);
	assert(fixture.memory);
	stream = virtio_video_v10_stream_create(&ops, &fixture, &backend,
						&fixture);
	assert(stream);
	header(bytes, VIRTIO_VIDEO_CMD_STREAM_OPEN, 0, 0);
	put32(bytes + 16, 1);
	send(stream, bytes, 20);
	assert(fixture.event_count == 1 && !get32(fixture.events[0] + 12));
	for (index = 0; index < 6; index++)
		attach(stream, index / 3 + 1, index % 3, index + 1);
	for (index = 0; index < 7; index++)
		assert(!get32(fixture.events[index] + 12));
	memset(fixture.memory, 0x5a, 3 * BUFFER_SIZE);
	for (index = 0; index < 3; index++)
		queue(stream, 2, index, 10 + index);
	for (index = 0; index < 3; index++)
		queue(stream, 1, index, 20 + index);
	assert(fixture.event_count == 7);
	stale = complete(stream, &fixture, false);
	assert(virtio_video_v10_stream_poll(stream) == 1);
	assert(fixture.event_count == 8 && get32(fixture.events[7] + 8) == 20 &&
	       !get32(fixture.events[7] + 12) && !fixture.writes);
	assert(virtio_video_v10_stream_complete(stream, stale, 0, 0, 0, 0) ==
	       -ESTALE);
	fixture.starve = true;
	complete(stream, &fixture, true);
	assert(virtio_video_v10_stream_poll(stream) == -EAGAIN);
	writes = fixture.writes;
	assert(writes == 1 && fixture.memory[3 * BUFFER_SIZE] == 0xa5);
	assert(virtio_video_v10_stream_poll(stream) == -EAGAIN &&
	       fixture.writes == writes);
	fixture.starve = false;
	assert(virtio_video_v10_stream_poll(stream) == 1);
	assert(get32(fixture.events[8] + 8) == 10 &&
	       get32(fixture.events[8] + 16) == 1 &&
	       get32(fixture.events[8] + 64) == 128 &&
	       fixture.event_lengths[8] == 96);
	header(bytes, VIRTIO_VIDEO_CMD_STREAM_DRAIN, 1, 30);
	send(stream, bytes, 16);
	assert(fixture.event_count == 9);
	header(bytes, VIRTIO_VIDEO_CMD_STREAM_QUEUE_RESET, 0, 31);
	put32(bytes + 16, 1);
	send(stream, bytes, 20);
	assert(fixture.resets == 1 && fixture.event_count == 13);
	for (index = 9; index < 12; index++)
		assert(get32(fixture.events[index] + 12) ==
		       VIRTIO_VIDEO_EVENT_FLAG_CANCELED);
	assert(get32(fixture.events[12]) ==
		       VIRTIO_VIDEO_CMD_STREAM_QUEUE_RESET &&
	       !get32(fixture.events[12] + 12));
	header(bytes, VIRTIO_VIDEO_CMD_STREAM_CLOSE, 0, 32);
	send(stream, bytes, 16);
	assert(fixture.event_count == 16 &&
	       get32(fixture.events[15]) == VIRTIO_VIDEO_CMD_STREAM_CLOSE);
	fixture.starve = true;
	for (index = 0; index < VIRTIO_VIDEO_V10_COMMAND_LIMIT; index++) {
		header(bytes, VIRTIO_VIDEO_CMD_STREAM_GET_PARAMS, 0, index);
		assert(!virtio_video_v10_stream_command(stream, bytes, 16));
	}
	header(bytes, VIRTIO_VIDEO_CMD_STREAM_OPEN, 0, 100);
	put32(bytes + 16, 1);
	assert(virtio_video_v10_stream_command(stream, bytes, 20) == -EAGAIN);
	assert(virtio_video_v10_stream_poll(stream) == -EAGAIN);
	put32(bytes + 12, 0);
	assert(virtio_video_v10_stream_command(stream, bytes, 20) == -EEXIST);
	before = fixture.event_count;
	fixture.starve = false;
	assert(virtio_video_v10_stream_poll(stream) ==
	       VIRTIO_VIDEO_V10_COMMAND_LIMIT);
	assert(fixture.event_count == before + VIRTIO_VIDEO_V10_COMMAND_LIMIT);
	virtio_video_v10_stream_reset(stream);
	put32(bytes + 12, 0);
	send(stream, bytes, 20);
	assert(!get32(fixture.events[fixture.event_count - 1] + 12));
	queue(stream, 1, 0, 1);
	assert(fixture.event_lengths[fixture.event_count - 1] == 96 &&
	       get32(fixture.events[fixture.event_count - 1] + 12) ==
		       VIRTIO_VIDEO_EVENT_FLAG_ERROR);
	header(bytes, VIRTIO_VIDEO_CMD_STREAM_SET_PARAMS, 0, 2);
	put32(bytes + 16, VIRTIO_VIDEO_TLV_RAW_SET);
	put32(bytes + 20, 600);
	for (index = 24; index < 624; index += 12) {
		put32(bytes + index, VIRTIO_VIDEO_TLV_RAW_RESOURCES);
		put32(bytes + index + 4, 4);
		put32(bytes + index + 8, 3);
	}
	send(stream, bytes, 624);
	assert(get32(fixture.events[fixture.event_count - 1] + 12) ==
	       VIRTIO_VIDEO_EVENT_FLAG_ERROR);
	virtio_video_v10_stream_destroy(stream);
	free(fixture.memory);
	for (index = VIRTIO_VIDEO_PROFILE_CAPTURE;
	     index <= VIRTIO_VIDEO_PROFILE_TX; index++) {
		uint32_t direction =
			index == VIRTIO_VIDEO_PROFILE_CAPTURE ? 2 : 1;
		struct virtio_video_host_buffer *buffer;

		memset(&fixture, 0, sizeof(fixture));
		fixture.local = true;
		fixture.memory = calloc(1, MEMORY_SIZE);
		assert(fixture.memory);
		stream = virtio_video_v10_stream_create(&ops, &fixture,
							&backend, &fixture);
		assert(!virtio_video_v10_stream_profile(stream, index));
		header(bytes, VIRTIO_VIDEO_CMD_STREAM_OPEN, 0, 1);
		put32(bytes + 16, 1);
		send(stream, bytes, 20);
		header(bytes, VIRTIO_VIDEO_CMD_STREAM_SET_PARAMS, 0, 2);
		put32(bytes + 16, BOSC_VIDEO_TLV_FORMAT);
		put32(bytes + 20, 24);
		put32(bytes + 24, index == VIRTIO_VIDEO_PROFILE_CAPTURE ?
					  VIRTIO_VIDEO_PIX_NV12 :
					  VIRTIO_VIDEO_PIX_VP8);
		put32(bytes + 28, 320);
		put32(bytes + 32, 240);
		put32(bytes + 36, 42);
		put32(bytes + 40, BOSC_VIDEO_VERSION);
		send(stream, bytes, 48);
		assert(!get32(fixture.events[1] + 12));
		attach(stream, direction, 0, 3);
		header(bytes, VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE,
		       3 - direction, 4);
		send(stream, bytes, 96);
		assert(get32(fixture.events[3] + 12) ==
		       VIRTIO_VIDEO_EVENT_FLAG_ERROR);
		header(bytes, VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE, direction,
		       5);
		if (direction == 1) {
			memset(fixture.memory, 0x7e, 511);
			put32(bytes + 64, 511);
		}
		send(stream, bytes, 96);
		buffer = &fixture.borrowed[0];
		assert(buffer->data &&
		       buffer->direction == (direction == 1 ?
						     VIRTIO_VIDEO_HOST_READ :
						     VIRTIO_VIDEO_HOST_WRITE));
		if (direction == 1)
			assert(buffer->bytesused == 511 &&
			       buffer->data[510] == 0x7e);
		else
			memset(buffer->data, 0x65, 320 * 240 * 3 / 2);
		assert(!virtio_video_v10_stream_complete(
			stream, buffer->token, 0,
			direction == 1 ? 511 : 320 * 240 * 3 / 2, 123, 0));
		assert(virtio_video_v10_stream_poll(stream) == 1);
		assert(!get32(fixture.events[4] + 12));
		if (direction == 2)
			assert(fixture.memory[3 * BUFFER_SIZE] == 0x65 &&
			       get32(fixture.events[4] + 64) ==
				       320 * 240 * 3 / 2);
		virtio_video_v10_stream_destroy(stream);
		free(fixture.memory);
		fixture.memory = NULL;
	}
	free(fixture.memory);
	puts("VIDEO_V10_STREAM_PASS independent_io=bounded_events=cancel=reset=stale_cookie=pass");
	return 0;
}
