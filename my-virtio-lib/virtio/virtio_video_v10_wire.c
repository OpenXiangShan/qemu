#include <errno.h>
#include <string.h>
#include "virtio_video_v10_wire.h"

_Static_assert(sizeof(struct virtio_video_v10_config) == 8,
	       "video config size");
_Static_assert(sizeof(struct virtio_video_v10_stream_cmd_header) == 16,
	       "video stream header size");
_Static_assert(sizeof(struct virtio_video_v10_event_header) == 16,
	       "video event header size");
_Static_assert(sizeof(struct virtio_video_v10_resource_queue) == 96,
	       "video resource request size");
_Static_assert(sizeof(struct virtio_video_v10_resource_event) == 96,
	       "video resource event size");

static uint32_t read_le32(const uint8_t *bytes)
{
	return (uint32_t)bytes[0] | (uint32_t)bytes[1] << 8 |
	       (uint32_t)bytes[2] << 16 | (uint32_t)bytes[3] << 24;
}

static uint64_t read_le64(const uint8_t *bytes)
{
	return (uint64_t)read_le32(bytes) | (uint64_t)read_le32(bytes + 4)
						    << 32;
}

static void write_le32(uint8_t *bytes, uint32_t value)
{
	bytes[0] = value;
	bytes[1] = value >> 8;
	bytes[2] = value >> 16;
	bytes[3] = value >> 24;
}

static void write_le64(uint8_t *bytes, uint64_t value)
{
	write_le32(bytes, value);
	write_le32(bytes + 4, value >> 32);
}

int virtio_video_v10_next_tlv(const uint8_t *bytes, size_t length,
			      size_t *cursor,
			      struct virtio_video_v10_tlv_view *view)
{
	uint32_t value_length;
	size_t remaining;

	if (!bytes || !cursor || !view || *cursor > length)
		return -EINVAL;
	if (*cursor == length)
		return 1;
	remaining = length - *cursor;
	if (remaining < 8)
		return -EBADMSG;
	value_length = read_le32(bytes + *cursor + 4);
	if (value_length & 3U || value_length > remaining - 8)
		return -EBADMSG;
	view->type = read_le32(bytes + *cursor);
	view->length = value_length;
	view->value = bytes + *cursor + 8;
	*cursor += 8 + value_length;
	return 0;
}

static int validate_tlvs(const uint8_t *bytes, size_t length,
			 unsigned int depth)
{
	struct virtio_video_v10_tlv_view view;
	size_t cursor = 0;
	int ret;

	if (depth > 3)
		return -ELOOP;
	while (!(ret = virtio_video_v10_next_tlv(bytes, length, &cursor,
						 &view))) {
		if (view.type == VIRTIO_VIDEO_TLV_CODED_SET ||
		    view.type == VIRTIO_VIDEO_TLV_RAW_SET ||
		    view.type == VIRTIO_VIDEO_TLV_V4L2_CONTROLS) {
			ret = validate_tlvs(view.value, view.length, depth + 1);
			if (ret)
				return ret;
		}
	}
	return ret == 1 ? 0 : ret;
}

int virtio_video_v10_validate_tlvs(const uint8_t *bytes, size_t length)
{
	if (!bytes)
		return -EINVAL;
	return validate_tlvs(bytes, length, 0);
}

int virtio_video_v10_parse_guest_pages(
	const uint8_t *bytes, size_t length, unsigned int buffers,
	uint32_t page_size, struct virtio_video_v10_guest_pages *pages)
{
	struct virtio_video_v10_guest_pages result = { 0 };
	unsigned int index, previous;
	size_t expected;

	if (!bytes || !pages || !buffers ||
	    buffers > VIRTIO_VIDEO_V10_MAX_PLANES || page_size < 4096 ||
	    page_size > VIRTIO_VIDEO_SIZE_LIMIT ||
	    (page_size & (page_size - 1)) || length < 40)
		return -EINVAL;
	result.resource_id = read_le32(bytes);
	if (read_le32(bytes + 4))
		return -EBADMSG;
	for (index = 0; index < VIRTIO_VIDEO_V10_MAX_PLANES; index++) {
		uint32_t count = read_le32(bytes + 8 + 4 * index);

		if ((index >= buffers && count) ||
		    count > VIRTIO_VIDEO_SG_LIMIT - result.count)
			return -EBADMSG;
		result.num_entries[index] = count;
		result.count += count;
	}
	if (!result.count)
		return -EBADMSG;
	expected = 40 + (size_t)result.count * 16;
	if (length != expected)
		return -EBADMSG;
	for (index = 0; index < result.count; index++) {
		const uint8_t *entry = bytes + 40 + (size_t)index * 16;
		uint64_t address = read_le64(entry);
		uint32_t size = read_le32(entry + 8);

		if (read_le32(entry + 12) || !size ||
		    (address & (page_size - 1)) || (size & (page_size - 1)) ||
		    address > UINT64_MAX - size ||
		    size > VIRTIO_VIDEO_SIZE_LIMIT - result.capacity)
			return -EBADMSG;
		for (previous = 0; previous < index; previous++) {
			uint64_t start = result.segments[previous].address;
			uint64_t end = start + result.segments[previous].length;

			if (address < end && start < address + size)
				return -EBADMSG;
		}
		result.segments[index] = (struct virtio_video_sg){
			.address = address,
			.length = size,
		};
		result.capacity += size;
	}
	*pages = result;
	return 0;
}

