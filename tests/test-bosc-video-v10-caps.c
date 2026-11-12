#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include "bosc_video_v10_caps.h"
#include "virtio_video_v10_wire.h"

static uint32_t get32(const uint8_t *bytes)
{
	return (uint32_t)bytes[0] | (uint32_t)bytes[1] << 8 |
	       (uint32_t)bytes[2] << 16 | (uint32_t)bytes[3] << 24;
}

int main(void)
{
	uint8_t bytes[BOSC_VIDEO_V10_CAPS_LENGTH];
	struct virtio_video_v10_tlv_view outer, inner;
	size_t cursor = 0, nested;
	unsigned index;

	memset(bytes, 0xa5, sizeof(bytes));
	assert(bosc_video_v10_encode_caps(bytes, sizeof(bytes) - 1) == -ENOSPC);
	assert(bytes[0] == 0xa5);
	assert(bosc_video_v10_encode_caps(bytes, sizeof(bytes)) ==
	       BOSC_VIDEO_V10_CAPS_LENGTH);
	assert(!get32(bytes) && !get32(bytes + 4));
	assert(!virtio_video_v10_validate_tlvs(bytes + 8, sizeof(bytes) - 8));
	assert(!virtio_video_v10_next_tlv(bytes + 8, sizeof(bytes) - 8, &cursor,
					  &outer));
	assert(outer.type == VIRTIO_VIDEO_TLV_CODED_SET && outer.length == 60);
	nested = 0;
	assert(!virtio_video_v10_next_tlv(outer.value, outer.length, &nested,
					  &inner));
	assert(inner.type == VIRTIO_VIDEO_TLV_CODED_FORMAT &&
	       get32(inner.value) == 5);
	assert(!virtio_video_v10_next_tlv(outer.value, outer.length, &nested,
					  &inner));
	assert(inner.type == VIRTIO_VIDEO_TLV_CODED_RESOURCES &&
	       get32(inner.value) == 1 && get32(inner.value + 4) == 3 &&
	       get32(inner.value + 16) == 1 &&
	       get32(inner.value + 20) == 2U * 1024U * 1024U);
	assert(!virtio_video_v10_next_tlv(outer.value, outer.length, &nested,
					  &inner));
	assert(inner.type == VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES &&
	       !inner.length);
	assert(virtio_video_v10_next_tlv(outer.value, outer.length, &nested,
					 &inner) == 1);
	for (index = 0; index < 2; index++) {
		uint32_t width = index ? 640 : 320;
		uint32_t height = index ? 480 : 240;

		assert(!virtio_video_v10_next_tlv(bytes + 8, sizeof(bytes) - 8,
						  &cursor, &outer));
		assert(outer.type == VIRTIO_VIDEO_TLV_RAW_SET &&
		       outer.length == 100);
		nested = 0;
		assert(!virtio_video_v10_next_tlv(outer.value, outer.length,
						  &nested, &inner));
		assert(inner.type == VIRTIO_VIDEO_TLV_RAW_FORMAT &&
		       inner.length == 60 && get32(inner.value) == 1 &&
		       get32(inner.value + 4) == 0x3231564eU &&
		       get32(inner.value + 16) == width &&
		       get32(inner.value + 20) == width &&
		       get32(inner.value + 32) == height &&
		       get32(inner.value + 36) == height);
		assert(!virtio_video_v10_next_tlv(outer.value, outer.length,
						  &nested, &inner));
		assert(inner.type == VIRTIO_VIDEO_TLV_RAW_RESOURCES &&
		       get32(inner.value) == 1 && get32(inner.value + 4) == 3);
		assert(!virtio_video_v10_next_tlv(outer.value, outer.length,
						  &nested, &inner));
		assert(inner.type == VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES &&
		       !inner.length);
		assert(virtio_video_v10_next_tlv(outer.value, outer.length,
						 &nested, &inner) == 1);
	}
	assert(!virtio_video_v10_next_tlv(bytes + 8, sizeof(bytes) - 8, &cursor,
					  &outer));
	assert(outer.type == VIRTIO_VIDEO_TLV_LINK && outer.length == 16 &&
	       get32(outer.value) == 1 && get32(outer.value + 8) == 3);
	assert(virtio_video_v10_next_tlv(bytes + 8, sizeof(bytes) - 8, &cursor,
					 &outer) == 1);
	puts("VIDEO_V10_CAPS_PASS vp8=nv12 resolutions=320x240,640x480 resources=3");
	return 0;
}
