#include <errno.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include "virtio_backend_internal.h"
#include "virtio_video_backend.h"
#include "virtio_video_v10_wire.h"
#include "bosc_video_bridge.h"
#include "bosc_video_loop.h"
#include "bosc_video_socket.h"

#define VIDEO_EVENTS 7U

struct video_endpoint;

struct video_group {
	pthread_mutex_t notify_lock;
	unsigned references;
	struct video_endpoint *endpoints[4];
	BoscVideoLoop *loop;
	BoscVideoEncoder *encoder;
	BoscVideoSocket *connection;
	bool receiver_ready;
	uint64_t generation;
	unsigned width, height;
	uint32_t session;
	bool yuyv;
};

struct video_endpoint {
	struct virtio_backend *backend;
	struct video_group *group;
	unsigned endpoint;
	BoscVideoBridge bridge;
	struct virtio_video_params params;
	struct virtio_video_host_buffer pending[3];
	unsigned count;
	uint64_t generation;
	uint64_t protocol_generation;
	uint64_t virtual_ns, next_frame;
	uint32_t frame;
	bool active, running, failed;
	uint64_t socket_token;
	struct virtio_video_backend_completion events[VIDEO_EVENTS];
	unsigned event_head, event_count;
	uint64_t next_event, head_token;
};

/* Only scheduling is permitted from this callback, never backend reentry. */
static void group_notify(void *opaque)
{
	struct video_group *group = opaque;
	unsigned i;

	pthread_mutex_lock(&group->notify_lock);
	for (i = 0; i < 4; i++) {
		if (group->endpoints[i])
			virtio_backend_event(group->endpoints[i]->backend,
					     VIRTIO_BACKEND_EVENT_READABLE);
	}
	pthread_mutex_unlock(&group->notify_lock);
}

static void group_unref(struct video_group *group)
{
	if (--group->references)
		return;
	bosc_video_encoder_free(group->encoder);
	bosc_video_loop_free(group->loop);
	bosc_video_socket_free(group->connection);
	pthread_mutex_destroy(&group->notify_lock);
	free(group);
}

static BoscVideoLoop *bosc_video_backend_loop(struct video_group *group)
{
	return group->loop;
}

static BoscVideoSocket *bosc_video_backend_socket(struct video_group *group)
{
	return group->connection;
}

static int bosc_video_backend_session_start(struct video_group *group,
					    bool receiver, unsigned width,
					    unsigned height, uint32_t session,
					    bool yuyv, uint64_t *generation)
{
	int ret;

	if (receiver) {
		if (group->receiver_ready)
			return -EBUSY;
		ret = bosc_video_loop_start(group->loop, width, height, yuyv,
					    &group->generation);
		if (ret)
			return ret;
		group->width = width;
		group->height = height;
		group->session = session;
		group->yuyv = yuyv;
		group->receiver_ready = true;
	} else {
		if (!group->receiver_ready)
			return -EAGAIN;
		if (width != group->width || height != group->height ||
		    session != group->session || yuyv != group->yuyv)
			return -EINVAL;
	}
	*generation = group->generation;
	return 0;
}

static void bosc_video_backend_session_stop(struct video_group *group)
{
	bosc_video_loop_stop(group->loop, -ECANCELED);
	group->receiver_ready = false;
	group_notify(group);
}

static void queue_completion(struct video_endpoint *video, uint64_t token,
			     int status, size_t bytesused, uint64_t timestamp,
			     uint32_t flags, bool fatal)
{
	unsigned tail = (video->event_head + video->event_count) % VIDEO_EVENTS;

	video->events[tail] = (struct virtio_video_backend_completion){
		.magic = VIRTIO_VIDEO_MESSAGE_MAGIC,
		.status = status,
		.generation = video->protocol_generation,
		.resource_token = token,
		.bytesused = bytesused,
		.timestamp = timestamp,
		.frame_flags = flags,
		.fatal = fatal,
	};
	if (!video->event_count)
		video->head_token = ++video->next_event;
	video->event_count++;
	virtio_backend_event(video->backend, VIRTIO_BACKEND_EVENT_READABLE);
}

static int endpoint_configure(void *opaque,
			      const struct virtio_video_params *input,
			      const struct virtio_video_params *output)
{
	struct video_endpoint *video = opaque;

	if (video->active) {
		return -EBUSY;
	}
	video->params = video->endpoint == 2 ? *input : *output;
	return 0;
}

static int endpoint_start(void *opaque)
{
	struct video_endpoint *video = opaque;
	int ret = 0;

	if (video->endpoint != 1 &&
	    !(video->endpoint == 2 &&
	      bosc_video_backend_socket(video->group))) {
		ret = bosc_video_backend_session_start(
			video->group, video->endpoint == 3, video->params.width,
			video->params.height, video->params.session,
			video->params.format == VIRTIO_VIDEO_PIX_YUYV,
			&video->generation);
	}
	if (!ret) {
		video->active = true;
		video->frame = 0;
		video->next_frame = video->virtual_ns;
	}
	return ret;
}

