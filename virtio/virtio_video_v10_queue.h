#ifndef VIRTIO_VIDEO_V10_QUEUE_H
#define VIRTIO_VIDEO_V10_QUEUE_H

#include <stddef.h>
#include <stdint.h>
#include "virtio.h"

int virtio_video_v10_eventq_send(struct virtio_device *dev,
				 struct virtio_queue *eventq,
				 uint32_t queue_number, const uint8_t *event,
				 size_t event_length);
int virtio_video_v10_query_caps_step(struct virtio_device *dev,
				     struct virtio_queue *commandq,
				     uint32_t queue_number, const uint8_t *caps,
				     size_t caps_length);

#endif
