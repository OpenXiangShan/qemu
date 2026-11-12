#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include "virtio_video_v10_wire.h"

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

static void test_tlvs(void)
{
	uint8_t tree[40] = { 0 };
	struct virtio_video_v10_tlv_view view;
	size_t cursor = 0;

	write_le32(tree, VIRTIO_VIDEO_TLV_RAW_SET);
	write_le32(tree + 4, 24);
	write_le32(tree + 8, VIRTIO_VIDEO_TLV_RAW_FORMAT);
	write_le32(tree + 12, 8);
	write_le32(tree + 16, 2);
	write_le32(tree + 20, 0x3231564eU);
	write_le32(tree + 24, VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES);
	write_le32(tree + 28, 0);
	assert(!virtio_video_v10_validate_tlvs(tree, 32));
	assert(!virtio_video_v10_next_tlv(tree, 32, &cursor, &view));
	assert(view.type == VIRTIO_VIDEO_TLV_RAW_SET && view.length == 24);
	assert(virtio_video_v10_next_tlv(tree, 32, &cursor, &view) == 1);
	assert(virtio_video_v10_next_tlv(tree, 31, &cursor, &view) == -EINVAL);
	write_le32(tree + 12, 9);
	assert(virtio_video_v10_validate_tlvs(tree, 32) == -EBADMSG);
	write_le32(tree + 12, 8);
	write_le32(tree + 4, 28);
	assert(virtio_video_v10_validate_tlvs(tree, 32) == -EBADMSG);
	write_le32(tree + 4, UINT32_MAX);
	assert(virtio_video_v10_validate_tlvs(tree, 32) == -EBADMSG);
	write_le32(tree + 4, 24);
	assert(virtio_video_v10_validate_tlvs(tree, 31) == -EBADMSG);
	assert(virtio_video_v10_validate_tlvs(tree, 4) == -EBADMSG);
	assert(virtio_video_v10_validate_tlvs(NULL, 0) == -EINVAL);
}

static void test_sg(void)
{
	uint8_t bytes[40 + 3 * 16] = { 0 };
	struct virtio_video_v10_guest_pages pages;

	write_le32(bytes, 0);
	write_le32(bytes + 8, 2);
	write_le64(bytes + 40, 0x1000);
	write_le32(bytes + 48, 0x1000);
	write_le64(bytes + 56, 0x8000);
	write_le32(bytes + 64, 0x2000);
	assert(!virtio_video_v10_parse_guest_pages(bytes, 72, 1, 4096, &pages));
	assert(!pages.resource_id && pages.count == 2 &&
	       pages.capacity == 0x3000);
	assert(pages.segments[1].address == 0x8000);
	assert(virtio_video_v10_parse_guest_pages(bytes, 71, 1, 4096, &pages) ==
	       -EBADMSG);
	write_le32(bytes + 4, 1);
	assert(virtio_video_v10_parse_guest_pages(bytes, 72, 1, 4096, &pages) ==
	       -EBADMSG);
	write_le32(bytes + 4, 0);
	write_le32(bytes + 12, 1);
	assert(virtio_video_v10_parse_guest_pages(bytes, 72, 1, 4096, &pages) ==
	       -EBADMSG);
	write_le32(bytes + 12, 0);
	write_le64(bytes + 56, 0x1000);
	assert(virtio_video_v10_parse_guest_pages(bytes, 72, 1, 4096, &pages) ==
	       -EBADMSG);
	write_le64(bytes + 56, 0x8000);
	write_le32(bytes + 68, 1);
	assert(virtio_video_v10_parse_guest_pages(bytes, 72, 1, 4096, &pages) ==
	       -EBADMSG);
	write_le32(bytes + 68, 0);
	write_le32(bytes + 64, 0x1001);
	assert(virtio_video_v10_parse_guest_pages(bytes, 72, 1, 4096, &pages) ==
	       -EBADMSG);
	write_le32(bytes + 64, 0x2000);
	assert(virtio_video_v10_parse_guest_pages(bytes, 72, 0, 4096, &pages) ==
	       -EINVAL);
	assert(virtio_video_v10_parse_guest_pages(bytes, 72, 1, 6000, &pages) ==
	       -EINVAL);
	write_le32(bytes + 8, 65);
	assert(virtio_video_v10_parse_guest_pages(bytes, 72, 1, 4096, &pages) ==
	       -EBADMSG);
}