int virtio_video_v10_parse_resource_queue(
	const uint8_t *bytes, size_t length, uint32_t max_streams,
	unsigned int planes, size_t capacity,
	struct virtio_video_v10_resource_request *request)
{
	struct virtio_video_v10_resource_request result = { 0 };
	unsigned int index;

	if (!bytes || !request ||
	    length != sizeof(struct virtio_video_v10_resource_queue) ||
	    !max_streams || !planes || planes > VIRTIO_VIDEO_V10_MAX_PLANES ||
	    !capacity || capacity > VIRTIO_VIDEO_SIZE_LIMIT)
		return -EINVAL;
	if (read_le32(bytes) != VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE)
		return -EBADMSG;
	result.stream_id = read_le32(bytes + 4);
	result.queue_type = read_le32(bytes + 8);
	result.cookie = read_le32(bytes + 12);
	result.resource_id = read_le32(bytes + 16);
	result.flags = read_le32(bytes + 20);
	result.timestamp = read_le64(bytes + 24);
	if (result.stream_id >= max_streams ||
	    (result.queue_type != VIRTIO_VIDEO_QUEUE_TYPE_INPUT &&
	     result.queue_type != VIRTIO_VIDEO_QUEUE_TYPE_OUTPUT) ||
	    (result.flags & ~(VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME |
			      VIRTIO_VIDEO_QUEUE_FLAG_P_FRAME |
			      VIRTIO_VIDEO_QUEUE_FLAG_B_FRAME)))
		return -EBADMSG;
	for (index = 0; index < VIRTIO_VIDEO_V10_MAX_PLANES; index++) {
		uint32_t offset = read_le32(bytes + 32 + 4 * index);
		uint32_t size = read_le32(bytes + 64 + 4 * index);

		if ((index >= planes && (offset || size)) ||
		    (index < planes &&
		     result.queue_type == VIRTIO_VIDEO_QUEUE_TYPE_INPUT &&
		     (offset > capacity || size > capacity - offset)))
			return -EBADMSG;
		result.offsets[index] = offset;
		result.data_sizes[index] = size;
	}
	*request = result;
	return 0;
}

int virtio_video_v10_pack_resource_event(uint8_t *bytes, size_t length,
					 uint32_t stream_id, uint32_t cookie,
					 int status, int output,
					 uint32_t frame_flags,
					 uint64_t timestamp, uint32_t bytesused)
{
	uint32_t flags;

	if (!bytes || status > 0 || (output != 0 && output != 1) ||
	    frame_flags & ~(VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME |
			    VIRTIO_VIDEO_QUEUE_FLAG_P_FRAME |
			    VIRTIO_VIDEO_QUEUE_FLAG_B_FRAME) ||
	    (!output && frame_flags) ||
	    (output && status == 0 && frame_flags &&
	     (frame_flags != VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME &&
	      frame_flags != VIRTIO_VIDEO_QUEUE_FLAG_P_FRAME &&
	      frame_flags != VIRTIO_VIDEO_QUEUE_FLAG_B_FRAME)) ||
	    (status && frame_flags))
		return -EINVAL;
	if (length < sizeof(struct virtio_video_v10_resource_event))
		return -ENOSPC;
	flags = status == -ECANCELED ? VIRTIO_VIDEO_EVENT_FLAG_CANCELED :
		status		     ? VIRTIO_VIDEO_EVENT_FLAG_ERROR :
				       0;
	memset(bytes, 0, sizeof(struct virtio_video_v10_resource_event));
	write_le32(bytes, VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE);
	write_le32(bytes + 4, stream_id);
	write_le32(bytes + 8, cookie);
	write_le32(bytes + 12, flags);
	write_le32(bytes + 16, frame_flags);
	write_le64(bytes + 24, timestamp);
	if (!status && output)
		write_le32(bytes + 64, bytesused);
	return sizeof(struct virtio_video_v10_resource_event);
}