static int endpoint_submit(void *opaque,
			   const struct virtio_video_host_buffer *buffer)
{
	struct video_endpoint *video = opaque;

	if (!video->active) {
		return -EPIPE;
	}
	if (video->count == 3) {
		return -EAGAIN;
	}
	video->pending[video->count++] = *buffer;
	return 0;
}

static int endpoint_drain(void *opaque)
{
	struct video_endpoint *video = opaque;

	if (video->count) {
		return -EAGAIN;
	}
	return video->endpoint == 2 &&
			       !bosc_video_backend_socket(video->group) ?
		       bosc_video_loop_drain(
			       bosc_video_backend_loop(video->group),
			       video->generation) :
		       0;
}

static void endpoint_cancel(void *opaque, uint64_t token)
{
	struct video_endpoint *video = opaque;
	unsigned index;

	if (video->socket_token == token) {
		bosc_video_socket_cancel(
			bosc_video_backend_socket(video->group));
		video->socket_token = 0;
	}
	for (index = 0; index < video->count; index++) {
		if (video->pending[index].token == token) {
			memmove(video->pending + index,
				video->pending + index + 1,
				(video->count - index - 1) *
					sizeof(video->pending[0]));
			video->count--;
			return;
		}
	}
}

static void endpoint_stop(void *opaque)
{
	struct video_endpoint *video = opaque;

	if (video->endpoint == 2 && bosc_video_backend_socket(video->group)) {
		bosc_video_socket_cancel(
			bosc_video_backend_socket(video->group));
		video->socket_token = 0;
	} else if (video->active && video->endpoint != 1) {
		bosc_video_backend_session_stop(video->group);
	}
	video->active = false;
	video->count = 0;
}

static int endpoint_reset(void *opaque, enum virtio_video_direction direction)
{
	endpoint_stop(opaque);
	return 0;
}

static const struct virtio_video_backend_ops endpoint_ops = {
	.configure = endpoint_configure,
	.start = endpoint_start,
	.submit = endpoint_submit,
	.drain = endpoint_drain,
	.cancel = endpoint_cancel,
	.stop = endpoint_stop,
	.reset_queue = endpoint_reset,
};

static int source_image(struct video_endpoint *video,
			struct virtio_video_host_buffer *buffer)
{
	size_t luma = (size_t)video->params.width * video->params.height;
	bool yuyv = video->params.format == VIRTIO_VIDEO_PIX_YUYV;
	uint8_t *raw = yuyv ? malloc(luma * 3 / 2) : buffer->data;
	int ret;

	if (!raw) {
		return -ENOMEM;
	}
	ret = bosc_video_source_nv12(raw,
				     yuyv ? luma * 3 / 2 : buffer->capacity,
				     video->params.width, video->params.height,
				     video->params.session, video->frame);

	if (!ret && yuyv) {
		unsigned row, column;

		for (row = 0; row < video->params.height; row++) {
			for (column = 0; column < video->params.width;
			     column += 2) {
				size_t pixel =
					row * video->params.width + column;
				size_t chroma = luma +
						row / 2 * video->params.width +
						column;

				buffer->data[2 * pixel] = raw[pixel];
				buffer->data[2 * pixel + 1] = raw[chroma];
				buffer->data[2 * pixel + 2] = raw[pixel + 1];
				buffer->data[2 * pixel + 3] = raw[chroma + 1];
			}
		}
	}
	if (yuyv) {
		free(raw);
	}
	return ret;
}

