#ifndef VIRTIO_VIDEO_V10_WIRE_H
#define VIRTIO_VIDEO_V10_WIRE_H

#include <stddef.h>
#include <stdint.h>
#include "virtio_video_resource.h"

#define VIRTIO_VIDEO_V10_DEVICE_ID 50U
#define VIRTIO_VIDEO_V10_MAX_PLANES 8U

#define VIRTIO_VIDEO_F_ENCODER 0U
#define VIRTIO_VIDEO_F_DECODER 1U
#define VIRTIO_VIDEO_F_RESOURCE_GUEST_PAGES 2U
#define VIRTIO_VIDEO_F_RESOURCE_NON_CONTIG 3U
#define VIRTIO_VIDEO_F_RESOURCE_VIRTIO_OBJECT 4U
#define VIRTIO_VIDEO_F_V4L2_COMPATIBLE_LAST_BUFFER 5U

#define VIRTIO_VIDEO_CMD_DEVICE_QUERY_CAPS 0x100U
#define VIRTIO_VIDEO_CMD_STREAM_OPEN 0x200U
#define VIRTIO_VIDEO_CMD_STREAM_CLOSE 0x201U
#define VIRTIO_VIDEO_CMD_STREAM_SET_PARAMS 0x202U
#define VIRTIO_VIDEO_CMD_STREAM_GET_PARAMS 0x203U
#define VIRTIO_VIDEO_CMD_STREAM_UNBLOCK 0x204U
#define VIRTIO_VIDEO_CMD_STREAM_DRAIN 0x205U
#define VIRTIO_VIDEO_CMD_STREAM_QUEUE_RESET 0x206U
#define VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE 0x207U

#define VIRTIO_VIDEO_QUEUE_TYPE_MAIN 0U
#define VIRTIO_VIDEO_QUEUE_TYPE_INPUT 1U
#define VIRTIO_VIDEO_QUEUE_TYPE_OUTPUT 2U

#define VIRTIO_VIDEO_EVENT_FLAG_ERROR (1U << 0)
#define VIRTIO_VIDEO_EVENT_FLAG_STANDALONE (1U << 1)
#define VIRTIO_VIDEO_EVENT_FLAG_CANCELED (1U << 2)
#define VIRTIO_VIDEO_EVENT_FLAG_BLOCKED (1U << 3)

#define VIRTIO_VIDEO_TLV_CODED_SET 1U
#define VIRTIO_VIDEO_TLV_RAW_SET 2U
#define VIRTIO_VIDEO_TLV_LINK 3U
#define VIRTIO_VIDEO_TLV_CODED_FORMAT 4U
#define VIRTIO_VIDEO_TLV_RAW_FORMAT 5U
#define VIRTIO_VIDEO_TLV_CODED_RESOURCES 6U
#define VIRTIO_VIDEO_TLV_RAW_RESOURCES 7U
#define VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES 8U
#define VIRTIO_VIDEO_TLV_RESOURCE_VIRTIO_OBJECT 9U
#define VIRTIO_VIDEO_TLV_CROP 10U
#define VIRTIO_VIDEO_TLV_V4L2_CONTROLS 11U

#define VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME (1U << 0)
#define VIRTIO_VIDEO_QUEUE_FLAG_P_FRAME (1U << 1)
#define VIRTIO_VIDEO_QUEUE_FLAG_B_FRAME (1U << 2)
#define VIRTIO_VIDEO_QUEUE_FLAG_V4L2_DPC_LAST (1U << 3)
#define VIRTIO_VIDEO_QUEUE_FLAG_V4L2_DRAIN_LAST (1U << 4)

struct virtio_video_v10_config {
	uint32_t max_streams;
	uint32_t caps_length;
} __attribute__((packed));

struct virtio_video_v10_stream_cmd_header {
	uint32_t type;
	uint32_t stream_id;
	uint32_t queue_type;
	uint32_t async_response_cookie;
} __attribute__((packed));

struct virtio_video_v10_event_header {
	uint32_t event_type;
	uint32_t stream_id;
	uint32_t async_response_cookie;
	uint32_t event_flags;
} __attribute__((packed));

struct virtio_video_v10_resource_queue {
	struct virtio_video_v10_stream_cmd_header hdr;
	uint32_t resource_id;
	uint32_t flags;
	uint64_t timestamp;
	uint32_t offsets[VIRTIO_VIDEO_V10_MAX_PLANES];
	uint32_t data_sizes[VIRTIO_VIDEO_V10_MAX_PLANES];
} __attribute__((packed));

struct virtio_video_v10_resource_event {
	struct virtio_video_v10_event_header hdr;
	uint32_t flags;
	uint8_t padding[4];
	uint64_t timestamp;
	uint32_t offsets[VIRTIO_VIDEO_V10_MAX_PLANES];
	uint32_t data_sizes[VIRTIO_VIDEO_V10_MAX_PLANES];
} __attribute__((packed));

struct virtio_video_v10_tlv_view {
	uint32_t type;
	uint32_t length;
	const uint8_t *value;
};

struct virtio_video_v10_guest_pages {
	uint32_t resource_id;
	uint32_t num_entries[VIRTIO_VIDEO_V10_MAX_PLANES];
	unsigned int count;
	size_t capacity;
	struct virtio_video_sg segments[VIRTIO_VIDEO_SG_LIMIT];
};

struct virtio_video_v10_resource_request {
	uint32_t stream_id;
	uint32_t queue_type;
	uint32_t cookie;
	uint32_t resource_id;
	uint32_t flags;
	uint64_t timestamp;
	uint32_t offsets[VIRTIO_VIDEO_V10_MAX_PLANES];
	uint32_t data_sizes[VIRTIO_VIDEO_V10_MAX_PLANES];
};

int virtio_video_v10_next_tlv(const uint8_t *bytes, size_t length,
			      size_t *cursor,
			      struct virtio_video_v10_tlv_view *view);
int virtio_video_v10_validate_tlvs(const uint8_t *bytes, size_t length);
int virtio_video_v10_parse_guest_pages(
	const uint8_t *bytes, size_t length, unsigned int buffers,
	uint32_t page_size, struct virtio_video_v10_guest_pages *pages);
int virtio_video_v10_parse_resource_queue(
	const uint8_t *bytes, size_t length, uint32_t max_streams,
	unsigned int planes, size_t capacity,
	struct virtio_video_v10_resource_request *request);
int virtio_video_v10_pack_resource_event(uint8_t *bytes, size_t length,
					 uint32_t stream_id, uint32_t cookie,
					 int status, int output,
					 uint32_t frame_flags,
					 uint64_t timestamp,
					 uint32_t bytesused);

#endif
