#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include "virtio_video_resource.h"

struct fixture {
	uint8_t memory[512];
	struct virtio_video_host_buffer last;
	struct virtio_video_completion done;
	unsigned int events, reads, writes, stops, cancels;
	int event_error, submit_error;
	bool dma_error, dma_forbidden;
};

static int read_memory(void *opaque, uint64_t address, void *buffer,
		       size_t length)
{
	struct fixture *fixture = opaque;

	assert(!fixture->dma_forbidden);
	fixture->reads++;
	if (fixture->dma_error || address > sizeof(fixture->memory) ||
	    length > sizeof(fixture->memory) - address)
		return -EIO;
	memcpy(buffer, fixture->memory + address, length);
	return 0;
}

static int write_memory(void *opaque, uint64_t address, const void *buffer,
			size_t length)
{
	struct fixture *fixture = opaque;

	assert(!fixture->dma_forbidden);
	fixture->writes++;
	if (fixture->dma_error || address > sizeof(fixture->memory) ||
	    length > sizeof(fixture->memory) - address)
		return -EIO;
	memcpy(fixture->memory + address, buffer, length);
	return 0;
}

static int event(void *opaque, const struct virtio_video_completion *done)
{
	struct fixture *fixture = opaque;

	if (fixture->event_error)
		return fixture->event_error;
	fixture->events++;
	fixture->done = *done;
	return 0;
}

static int submit(void *opaque, const struct virtio_video_host_buffer *buffer)
{
	struct fixture *fixture = opaque;

	fixture->last = *buffer;
	return fixture->submit_error;
}

static void cancel(void *opaque, uint64_t token)
{
	struct fixture *fixture = opaque;

	assert(token);
	fixture->cancels++;
}

static void stop(void *opaque)
{
	struct fixture *fixture = opaque;

	fixture->stops++;
}

