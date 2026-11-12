#include <errno.h>
#include <string.h>
#include "bosc_video_v10_caps.h"
#include "virtio_video_v10_wire.h"

static void put32(uint8_t *bytes, uint32_t value)
{
	bytes[0] = value;
	bytes[1] = value >> 8;
	bytes[2] = value >> 16;
	bytes[3] = value >> 24;
}

static void put64(uint8_t *bytes, uint64_t value)
{
	put32(bytes, value);
	put32(bytes + 4, value >> 32);
}

static void put_range(uint8_t *bytes, uint32_t minimum, uint32_t maximum)
{
	put32(bytes, minimum);
	put32(bytes + 4, maximum);
	put32(bytes + 8, 1);
}

static uint8_t *put_tlv(uint8_t **cursor, uint32_t type, uint32_t length)
{
	uint8_t *value = *cursor + 8;

	put32(*cursor, type);
	put32(*cursor + 4, length);
	*cursor = value + length;
	return value;
}

static void put_raw_set(uint8_t **cursor, uint32_t width, uint32_t height)
{
	uint8_t *format;
	uint8_t *resources;

	put32(*cursor, VIRTIO_VIDEO_TLV_RAW_SET);
	put32(*cursor + 4, 100);
	*cursor += 8;
	format = put_tlv(cursor, VIRTIO_VIDEO_TLV_RAW_FORMAT, 60);
	put32(format, 1);
	put32(format + 4, 0x3231564eU);
	put64(format + 8, 0);
	put_range(format + 16, width, width);
	put_range(format + 32, height, height);
	put32(format + 48, 1);
	put32(format + 52, 1);
	put32(format + 56, 1);
	resources = put_tlv(cursor, VIRTIO_VIDEO_TLV_RAW_RESOURCES, 16);
	put_range(resources, 1, 3);
	put_tlv(cursor, VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES, 0);
}

int bosc_video_v10_encode_caps(uint8_t *bytes, size_t capacity)
{
	uint8_t *cursor;
	uint8_t *resources;
	uint8_t *link;

	if (!bytes) {
		return -EINVAL;
	}
	if (capacity < BOSC_VIDEO_V10_CAPS_LENGTH) {
		return -ENOSPC;
	}
	memset(bytes, 0, BOSC_VIDEO_V10_CAPS_LENGTH);
	cursor = bytes + 8;
	put32(cursor, VIRTIO_VIDEO_TLV_CODED_SET);
	put32(cursor + 4, 60);
	cursor += 8;
	put32(put_tlv(&cursor, VIRTIO_VIDEO_TLV_CODED_FORMAT, 4), 5);
	resources = put_tlv(&cursor, VIRTIO_VIDEO_TLV_CODED_RESOURCES, 32);
	put_range(resources, 1, 3);
	put_range(resources + 16, 1, 2U * 1024U * 1024U);
	put_tlv(&cursor, VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES, 0);
	put_raw_set(&cursor, 320, 240);
	put_raw_set(&cursor, 640, 480);
	link = put_tlv(&cursor, VIRTIO_VIDEO_TLV_LINK, 16);
	put32(link, 1);
	put64(link + 8, 3);
	if (cursor != bytes + BOSC_VIDEO_V10_CAPS_LENGTH) {
		return -EIO;
	}
	return BOSC_VIDEO_V10_CAPS_LENGTH;
}
