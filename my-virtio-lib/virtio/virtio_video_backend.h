#ifndef VIRTIO_VIDEO_BACKEND_H
#define VIRTIO_VIDEO_BACKEND_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum virtio_video_pixel_format {
	VIRTIO_VIDEO_PIX_NV12 = 1,
	VIRTIO_VIDEO_PIX_VP8,
	VIRTIO_VIDEO_PIX_YUYV,
};

enum virtio_video_direction {
	VIRTIO_VIDEO_HOST_READ = 1,
	VIRTIO_VIDEO_HOST_WRITE,
};

struct virtio_video_params {
	uint32_t width;
	uint32_t height;
	uint32_t format;
	uint32_t sizeimage;
	uint32_t session;
};

struct virtio_video_host_buffer {
	uint64_t token;
	uint64_t timestamp;
	uint8_t *data;
	size_t capacity;
	size_t bytesused;
	enum virtio_video_direction direction;
};

struct virtio_video_backend_ops {
	int (*configure)(void *opaque, const struct virtio_video_params *input,
			 const struct virtio_video_params *output);

	int (*start)(void *opaque);
	int (*submit)(void *opaque,
		      const struct virtio_video_host_buffer *buffer);

	int (*drain)(void *opaque);
	void (*cancel)(void *opaque, uint64_t token);
	void (*stop)(void *opaque);
	int (*reset_queue)(void *opaque, enum virtio_video_direction direction);
};

/* Private protocol/backend messages, never interpreted by the embedding VMM. */
#define VIRTIO_VIDEO_MESSAGE_MAGIC 0x56494431U

enum virtio_video_request_type {
	VIDEO_CONFIGURE = 1,
	VIDEO_START,
	VIDEO_SUBMIT,
	VIDEO_DRAIN,
	VIDEO_CANCEL,
	VIDEO_STOP,
	VIDEO_RESET_QUEUE,
};

struct virtio_video_request {
	uint32_t magic;
	enum virtio_video_request_type type;
	uint64_t generation;
	struct virtio_video_params input, output;
	struct virtio_video_host_buffer buffer;
};

struct virtio_video_backend_completion {
	uint32_t magic;
	int status;
	uint64_t generation;
	uint64_t resource_token;
	uint64_t timestamp;
	size_t bytesused;
	uint32_t frame_flags;
	bool fatal;
};

#endif
