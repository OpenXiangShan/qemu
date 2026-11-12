#include <errno.h>
#include <string.h>
#include "bosc_video_bridge.h"
#include "virtio_video_v10_wire.h"

static int bridge_configure(void *opaque,
			    const struct virtio_video_params *input,
			    const struct virtio_video_params *output)
{
	BoscVideoBridge *bridge = opaque;
	size_t raw_size;

	if (!bridge || !bridge->encoder || !input || !output ||
	    bridge->active || input->format != VIRTIO_VIDEO_PIX_NV12 ||
	    output->format != VIRTIO_VIDEO_PIX_VP8 ||
	    input->width != output->width || input->height != output->height ||
	    !((input->width == 320 && input->height == 240) ||
	      (input->width == 640 && input->height == 480))) {
		return -EINVAL;
	}
	raw_size = (size_t)input->width * input->height * 3 / 2;
	if (input->sizeimage < raw_size ||
	    input->sizeimage > VIRTIO_VIDEO_SIZE_LIMIT || !output->sizeimage ||
	    output->sizeimage > VIRTIO_VIDEO_SIZE_LIMIT) {
		return -EINVAL;
	}
	bridge->input = *input;
	bridge->output = *output;
	return 0;
}

static int bridge_start(void *opaque)
{
	BoscVideoBridge *bridge = opaque;
	int ret;

	if (!bridge || !bridge->encoder || !bridge->input.width ||
	    bridge->active) {
		return -EINVAL;
	}
	ret = bosc_video_encoder_start(bridge->encoder, bridge->input.width,
				       bridge->input.height,
				       &bridge->generation);
	if (!ret) {
		bridge->active = true;
	}
	return ret;
}

static int bridge_submit(void *opaque,
			 const struct virtio_video_host_buffer *buffer)
{
	BoscVideoBridge *bridge = opaque;
	BoscVideoEncodeBuffer work;

	if (!bridge || !bridge->active || !buffer || !buffer->data) {
		return -EINVAL;
	}
	work = (BoscVideoEncodeBuffer){
		.token = buffer->token,
		.timestamp = buffer->timestamp,
		.data = buffer->data,
		.capacity = buffer->capacity,
		.bytesused = buffer->bytesused,
	};
	if (buffer->direction == VIRTIO_VIDEO_HOST_READ) {
		if (buffer->bytesused != (size_t)bridge->input.width *
						 bridge->input.height * 3 / 2) {
			return -EINVAL;
		}
		return bosc_video_encoder_input(bridge->encoder,
						bridge->generation, &work);
	}
	if (buffer->direction == VIRTIO_VIDEO_HOST_WRITE) {
		return bosc_video_encoder_output(bridge->encoder,
						 bridge->generation, &work);
	}
	return -EINVAL;
}

static int bridge_drain(void *opaque)
{
	BoscVideoBridge *bridge = opaque;

	if (!bridge || !bridge->active) {
		return -EPIPE;
	}
	return bosc_video_encoder_drain(bridge->encoder, bridge->generation);
}

static void bridge_cancel(void *opaque, uint64_t token)
{
	BoscVideoBridge *bridge = opaque;

	if (bridge && bridge->active) {
		bosc_video_encoder_cancel(bridge->encoder, token);
	}
}

static void bridge_stop(void *opaque)
{
	BoscVideoBridge *bridge = opaque;

	if (bridge && bridge->encoder) {
		bosc_video_encoder_stop(bridge->encoder, -ECANCELED);
		bridge->active = false;
	}
}

static int bridge_reset_queue(void *opaque,
			      enum virtio_video_direction direction)
{
	BoscVideoBridge *bridge = opaque;

	if (!bridge || !bridge->active) {
		return -EPIPE;
	}
	return bosc_video_encoder_reset_queue(
		bridge->encoder, bridge->generation,
		direction == VIRTIO_VIDEO_HOST_WRITE);
}

static const struct virtio_video_backend_ops bridge_ops = {
	.configure = bridge_configure,
	.start = bridge_start,
	.submit = bridge_submit,
	.drain = bridge_drain,
	.cancel = bridge_cancel,
	.stop = bridge_stop,
	.reset_queue = bridge_reset_queue,
};

void bosc_video_bridge_init(BoscVideoBridge *bridge, BoscVideoEncoder *encoder)
{
	memset(bridge, 0, sizeof(*bridge));
	bridge->encoder = encoder;
}

const struct virtio_video_backend_ops *bosc_video_bridge_backend_ops(void)
{
	return &bridge_ops;
}