int main(void)
{
	const struct virtio_video_resource_ops ops = {
		.read = read_memory,
		.write = write_memory,
		.event = event,
	};
	const struct virtio_video_backend_ops backend = {
		.submit = submit,
		.cancel = cancel,
		.stop = stop,
	};
	struct fixture fixture = { 0 };
	struct virtio_video_resources *resources =
		virtio_video_resources_create(&ops, &fixture, &backend,
					      &fixture);
	struct virtio_video_sg segments[] = { { 16, 16 }, { 64, 32 } };
	struct virtio_video_sg bad[] = { { UINT64_MAX - 1, 16 } };
	uint64_t token, old_token;
	unsigned int index, writes;

	assert(resources);
	assert(virtio_video_resource_create(resources, 1,
					    VIRTIO_VIDEO_HOST_WRITE, bad, 1,
					    16) == -EINVAL);
	bad[0] = (struct virtio_video_sg){ 16, 0 };
	assert(virtio_video_resource_create(resources, 1,
					    VIRTIO_VIDEO_HOST_WRITE, bad, 1,
					    16) == -EINVAL);
	assert(virtio_video_resource_create(resources, 1,
					    VIRTIO_VIDEO_HOST_WRITE, segments,
					    2, 49) == -ENOSPC);
	assert(virtio_video_resource_create(
		       resources, 1, VIRTIO_VIDEO_HOST_WRITE, segments,
		       VIRTIO_VIDEO_SG_LIMIT + 1, 32) == -EINVAL);
	assert(!virtio_video_resource_create(
		resources, 1, VIRTIO_VIDEO_HOST_WRITE, segments, 2, 32));
	assert(virtio_video_resource_create(resources, 1,
					    VIRTIO_VIDEO_HOST_WRITE, segments,
					    2, 32) == -EEXIST);
	assert(!virtio_video_resource_create(
		resources, 2, VIRTIO_VIDEO_HOST_READ, segments, 2, 32));
	for (index = 3; index <= VIRTIO_VIDEO_RESOURCE_LIMIT; index++)
		assert(!virtio_video_resource_create(resources, index,
						     VIRTIO_VIDEO_HOST_READ,
						     segments, 2, 32));
	assert(virtio_video_resource_create(resources, 7,
					    VIRTIO_VIDEO_HOST_READ, segments, 2,
					    32) == -ENOSPC);
	assert(virtio_video_resource_submit(resources, 7, 0, 1, 0) == -EINVAL);
	assert(virtio_video_resource_submit(resources, 1, 1, 1, 1) == -EINVAL);
	assert(virtio_video_resource_submit(resources, 2, 1, 1, 0) == -EINVAL);
	for (index = 0; index < 64; index++) {
		assert(!virtio_video_resource_submit(resources, 1, index + 1,
						     index * 100, 0));
		token = fixture.last.token;
		assert(virtio_video_resource_submit(resources, 1, 123, 0, 0) ==
		       -EBUSY);
		assert(virtio_video_resource_submit(resources, 2, index + 1, 0,
						    32) == -EEXIST);
		assert(virtio_video_resource_destroy(resources, 1) == -EBUSY);
		memset(fixture.last.data, index, 32);
		memset(fixture.memory, 0xa5, sizeof(fixture.memory));
		assert(virtio_video_resource_complete(resources, token + 50, 0,
						      32, 0) == -ESTALE);
		assert(virtio_video_resource_complete(resources, token, 0, 33,
						      0) == -EOVERFLOW);
		assert(!virtio_video_resource_complete(resources, token, 0, 32,
						       index * 100));
		assert(virtio_video_resource_complete(resources, token, 0, 32,
						      0) == -ESTALE);
		fixture.event_error = -EAGAIN;
		assert(virtio_video_resources_flush(resources) == -EAGAIN);
		writes = fixture.writes;
		assert(virtio_video_resources_flush(resources) == -EAGAIN);
		assert(fixture.writes == writes);
		assert(virtio_video_resource_destroy(resources, 1) == -EBUSY);
		fixture.event_error = 0;
		assert(virtio_video_resources_flush(resources) == 1);
		assert(fixture.done.cookie == index + 1 &&
		       fixture.done.timestamp == index * 100);
		assert(fixture.done.bytesused == 32 && !fixture.done.status);
		assert(fixture.memory[16] == index &&
		       fixture.memory[79] == index);
		assert(fixture.memory[32] == 0xa5 &&
		       fixture.memory[80] == 0xa5);
	}
	fixture.dma_error = true;
	assert(virtio_video_resource_submit(resources, 2, 1, 0, 32) == -EIO);
	fixture.dma_error = false;
	fixture.submit_error = -EAGAIN;
	assert(virtio_video_resource_submit(resources, 2, 1, 0, 32) == -EAGAIN);
	assert(virtio_video_resource_complete(resources, fixture.last.token, 0,
					      32, 0) == -ESTALE);
	fixture.submit_error = 0;
	assert(!virtio_video_resource_submit(resources, 2, 1, 0, 32));
	old_token = fixture.last.token;
	assert(!virtio_video_resource_cancel(resources, 2));
	assert(fixture.cancels == 1);
	assert(virtio_video_resource_complete(resources, old_token, 0, 32, 0) ==
	       -ESTALE);
	assert(virtio_video_resources_flush(resources) == 1);
	assert(fixture.done.status == -ECANCELED && !fixture.done.bytesused);
	assert(!virtio_video_resource_submit(resources, 1, 1, 0, 0));
	assert(!virtio_video_resource_complete(resources, fixture.last.token, 0,
					       32, 0));
	fixture.dma_error = true;
	assert(virtio_video_resources_flush(resources) == 1);
	assert(fixture.done.status == -EIO && !fixture.done.bytesused);
	fixture.dma_error = false;
	assert(!virtio_video_resource_submit(resources, 1, 2, 0, 0));
	old_token = fixture.last.token;
	fixture.dma_forbidden = true;
	virtio_video_resources_reset(resources);
	assert(fixture.stops == 1);
	assert(virtio_video_resource_complete(resources, old_token, 0, 32, 0) ==
	       -ESTALE);
	assert(!virtio_video_resources_flush(resources));
	fixture.dma_forbidden = false;
	assert(!virtio_video_resource_create(
		resources, 0, VIRTIO_VIDEO_HOST_WRITE, segments, 2, 32));
	assert(!virtio_video_resource_submit(resources, 0, 0, 0, 0));
	assert(!virtio_video_resource_complete(resources, fixture.last.token, 0,
					       32, 0));
	assert(virtio_video_resources_flush(resources) == 1);
	assert(fixture.done.resource == 0 && fixture.done.cookie == 0);
	assert(!virtio_video_resource_create(
		resources, 1, VIRTIO_VIDEO_HOST_WRITE, segments, 2, 32));
	assert(!virtio_video_resource_submit(resources, 1, 1, 0, 0));
	assert(fixture.last.token != old_token);
	assert(virtio_video_resource_complete(resources, old_token, 0, 32, 0) ==
	       -ESTALE);
	virtio_video_resources_destroy(resources);
	assert(fixture.stops == 2);
	puts("VIDEO_RESOURCE_UNIT_PASS frames=64 sg=cookie=cancel=reset=event_backpressure=pass");
	return 0;
}
