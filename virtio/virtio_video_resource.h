#ifndef VIRTIO_VIDEO_RESOURCE_H
#define VIRTIO_VIDEO_RESOURCE_H

#include <stdbool.h>
#include "virtio_video_backend.h"

#define VIRTIO_VIDEO_RESOURCE_LIMIT 6U
#define VIRTIO_VIDEO_SG_LIMIT 64U
#define VIRTIO_VIDEO_SIZE_LIMIT (2U * 1024U * 1024U)

struct virtio_video_sg {
	uint64_t address;
	uint32_t length;
};

struct virtio_video_completion {
	uint64_t cookie;
	uint64_t timestamp;
	uint32_t resource;
	uint32_t bytesused;
	uint32_t frame_flags;
	int status;
};

struct virtio_video_resource_ops {
	int (*read)(void *opaque, uint64_t address, void *buffer,
		    size_t length);

	int (*write)(void *opaque, uint64_t address, const void *buffer,
		     size_t length);

	int (*event)(void *opaque,
		     const struct virtio_video_completion *completion);
};

struct virtio_video_resources;

struct virtio_video_resources *virtio_video_resources_create(
	const struct virtio_video_resource_ops *ops, void *opaque,
	const struct virtio_video_backend_ops *backend, void *backend_opaque);
int virtio_video_resource_create(struct virtio_video_resources *resources,
				 uint32_t resource,
				 enum virtio_video_direction direction,
				 const struct virtio_video_sg *segments,
				 unsigned int count, size_t capacity);
int virtio_video_resource_destroy(struct virtio_video_resources *resources,
				  uint32_t resource);
int virtio_video_resource_submit(struct virtio_video_resources *resources,
				 uint32_t resource, uint64_t cookie,
				 uint64_t timestamp, size_t bytesused);
int virtio_video_resource_complete(struct virtio_video_resources *resources,
				   uint64_t token, int status, size_t bytesused,
				   uint64_t timestamp);
int virtio_video_resource_complete_flags(
	struct virtio_video_resources *resources, uint64_t token, int status,
	size_t bytesused, uint64_t timestamp, uint32_t frame_flags);
int virtio_video_resource_cancel(struct virtio_video_resources *resources,
				 uint32_t resource);
int virtio_video_resources_flush(struct virtio_video_resources *resources);
void virtio_video_resources_reset(struct virtio_video_resources *resources);
void virtio_video_resources_destroy(struct virtio_video_resources *resources);

#endif
