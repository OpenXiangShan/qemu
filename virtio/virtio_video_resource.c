#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include "virtio_video_resource.h"

enum resource_state {
	RESOURCE_FREE,
	RESOURCE_READY,
	RESOURCE_BUSY,
	RESOURCE_DONE
};

struct video_resource {
	uint32_t id;
	enum resource_state state;
	struct virtio_video_sg sg[VIRTIO_VIDEO_SG_LIMIT];
	unsigned int count;
	bool copied;
	struct virtio_video_host_buffer host;
	struct virtio_video_completion done;
};

struct virtio_video_resources {
	struct virtio_video_resource_ops ops;
	struct virtio_video_backend_ops backend;
	void *opaque;
	void *backend_opaque;
	uint64_t next_token;
	struct video_resource slots[VIRTIO_VIDEO_RESOURCE_LIMIT];
};

static struct video_resource *
find_resource(struct virtio_video_resources *resources, uint32_t id)
{
	unsigned int slot;

	for (slot = 0; slot < VIRTIO_VIDEO_RESOURCE_LIMIT; slot++)
		if (resources->slots[slot].state != RESOURCE_FREE &&
		    resources->slots[slot].id == id)
			return &resources->slots[slot];
	return NULL;
}

struct virtio_video_resources *virtio_video_resources_create(
	const struct virtio_video_resource_ops *ops, void *opaque,
	const struct virtio_video_backend_ops *backend, void *backend_opaque)
{
	struct virtio_video_resources *resources;

	if (!ops || !ops->read || !ops->write || !ops->event || !backend ||
	    !backend->submit || !backend->cancel || !backend->stop)
		return NULL;
	resources = calloc(1, sizeof(*resources));
	if (!resources)
		return NULL;
	resources->ops = *ops;
	resources->backend = *backend;
	resources->opaque = opaque;
	resources->backend_opaque = backend_opaque;
	resources->next_token = 1;
	return resources;
}

int virtio_video_resource_create(struct virtio_video_resources *resources,
				 uint32_t id,
				 enum virtio_video_direction direction,
				 const struct virtio_video_sg *segments,
				 unsigned int count, size_t capacity)
{
	struct video_resource *resource = NULL;
	size_t total = 0;
	unsigned int index;

	if (!resources || !segments || !count ||
	    count > VIRTIO_VIDEO_SG_LIMIT || !capacity ||
	    capacity > VIRTIO_VIDEO_SIZE_LIMIT ||
	    (direction != VIRTIO_VIDEO_HOST_READ &&
	     direction != VIRTIO_VIDEO_HOST_WRITE))
		return -EINVAL;
	if (find_resource(resources, id))
		return -EEXIST;
	for (index = 0; index < count; index++) {
		if (!segments[index].length ||
		    segments[index].address >
			    UINT64_MAX - segments[index].length ||
		    segments[index].length > VIRTIO_VIDEO_SIZE_LIMIT - total)
			return -EINVAL;
		total += segments[index].length;
	}
	if (total < capacity)
		return -ENOSPC;
	for (index = 0; index < VIRTIO_VIDEO_RESOURCE_LIMIT; index++) {
		if (resources->slots[index].state == RESOURCE_FREE) {
			resource = &resources->slots[index];
			break;
		}
	}
	if (!resource)
		return -ENOSPC;
	resource->host.data = malloc(capacity);
	if (!resource->host.data)
		return -ENOMEM;
	resource->id = id;
	resource->state = RESOURCE_READY;
	resource->count = count;
	resource->host.capacity = capacity;
	resource->host.direction = direction;
	memcpy(resource->sg, segments, count * sizeof(*segments));
	return 0;
}

int virtio_video_resource_destroy(struct virtio_video_resources *resources,
				  uint32_t id)
{
	struct video_resource *resource;

	if (!resources || !(resource = find_resource(resources, id)))
		return -ENOENT;
	if (resource->state != RESOURCE_READY)
		return -EBUSY;
	free(resource->host.data);
	memset(resource, 0, sizeof(*resource));
	return 0;
}

static int copy_resource(struct virtio_video_resources *resources,
			 struct video_resource *resource, size_t length,
			 bool write)
{
	size_t offset = 0;
	unsigned int index;

	for (index = 0; index < resource->count && offset < length; index++) {
		size_t chunk = resource->sg[index].length;
		int ret;

		if (chunk > length - offset)
			chunk = length - offset;
		if (write)
			ret = resources->ops.write(
				resources->opaque, resource->sg[index].address,
				resource->host.data + offset, chunk);
		else
			ret = resources->ops.read(
				resources->opaque, resource->sg[index].address,
				resource->host.data + offset, chunk);
		if (ret)
			return -EIO;
		offset += chunk;
	}
	return offset == length ? 0 : -EIO;
}

