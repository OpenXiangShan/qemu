#ifndef VIRTIO_VIDEO_V10_STREAM_H
#define VIRTIO_VIDEO_V10_STREAM_H

#include "virtio_video_resource.h"

#define VIRTIO_VIDEO_V10_COMMAND_LIMIT 32U
#define VIRTIO_VIDEO_V10_COMMAND_SIZE 4096U
#define VIRTIO_VIDEO_V10_REPLY_SIZE 512U
#define BOSC_VIDEO_CAPTURE_ID 0xff01U
#define BOSC_VIDEO_TX_ID 0xff02U
#define BOSC_VIDEO_VERSION 1U
#define BOSC_VIDEO_TLV_FORMAT 0x80000001U

enum virtio_video_profile {
	VIRTIO_VIDEO_PROFILE_ENCODER,
	VIRTIO_VIDEO_PROFILE_CAPTURE,
	VIRTIO_VIDEO_PROFILE_TX,
};

struct virtio_video_v10_stream;

struct virtio_video_v10_stream_ops {
	int (*read)(void *opaque, uint64_t address, void *bytes, size_t length);
	int (*write)(void *opaque, uint64_t address, const void *bytes,
		     size_t length);

	int (*event)(void *opaque, const uint8_t *bytes, size_t length);
};

struct virtio_video_v10_stream *virtio_video_v10_stream_create(
	const struct virtio_video_v10_stream_ops *ops, void *opaque,
	const struct virtio_video_backend_ops *backend, void *backend_opaque);
int virtio_video_v10_stream_profile(struct virtio_video_v10_stream *stream,
				    enum virtio_video_profile profile);
int virtio_video_v10_stream_command(struct virtio_video_v10_stream *stream,
				    const uint8_t *command, size_t length);
int virtio_video_v10_stream_poll(struct virtio_video_v10_stream *stream);
int virtio_video_v10_stream_complete(struct virtio_video_v10_stream *stream,
				     uint64_t token, int status,
				     size_t bytesused, uint64_t timestamp,
				     uint32_t frame_flags);

struct virtio_video_resources *
virtio_video_v10_stream_resources(struct virtio_video_v10_stream *stream);
void virtio_video_v10_stream_reset(struct virtio_video_v10_stream *stream);
void virtio_video_v10_stream_abort(struct virtio_video_v10_stream *stream);
void virtio_video_v10_stream_destroy(struct virtio_video_v10_stream *stream);

#endif
