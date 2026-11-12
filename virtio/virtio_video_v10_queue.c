#include <errno.h>
#include "virtio_video_v10_queue.h"
#include "virtio_video_v10_wire.h"
#include "utils.h"

static uint32_t read_le32(const uint8_t *bytes)
{
	return (uint32_t)bytes[0] | (uint32_t)bytes[1] << 8 |
	       (uint32_t)bytes[2] << 16 | (uint32_t)bytes[3] << 24;
}

static void signal_queue(struct virtio_device *dev, struct virtio_queue *vq,
			 uint32_t number)
{
	if (virtio_queue_should_signal(vq) && dev->vn && dev->vn->notify)
		dev->vn->notify(dev, number);
}

static int write_response(struct virtio_device *dev,
			  const struct virtio_iovec *iov, uint32_t count,
			  uint32_t first_write, const uint8_t *bytes,
			  uint32_t length)
{
	uint32_t index, offset = 0;

	for (index = first_write; index < count && offset < length; index++) {
		uint32_t chunk = iov[index].len;

		if (chunk > length - offset)
			chunk = length - offset;
		if (chunk && libvirtio_gphys_write(dev, iov[index].addr,
						   (void *)(bytes + offset),
						   chunk) != (int)chunk)
			return -EIO;
		offset += chunk;
	}
	return offset == length ? 0 : -ENOSPC;
}

int virtio_video_v10_eventq_send(struct virtio_device *dev,
				 struct virtio_queue *eventq,
				 uint32_t queue_number, const uint8_t *event,
				 size_t event_length)
{
	struct virtio_iovec iov[VIRTIO_QUEUE_MAX_DESC];
	uint32_t count = 0, total = 0, index;
	uint16_t head = 0;
	int ret;

	if (!dev || !eventq || eventq->vdev != dev ||
	    eventq->layout != VIRTIO_QUEUE_LAYOUT_SPLIT || !event ||
	    !event_length || event_length > 2U * 1024U * 1024U ||
	    !eventq->desc_count || eventq->desc_count > VIRTIO_QUEUE_MAX_DESC)
		return -EINVAL;
	if (!virtio_queue_available(eventq))
		return -EAGAIN;
	ret = virtio_queue_pop_checked(eventq, &head);
	if (ret == VIRTIO_EIO)
		return -EAGAIN;
	if (ret)
		return -EBADMSG;
	ret = virtio_queue_get_head_iovec(eventq, head, iov, &count, &total,
					  NULL);
	if (ret)
		goto bad_buffer;
	for (index = 0; index < count; index++)
		if (!iov[index].flags)
			goto bad_buffer;
	if (total < event_length)
		goto bad_buffer;
	if (virtio_buf_to_iovec_write(dev, iov, count, (void *)event,
				      event_length) != event_length)
		goto bad_buffer;
	ret = virtio_queue_set_used_elem_checked(eventq, head, event_length);
	if (ret) {
		eventq->last_avail_idx--;
		return -EAGAIN;
	}
	signal_queue(dev, eventq, queue_number);
	return 0;

bad_buffer:
	ret = virtio_queue_set_used_elem_checked(eventq, head, 0);
	if (ret) {
		eventq->last_avail_idx--;
		return -EAGAIN;
	}
	signal_queue(dev, eventq, queue_number);
	return -EAGAIN;
}

int virtio_video_v10_query_caps_step(struct virtio_device *dev,
				     struct virtio_queue *commandq,
				     uint32_t queue_number, const uint8_t *caps,
				     size_t caps_length)
{
	struct virtio_iovec iov[VIRTIO_QUEUE_MAX_DESC];
	uint32_t count = 0, total = 0, read_length = 0, write_length = 0;
	uint32_t index, first_write = UINT32_MAX, used_length = 0;
	uint16_t head = 0;
	uint8_t request[4], error_result[8] = { 1 };
	int ret;

	if (!dev || !commandq || commandq->vdev != dev ||
	    commandq->layout != VIRTIO_QUEUE_LAYOUT_SPLIT || !caps ||
	    caps_length < 8 || caps_length > 2U * 1024U * 1024U ||
	    !commandq->desc_count ||
	    commandq->desc_count > VIRTIO_QUEUE_MAX_DESC)
		return -EINVAL;
	if (!virtio_queue_available(commandq))
		return -EAGAIN;
	ret = virtio_queue_pop_checked(commandq, &head);
	if (ret == VIRTIO_EIO)
		return -EAGAIN;
	if (ret)
		return -EBADMSG;
	ret = virtio_queue_get_head_iovec(commandq, head, iov, &count, &total,
					  NULL);
	if (ret == VIRTIO_EFAIL) {
		commandq->last_avail_idx--;
		return -EAGAIN;
	}
	if (ret)
		goto bad_command;
	for (index = 0; index < count; index++) {
		if (iov[index].flags) {
			if (first_write == UINT32_MAX)
				first_write = index;
			if (iov[index].len > 2U * 1024U * 1024U - write_length)
				goto bad_command;
			write_length += iov[index].len;
		} else {
			if (first_write != UINT32_MAX ||
			    iov[index].len > sizeof(request) - read_length)
				goto bad_command;
			if (libvirtio_gphys_read(
				    dev, iov[index].addr, request + read_length,
				    iov[index].len) != (int)iov[index].len) {
				commandq->last_avail_idx--;
				return -EAGAIN;
			}
			read_length += iov[index].len;
		}
	}
	if (read_length != sizeof(request) || first_write == UINT32_MAX)
		goto bad_command;
	if (read_le32(request) != VIRTIO_VIDEO_CMD_DEVICE_QUERY_CAPS) {
		commandq->last_avail_idx--;
		return -EOPNOTSUPP;
	}
	if (write_length >= caps_length) {
		if (write_response(dev, iov, count, first_write, caps,
				   caps_length))
			goto retry;
		used_length = caps_length;
	} else if (write_length >= sizeof(error_result)) {
		if (write_response(dev, iov, count, first_write, error_result,
				   sizeof(error_result)))
			goto retry;
		used_length = sizeof(error_result);
	}
	ret = virtio_queue_set_used_elem_checked(commandq, head, used_length);
	if (ret)
		goto retry;
	signal_queue(dev, commandq, queue_number);
	return 0;

bad_command:
	ret = virtio_queue_set_used_elem_checked(commandq, head, 0);
	if (ret)
		goto retry;
	signal_queue(dev, commandq, queue_number);
	return -EBADMSG;
retry:
	commandq->last_avail_idx--;
	return -EAGAIN;
}