int virtio_video_resource_submit(struct virtio_video_resources *resources,
				 uint32_t id, uint64_t cookie,
				 uint64_t timestamp, size_t bytesused)
{
	struct video_resource *resource;
	unsigned int index;
	int ret;

	if (!resources || !(resource = find_resource(resources, id)))
		return -EINVAL;
	if (resource->state != RESOURCE_READY)
		return -EBUSY;
	if (bytesused > resource->host.capacity ||
	    (resource->host.direction == VIRTIO_VIDEO_HOST_READ &&
	     !bytesused) ||
	    (resource->host.direction == VIRTIO_VIDEO_HOST_WRITE && bytesused))
		return -EINVAL;
	for (index = 0; index < VIRTIO_VIDEO_RESOURCE_LIMIT; index++)
		if (resources->slots[index].state >= RESOURCE_BUSY &&
		    resources->slots[index].done.cookie == cookie)
			return -EEXIST;
	if (resources->next_token == UINT64_MAX)
		return -EOVERFLOW;
	resource->host.token = resources->next_token++;
	resource->host.timestamp = timestamp;
	resource->host.bytesused = bytesused;
	resource->done = (struct virtio_video_completion){
		.cookie = cookie,
		.timestamp = timestamp,
		.resource = id,
	};
	resource->copied = false;
	if (resource->host.direction == VIRTIO_VIDEO_HOST_READ) {
		ret = copy_resource(resources, resource, bytesused, false);
		if (ret)
			return ret;
	}
	resource->state = RESOURCE_BUSY;
	ret = resources->backend.submit(resources->backend_opaque,
					&resource->host);
	if (ret)
		resource->state = RESOURCE_READY;
	return ret;
}

int virtio_video_resource_complete(struct virtio_video_resources *resources,
				   uint64_t token, int status, size_t bytesused,
				   uint64_t timestamp)
{
	return virtio_video_resource_complete_flags(resources, token, status,
						    bytesused, timestamp, 0);
}

int virtio_video_resource_complete_flags(
	struct virtio_video_resources *resources, uint64_t token, int status,
	size_t bytesused, uint64_t timestamp, uint32_t frame_flags)
{
	unsigned int index;

	if (!resources || !token || status > 0)
		return -EINVAL;
	for (index = 0; index < VIRTIO_VIDEO_RESOURCE_LIMIT; index++) {
		struct video_resource *resource = &resources->slots[index];

		if (resource->state != RESOURCE_BUSY ||
		    resource->host.token != token)
			continue;
		if (bytesused > resource->host.capacity)
			return -EOVERFLOW;
		resource->done.status = status;
		resource->done.bytesused = status ? 0 : bytesused;
		resource->done.timestamp = timestamp;
		resource->done.frame_flags = status ? 0 : frame_flags;
		resource->state = RESOURCE_DONE;
		return 0;
	}
	return -ESTALE;
}

int virtio_video_resource_cancel(struct virtio_video_resources *resources,
				 uint32_t id)
{
	struct video_resource *resource;

	if (!resources || !(resource = find_resource(resources, id)))
		return -ENOENT;
	if (resource->state != RESOURCE_BUSY &&
	    resource->state != RESOURCE_DONE)
		return -EALREADY;
	if (resource->state == RESOURCE_BUSY)
		resources->backend.cancel(resources->backend_opaque,
					  resource->host.token);
	resource->done.status = -ECANCELED;
	resource->done.bytesused = 0;
	resource->done.frame_flags = 0;
	resource->state = RESOURCE_DONE;
	return 0;
}

int virtio_video_resources_flush(struct virtio_video_resources *resources)
{
	unsigned int index;
	int completed = 0;

	if (!resources)
		return -EINVAL;
	for (index = 0; index < VIRTIO_VIDEO_RESOURCE_LIMIT; index++) {
		struct video_resource *resource = &resources->slots[index];
		int ret;

		if (resource->state != RESOURCE_DONE)
			continue;
		if (!resource->copied) {
			if (!resource->done.status &&
			    resource->host.direction == VIRTIO_VIDEO_HOST_WRITE)
				resource->done.status = copy_resource(
					resources, resource,
					resource->done.bytesused, true);
			if (resource->done.status)
				resource->done.bytesused = 0;
			resource->copied = true;
		}
		ret = resources->ops.event(resources->opaque, &resource->done);
		if (ret)
			return ret;
		resource->state = RESOURCE_READY;
		completed++;
	}
	return completed;
}

void virtio_video_resources_reset(struct virtio_video_resources *resources)
{
	unsigned int index;

	if (!resources)
		return;
	resources->backend.stop(resources->backend_opaque);
	for (index = 0; index < VIRTIO_VIDEO_RESOURCE_LIMIT; index++) {
		free(resources->slots[index].host.data);
		memset(&resources->slots[index], 0,
		       sizeof(resources->slots[index]));
	}
}

void virtio_video_resources_destroy(struct virtio_video_resources *resources)
{
	virtio_video_resources_reset(resources);
	free(resources);
}