static int endpoint_poll(struct video_endpoint *video)
{
	while (video->running && video->active && video->count &&
	       video->event_count < VIDEO_EVENTS - 1) {
		struct virtio_video_host_buffer *buffer = video->pending;
		BoscVideoLoop *loop = bosc_video_backend_loop(video->group);
		BoscVideoImage image = { 0 };
		uint64_t timestamp = buffer->timestamp;
		size_t size = buffer->bytesused;
		int ret;

		if (video->endpoint == 1) {
			uint64_t now = video->virtual_ns;

			if (now < video->next_frame) {
				return 0;
			}
			ret = source_image(video, buffer);
			size = video->params.sizeimage;
			timestamp = (uint64_t)video->frame * 33333000;
			video->frame++;
			video->next_frame = now + 33333000;
		} else if (video->endpoint == 2) {
			BoscVideoSocket *connection =
				bosc_video_backend_socket(video->group);

			if (connection) {
				if (!video->socket_token) {
					BoscVideoSocketBuffer packet = {
						.data = buffer->data,
						.size = buffer->bytesused,
						.token = buffer->token,
						.timestamp = buffer->timestamp,
						.width = video->params.width,
						.height = video->params.height,
						.fourcc =
							video->params.format ==
									VIRTIO_VIDEO_PIX_YUYV ?
								0x56595559 :
								0x30385056,
					};

					ret = bosc_video_socket_submit(
						connection, &packet);
					if (!ret) {
						video->socket_token =
							buffer->token;
					}
					return ret == -EAGAIN ? 0 : ret;
				}
				uint64_t token;
				int status;

				ret = bosc_video_socket_event(connection,
							      &token, &status);
				if (ret == -EAGAIN) {
					return 0;
				}
				if (ret || token != video->socket_token ||
				    token != buffer->token) {
					return -EPROTO;
				}
				video->socket_token = 0;
				ret = status;
			} else {
				image = (BoscVideoImage){
					.data = buffer->data,
					.size = buffer->bytesused,
					.timestamp = buffer->timestamp,
				};
				ret = bosc_video_loop_tx(
					loop, video->generation, &image);
			}
		} else {
			ret = bosc_video_loop_rx(loop, video->generation,
						 &image);
			if (!ret) {
				size = image.size;
				timestamp = image.timestamp;
				if (size > buffer->capacity) {
					ret = -ENOSPC;
				} else {
					memcpy(buffer->data, image.data, size);
				}
				free(image.data);
			}
		}
		if (ret == -EAGAIN) {
			return 0;
		}
		queue_completion(video, buffer->token, ret, ret ? 0 : size,
				 timestamp, 0, false);
		memmove(video->pending, video->pending + 1,
			(--video->count) * sizeof(video->pending[0]));
		if (ret) {
			return ret;
		}
	}
	return 0;
}

static const struct virtio_video_backend_ops *
operations(struct video_endpoint *video)
{
	return video->endpoint ? &endpoint_ops :
				 bosc_video_bridge_backend_ops();
}

static void *context(struct video_endpoint *video)
{
	return video->endpoint ? (void *)video : &video->bridge;
}

static void clear_events(struct video_endpoint *video)
{
	video->event_head = video->event_count = 0;
}

static int video_write(struct virtio_backend *backend,
		       const struct virtio_backend_io *io)
{
	struct video_endpoint *video = backend->dev;
	const struct virtio_video_backend_ops *ops = operations(video);
	const struct virtio_video_request *request = io->buf;
	void *opaque = context(video);
	int ret;

	if (io->type == VIRTIO_BACKEND_IO_RUNTIME) {
		video->running = !!io->u.runtime.running;
		video->virtual_ns = io->u.runtime.virtual_ns;
		bosc_video_loop_pause(video->group->loop, !video->running);
		bosc_video_encoder_pause(video->group->encoder,
					 !video->running);
		return 0;
	}
	if (io->type != VIRTIO_BACKEND_IO_REQUEST || !request ||
	    io->len != sizeof(*request) ||
	    request->magic != VIRTIO_VIDEO_MESSAGE_MAGIC)
		return -EINVAL;
	if (request->type == VIDEO_CONFIGURE) {
		if (video->active || video->bridge.active)
			return -EBUSY;
		ret = ops->configure(opaque, &request->input, &request->output);
		if (!ret) {
			video->protocol_generation = request->generation;
			video->failed = false;
		}
		return ret;
	}
	if (request->type != VIDEO_STOP &&
	    request->generation != video->protocol_generation)
		return -ESTALE;
	switch (request->type) {
	case VIDEO_START:
		return ops->start(opaque);
	case VIDEO_SUBMIT:
		if (video->failed)
			return -EPIPE;
		return ops->submit(opaque, &request->buffer);
	case VIDEO_DRAIN:
		return ops->drain(opaque);
	case VIDEO_CANCEL:
		ops->cancel(opaque, request->buffer.token);
		/* Queued completion records remain valid; protocol rejects cancelled
         * tokens. They never own the host buffer after synchronous cancel. */
		return 0;
	case VIDEO_STOP:
		ops->stop(opaque);
		clear_events(video);
		video->protocol_generation = request->generation;
		video->failed = false;
		return 0;
	case VIDEO_RESET_QUEUE:
		return ops->reset_queue(opaque, request->buffer.direction);
	default:
		return -EINVAL;
	}
}

static int video_read(struct virtio_backend *backend,
		      struct virtio_backend_io *io)
{
	struct video_endpoint *video = backend->dev;
	int ret = -EAGAIN;

