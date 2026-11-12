#ifndef BOSC_VIDEO_BRIDGE_H
#define BOSC_VIDEO_BRIDGE_H

#include "bosc_video_encoder.h"
#include "virtio_video_backend.h"

typedef struct BoscVideoBridge {
	BoscVideoEncoder *encoder;
	struct virtio_video_params input;
	struct virtio_video_params output;
	uint64_t generation;
	bool active;
} BoscVideoBridge;

void bosc_video_bridge_init(BoscVideoBridge *bridge, BoscVideoEncoder *encoder);
const struct virtio_video_backend_ops *bosc_video_bridge_backend_ops(void);

#endif