static void test_resource_queue(void)
{
	uint8_t bytes[sizeof(struct virtio_video_v10_resource_queue)] = { 0 };
	struct virtio_video_v10_resource_request request;

	write_le32(bytes, VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE);
	write_le32(bytes + 8, VIRTIO_VIDEO_QUEUE_TYPE_INPUT);
	write_le32(bytes + 32, 0);
	write_le32(bytes + 64, 76800);
	write_le32(bytes + 36, 76800);
	write_le32(bytes + 68, 38400);
	write_le64(bytes + 24, 1234);
	assert(!virtio_video_v10_parse_resource_queue(bytes, sizeof(bytes), 1,
						      2, 115200, &request));
	assert(!request.stream_id && !request.cookie && !request.resource_id);
	assert(request.timestamp == 1234 && request.data_sizes[1] == 38400);
	assert(virtio_video_v10_parse_resource_queue(bytes, sizeof(bytes) - 1,
						     1, 2, 115200,
						     &request) == -EINVAL);
	write_le32(bytes + 4, 1);
	assert(virtio_video_v10_parse_resource_queue(bytes, sizeof(bytes), 1, 2,
						     115200,
						     &request) == -EBADMSG);
	write_le32(bytes + 4, 0);
	write_le32(bytes + 68, 38401);
	assert(virtio_video_v10_parse_resource_queue(bytes, sizeof(bytes), 1, 2,
						     115200,
						     &request) == -EBADMSG);
	write_le32(bytes + 68, 38400);
	write_le32(bytes + 72, 1);
	assert(virtio_video_v10_parse_resource_queue(bytes, sizeof(bytes), 1, 2,
						     115200,
						     &request) == -EBADMSG);
	write_le32(bytes + 72, 0);
	write_le32(bytes + 20, 1U << 9);
	assert(virtio_video_v10_parse_resource_queue(bytes, sizeof(bytes), 1, 2,
						     115200,
						     &request) == -EBADMSG);
	write_le32(bytes + 20, 0);
	write_le32(bytes + 8, VIRTIO_VIDEO_QUEUE_TYPE_OUTPUT);
	assert(!virtio_video_v10_parse_resource_queue(bytes, sizeof(bytes), 1,
						      2, 115200, &request));
}

static void test_resource_event(void)
{
	uint8_t bytes[sizeof(struct virtio_video_v10_resource_event)];
	int ret;

	memset(bytes, 0xa5, sizeof(bytes));
	ret = virtio_video_v10_pack_resource_event(
		bytes, sizeof(bytes) - 1, 0, 0, 0, 1,
		VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME, 1234, 256);
	assert(ret == -ENOSPC && bytes[0] == 0xa5);
	ret = virtio_video_v10_pack_resource_event(
		bytes, sizeof(bytes), 0, 0, 0, 1,
		VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME, 1234, 256);
	assert(ret == (int)sizeof(bytes));
	assert(bytes[0] == 7 && bytes[1] == 2 && !bytes[12]);
	assert(bytes[16] == VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME);
	assert(bytes[24] == 0xd2 && bytes[25] == 0x04);
	assert(bytes[64] == 0 && bytes[65] == 1 && !bytes[68]);
	ret = virtio_video_v10_pack_resource_event(bytes, sizeof(bytes), 0, 3,
						   -ECANCELED, 0, 0, 99, 0);
	assert(ret == (int)sizeof(bytes) &&
	       bytes[12] == VIRTIO_VIDEO_EVENT_FLAG_CANCELED && !bytes[64]);
	ret = virtio_video_v10_pack_resource_event(bytes, sizeof(bytes), 0, 3,
						   -EIO, 1, 0, 99, 0);
	assert(ret == (int)sizeof(bytes) &&
	       bytes[12] == VIRTIO_VIDEO_EVENT_FLAG_ERROR && !bytes[64]);
	assert(virtio_video_v10_pack_resource_event(bytes, sizeof(bytes), 0, 3,
						    1, 1, 0, 0, 0) == -EINVAL);
	assert(virtio_video_v10_pack_resource_event(bytes, sizeof(bytes), 0, 3,
						    0, 1, 0, 0,
						    0) == (int)sizeof(bytes));
	assert(!bytes[16] && !bytes[64]);
	assert(virtio_video_v10_pack_resource_event(
		       bytes, sizeof(bytes), 0, 3, 0, 0,
		       VIRTIO_VIDEO_QUEUE_FLAG_P_FRAME, 0, 0) == -EINVAL);
	assert(virtio_video_v10_pack_resource_event(
		       bytes, sizeof(bytes), 0, 3, 0, 1,
		       VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME |
			       VIRTIO_VIDEO_QUEUE_FLAG_P_FRAME,
		       0, 0) == -EINVAL);
}

int main(void)
{
	test_tlvs();
	test_sg();
	test_resource_queue();
	test_resource_event();
	puts("VIDEO_V10_WIRE_UNIT_PASS tlv=sg=resource=event=zero_ids=pass");
	return 0;
}