	if (!video->running)
		return -EAGAIN;
	if (!video->failed && video->event_count < VIDEO_EVENTS - 1) {
		if (video->endpoint && video->active) {
			ret = endpoint_poll(video);
		} else if (!video->endpoint && video->bridge.active) {
			BoscVideoEncodeEvent event;

			while (video->event_count < VIDEO_EVENTS - 1 &&
			       !(ret = bosc_video_encoder_event(
					 video->bridge.encoder,
					 video->bridge.generation, &event))) {
				uint32_t flags =
					event.output && !event.error ?
						(event.key_frame ?
							 VIRTIO_VIDEO_QUEUE_FLAG_KEY_FRAME :
							 VIRTIO_VIDEO_QUEUE_FLAG_P_FRAME) :
						0;

				queue_completion(video, event.token,
						 event.error, event.bytesused,
						 event.timestamp, flags, false);
			}
		}
		if (ret < 0 && ret != -EAGAIN) {
			video->failed = true;
			queue_completion(video, 0, ret, 0, 0, 0, true);
		}
	}
	if (!video->event_count)
		return -EAGAIN;
	*io = (struct virtio_backend_io){
		.type = VIRTIO_BACKEND_IO_REQUEST,
		.buf = &video->events[video->event_head],
		.len = sizeof(video->events[0]),
		.token = video->head_token,
	};
	return 0;
}

static int video_read_done(struct virtio_backend *backend, uint64_t token,
			   int consumed)
{
	struct video_endpoint *video = backend->dev;

	if (!video->event_count || token != video->head_token)
		return -ESTALE;
	if (consumed) {
		video->event_head = (video->event_head + 1) % VIDEO_EVENTS;
		video->event_count--;
		video->head_token = ++video->next_event;
	}
	return 0;
}

static void video_destroy(struct virtio_backend *backend)
{
	struct video_endpoint *video = backend->dev;
	struct video_group *group = video->group;

	/* Remove the callback target before waiting for any workers. */
	pthread_mutex_lock(&group->notify_lock);
	group->endpoints[video->endpoint] = NULL;
	pthread_mutex_unlock(&group->notify_lock);
	operations(video)->stop(context(video));
	free(video);
	group_unref(group);
}

static const struct virtio_backend_ops video_ops = {
	.write = video_write,
	.read = video_read,
	.read_done = video_read_done,
	.destroy = video_destroy,
};

static void group_destroy(struct virtio_backend *backend)
{
	group_unref(backend->dev);
}

static const struct virtio_backend_ops group_ops = { .destroy = group_destroy };

int virtio_backend_video_create(struct virtio_backend *backend,
				const struct virtio_backend_config *config)
{
	struct video_group *group;
	struct video_endpoint *video;
	struct virtio_backend *owner;
	unsigned role;

	if (config->type == VIRTIO_BACKEND_VIDEO_GROUP) {
		BoscVideoCodec *encode = bosc_video_codec_new(320, 240, true);
		BoscVideoCodec *decode = bosc_video_codec_new(320, 240, false);
		bool valid = encode && decode;

		bosc_video_codec_free(encode);
		bosc_video_codec_free(decode);
		if (!valid)
			return -ENODEV;
		group = calloc(1, sizeof(*group));
		if (!group)
			return -ENOMEM;
		if (pthread_mutex_init(&group->notify_lock, NULL)) {
			free(group);
			return -ENOMEM;
		}
		group->references = 1;
		group->loop = bosc_video_loop_new();
		group->encoder = bosc_video_encoder_new();
		if (config->u.video_group.socket_path)
			group->connection = bosc_video_socket_new(
				config->u.video_group.socket_path);
		if (!group->loop || !group->encoder ||
		    (config->u.video_group.socket_path && !group->connection)) {
			group_unref(group);
			return -ENODEV;
		}
		bosc_video_loop_set_notify(group->loop, group_notify, group);
		bosc_video_encoder_set_notify(group->encoder, group_notify,
					      group);
		if (group->connection)
			bosc_video_socket_set_notify(group->connection,
						     group_notify, group);
		backend->dev = group;
		backend->ops = &group_ops;
		return 0;
	}
	owner = config->u.video.group;
	role = config->u.video.role;
	if (!owner || owner->type != VIRTIO_BACKEND_VIDEO_GROUP || role > 3)
		return -EINVAL;
	group = owner->dev;
	video = calloc(1, sizeof(*video));
	if (!video)
		return -ENOMEM;
	video->backend = backend;
	video->group = group;
	video->endpoint = role;
	bosc_video_bridge_init(&video->bridge, group->encoder);
	pthread_mutex_lock(&group->notify_lock);
	if (group->endpoints[role]) {
		pthread_mutex_unlock(&group->notify_lock);
		free(video);
		return -EBUSY;
	}
	group->endpoints[role] = video;
	group->references++;
	pthread_mutex_unlock(&group->notify_lock);
	backend->dev = video;
	backend->ops = &video_ops;
	return 0;
}
