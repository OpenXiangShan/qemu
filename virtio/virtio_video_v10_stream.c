#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include "virtio_video_v10_stream.h"
#include "virtio_video_v10_wire.h"

enum command_state {
	COMMAND_FREE,
	COMMAND_QUEUED,
	COMMAND_ACTIVE,
	COMMAND_REPLY
};

struct stream_command {
	enum command_state state;
	uint64_t order;
	uint64_t reply_order;
	size_t length;
	size_t reply_length;
	uint32_t type, stream_id, queue, cookie;
	uint8_t bytes[VIRTIO_VIDEO_V10_COMMAND_SIZE];
	uint8_t reply[VIRTIO_VIDEO_V10_REPLY_SIZE];
};

struct stream_resource {
	size_t capacity;
	bool attached;
};

struct virtio_video_v10_stream {
	struct virtio_video_v10_stream_ops ops;
	struct virtio_video_backend_ops backend;
	void *opaque, *backend_opaque;
	struct virtio_video_resources *resources;
	struct virtio_video_params params[2];
	struct stream_resource attached[6];
	uint32_t counts[2];
	struct stream_command commands[VIRTIO_VIDEO_V10_COMMAND_LIMIT];
	uint64_t next_order, next_reply;
	enum virtio_video_profile profile;
	bool open, started, blocked, failed, configured;
};

static uint32_t get32(const uint8_t *bytes)
{
	return (uint32_t)bytes[0] | (uint32_t)bytes[1] << 8 |
	       (uint32_t)bytes[2] << 16 | (uint32_t)bytes[3] << 24;
}

static void put32(uint8_t *bytes, uint32_t value)
{
	bytes[0] = value;
	bytes[1] = value >> 8;
	bytes[2] = value >> 16;
	bytes[3] = value >> 24;
}

static void reply_header(struct stream_command *command, uint32_t flags)
{
	memset(command->reply, 0, sizeof(command->reply));
	put32(command->reply, command->type);
	put32(command->reply + 4, command->stream_id);
	put32(command->reply + 8, command->cookie);
	put32(command->reply + 12, flags);
	command->reply_length = 16;
}

static void finish(struct virtio_video_v10_stream *stream,
		   struct stream_command *command, uint32_t flags)
{
	if (!command->reply_length)
		reply_header(command, flags);
	else
		put32(command->reply + 12, flags);
	if (command->type == VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE &&
	    command->reply_length == 16) {
		virtio_video_v10_pack_resource_event(
			command->reply, sizeof(command->reply),
			command->stream_id, command->cookie,
			flags & VIRTIO_VIDEO_EVENT_FLAG_CANCELED ? -ECANCELED :
								   -EINVAL,
			command->queue == 2, 0, 0, 0);
		command->reply_length = 96;
	}
	command->state = COMMAND_REPLY;
	command->reply_order = stream->next_reply++;
}

static uint8_t *append_tlv(struct stream_command *command, uint32_t type,
			   uint32_t length)
{
	uint8_t *bytes;

	if (length > sizeof(command->reply) - command->reply_length - 8)
		return NULL;
	bytes = command->reply + command->reply_length;
	put32(bytes, type);
	put32(bytes + 4, length);
	command->reply_length += 8 + length;
	return bytes + 8;
}

static int dma_read(void *opaque, uint64_t address, void *bytes, size_t length)
{
	struct virtio_video_v10_stream *stream = opaque;

	return stream->ops.read(stream->opaque, address, bytes, length);
}

static int dma_write(void *opaque, uint64_t address, const void *bytes,
		     size_t length)
{
	struct virtio_video_v10_stream *stream = opaque;

	return stream->ops.write(stream->opaque, address, bytes, length);
}

static int resource_event(void *opaque,
			  const struct virtio_video_completion *completion)
{
	struct virtio_video_v10_stream *stream = opaque;
	unsigned int index;

	for (index = 0; index < VIRTIO_VIDEO_V10_COMMAND_LIMIT; index++) {
		struct stream_command *command = &stream->commands[index];
		int ret;

		if (command->state != COMMAND_ACTIVE ||
		    command->type != VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE ||
		    command->cookie != completion->cookie)
			continue;
		ret = virtio_video_v10_pack_resource_event(
			command->reply, sizeof(command->reply),
			command->stream_id, command->cookie, completion->status,
			command->queue == 2, completion->frame_flags,
			completion->timestamp, completion->bytesused);
		if (ret < 0)
			return ret;
		command->reply_length = ret;
		finish(stream, command, get32(command->reply + 12));
		return 0;
	}
	return -ESTALE;
}

static bool active_queue(struct virtio_video_v10_stream *stream, uint32_t queue,
			 uint64_t before)
{
	unsigned int index;

	for (index = 0; index < VIRTIO_VIDEO_V10_COMMAND_LIMIT; index++) {
		struct stream_command *command = &stream->commands[index];

		if (command->state == COMMAND_ACTIVE &&
		    command->queue == queue && command->order < before)
			return true;
	}
	return false;
}

static bool resource_pending(struct virtio_video_v10_stream *stream,
			     uint32_t queue, uint32_t resource,
			     struct stream_command *current)
{
	unsigned int index;

	for (index = 0; index < VIRTIO_VIDEO_V10_COMMAND_LIMIT; index++) {
		struct stream_command *command = &stream->commands[index];

		if (command != current && command->state >= COMMAND_ACTIVE &&
		    command->type == VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE &&
		    command->queue == queue &&
		    get32(command->bytes + 16) == resource)
			return true;
	}
	return false;
}

static void defaults(struct virtio_video_v10_stream *stream)
{
	stream->params[0] = (struct virtio_video_params){
		.width = 320,
		.height = 240,
		.format = VIRTIO_VIDEO_PIX_NV12,
		.sizeimage = 320 * 240 * 3 / 2,
	};
	stream->params[1] = (struct virtio_video_params){
		.width = 320,
		.height = 240,
		.format = VIRTIO_VIDEO_PIX_VP8,
		.sizeimage = VIRTIO_VIDEO_SIZE_LIMIT,
	};
	stream->counts[0] = stream->counts[1] = 3;
	stream->blocked = false;
	stream->configured = stream->profile == VIRTIO_VIDEO_PROFILE_ENCODER;
}

static void cancel_queue(struct virtio_video_v10_stream *stream, uint32_t queue)
{
	unsigned int index;

	for (index = 0; index < VIRTIO_VIDEO_V10_COMMAND_LIMIT; index++) {
		struct stream_command *command = &stream->commands[index];

		if (command->queue != queue)
			continue;
		if (command->state == COMMAND_REPLY &&
		    command->type == VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE) {
			virtio_video_v10_pack_resource_event(
				command->reply, sizeof(command->reply),
				command->stream_id, command->cookie, -ECANCELED,
				queue == 2, 0, 0, 0);
			continue;
		}
		if (command->state == COMMAND_ACTIVE &&
		    command->type == VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE) {
			uint32_t resource =
				(queue - 1) * 3 + get32(command->bytes + 16);

			virtio_video_resource_cancel(stream->resources,
						     resource);
		} else if (command->state == COMMAND_QUEUED ||
			   command->state == COMMAND_ACTIVE) {
			finish(stream, command,
			       VIRTIO_VIDEO_EVENT_FLAG_CANCELED);
		}
	}
	virtio_video_resources_flush(stream->resources);
}

static void close_stream(struct virtio_video_v10_stream *stream)
{
	stream->backend.stop(stream->backend_opaque);
	cancel_queue(stream, 1);
	cancel_queue(stream, 2);
	virtio_video_resources_reset(stream->resources);
	memset(stream->attached, 0, sizeof(stream->attached));
	stream->open = stream->started = stream->blocked = false;
}

static void raw_format_reply(struct stream_command *command,
			     const struct virtio_video_params *params)
{
	uint8_t *value = append_tlv(command, VIRTIO_VIDEO_TLV_RAW_FORMAT, 36);

	put32(value, 1);
	put32(value + 4, 0x3231564eU);
	put32(value + 16, params->width);
	put32(value + 20, params->height);
	put32(value + 24, 1);
	put32(value + 28, 1);
	put32(value + 32, 1);
}

static int detach(struct virtio_video_v10_stream *stream, unsigned int resource)
{
	int ret;

	if (resource_pending(stream, resource / 3 + 1, resource % 3, NULL))
		return -EBUSY;
	if (!stream->attached[resource].attached)
		return 0;
	ret = virtio_video_resource_destroy(stream->resources, resource);
	if (!ret)
		memset(&stream->attached[resource], 0,
		       sizeof(stream->attached[resource]));
	return ret;
}

static int parameters(struct virtio_video_v10_stream *stream,
		      struct stream_command *command)
{
	struct virtio_video_v10_tlv_view root, view;
	size_t cursor = 0, nested = 0;
	uint32_t queue, base, type;
	uint8_t *value;
	int ret;
	unsigned int index;
	bool get = command->type == VIRTIO_VIDEO_CMD_STREAM_GET_PARAMS;

	if (stream->profile != VIRTIO_VIDEO_PROFILE_ENCODER &&
	    command->length == 48 &&
	    get32(command->bytes + 16) == BOSC_VIDEO_TLV_FORMAT &&
	    get32(command->bytes + 20) == 24 && !get) {
		uint32_t format = get32(command->bytes + 24);
		uint32_t width = get32(command->bytes + 28);
		uint32_t height = get32(command->bytes + 32);
		uint32_t session = get32(command->bytes + 36);
		size_t size =
			format == VIRTIO_VIDEO_PIX_VP8 ?
				VIRTIO_VIDEO_SIZE_LIMIT :
				(size_t)width * height *
					(format == VIRTIO_VIDEO_PIX_NV12 ? 3 :
									   4) /
					2;

		if (stream->started ||
		    get32(command->bytes + 40) != BOSC_VIDEO_VERSION ||
		    get32(command->bytes + 44) ||
		    !((width == 320 && height == 240) ||
		      (width == 640 && height == 480)) ||
		    (format != VIRTIO_VIDEO_PIX_YUYV &&
		     format !=
			     (stream->profile == VIRTIO_VIDEO_PROFILE_CAPTURE ?
				      VIRTIO_VIDEO_PIX_NV12 :
				      VIRTIO_VIDEO_PIX_VP8)))
			return -EINVAL;
		for (index = 0; index < 6; index++)
			if (stream->attached[index].attached)
				return -EBUSY;
		stream->params[0] = stream->params[1] =
			(struct virtio_video_params){
				.width = width,
				.height = height,
				.format = format,
				.sizeimage = size,
				.session = session,
			};
		stream->configured = true;
		reply_header(command, 0);
		memcpy(append_tlv(command, BOSC_VIDEO_TLV_FORMAT, 24),
		       command->bytes + 24, 24);
		return 0;
	}

	ret = virtio_video_v10_next_tlv(command->bytes + 16,
					command->length - 16, &cursor, &root);
	if (ret || cursor != command->length - 16 ||
	    (root.type != VIRTIO_VIDEO_TLV_RAW_SET &&
	     root.type != VIRTIO_VIDEO_TLV_CODED_SET) ||
	    (get && root.length))
		return -EINVAL;
	queue = root.type == VIRTIO_VIDEO_TLV_RAW_SET ? 0 : 1;
	base = queue * 3;
	if (!get) {
		size_t estimated = 24, check_cursor = 0;

		while (!(ret = virtio_video_v10_next_tlv(
				 root.value, root.length, &check_cursor,
				 &view))) {
			size_t size =
				view.type == VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES ?
					8 :
					view.length;

			if (estimated > VIRTIO_VIDEO_V10_REPLY_SIZE - 8 ||
			    size > VIRTIO_VIDEO_V10_REPLY_SIZE - estimated - 8)
				return -E2BIG;
			estimated += 8 + size;
		}
		if (ret != 1)
			return ret;
	}
	reply_header(command, 0);
	append_tlv(command, root.type, 0);
	if (get) {
		if (!queue)
			raw_format_reply(command, &stream->params[0]);
		else
			put32(append_tlv(command, VIRTIO_VIDEO_TLV_CODED_FORMAT,
					 4),
			      5);
		type = queue ? VIRTIO_VIDEO_TLV_CODED_RESOURCES :
			       VIRTIO_VIDEO_TLV_RAW_RESOURCES;
		put32(append_tlv(command, type, 4), stream->counts[queue]);
		for (index = 0; index < 3; index++)
			if (stream->attached[base + index].attached)
				put32(append_tlv(
					      command,
					      VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES,
					      8),
				      index);
		goto out;
	}
	while (!(ret = virtio_video_v10_next_tlv(root.value, root.length,
						 &nested, &view))) {
		if (stream->profile != VIRTIO_VIDEO_PROFILE_ENCODER &&
		    (view.type == VIRTIO_VIDEO_TLV_RAW_FORMAT ||
		     view.type == VIRTIO_VIDEO_TLV_CODED_FORMAT)) {
			ret = -EOPNOTSUPP;
			goto out;
		}
		switch (view.type) {
		case VIRTIO_VIDEO_TLV_RAW_FORMAT: {
			uint32_t width, height;

			if (queue || view.length != 36 ||
			    get32(view.value) != 1 ||
			    get32(view.value + 4) != 0x3231564eU ||
			    get32(view.value + 8) || get32(view.value + 12) ||
			    get32(view.value + 24) != 1 ||
			    get32(view.value + 28) != 1 ||
			    get32(view.value + 32) != 1) {
				ret = -EINVAL;
				goto out;
			}
			width = get32(view.value + 16);
			height = get32(view.value + 20);
			if (!((width == 320 && height == 240) ||
			      (width == 640 && height == 480))) {
				ret = -EINVAL;
				goto out;
			}
			if (width != stream->params[0].width &&
			    (active_queue(stream, 1, UINT64_MAX) ||
			     active_queue(stream, 2, UINT64_MAX))) {
				command->reply_length = 0;
				return -EAGAIN;
			}
			if (width != stream->params[0].width &&
			    stream->started) {
				ret = -EBUSY;
				goto out;
			}
			for (index = 0; index < 3; index++) {
				if (stream->attached[index].attached &&
				    stream->attached[index].capacity <
					    (size_t)width * height * 3 / 2) {
					ret = -ENOSPC;
					goto out;
				}
			}
			stream->params[0].width = stream->params[1].width =
				width;
			stream->params[0].height = stream->params[1].height =
				height;
			stream->params[0].sizeimage = width * height * 3 / 2;
			raw_format_reply(command, &stream->params[0]);
			break;
		}
		case VIRTIO_VIDEO_TLV_CODED_FORMAT:
			if (!queue || view.length != 4 ||
			    get32(view.value) != 5) {
				ret = -EINVAL;
				goto out;
			}
			put32(append_tlv(command, view.type, 4), 5);
			break;
		case VIRTIO_VIDEO_TLV_CODED_RESOURCES:
		case VIRTIO_VIDEO_TLV_RAW_RESOURCES: {
			uint32_t count;

			if (view.type !=
				    (queue ? VIRTIO_VIDEO_TLV_CODED_RESOURCES :
					     VIRTIO_VIDEO_TLV_RAW_RESOURCES) ||
			    view.length != 4 ||
			    (count = get32(view.value)) > 3) {
				ret = -EINVAL;
				goto out;
			}
			for (index = count; index < 3; index++) {
				ret = detach(stream, base + index);
				if (ret)
					goto out;
			}
			stream->counts[queue] = count;
			put32(append_tlv(command, view.type, 4), count);
			break;
		}
		case VIRTIO_VIDEO_TLV_RESOURCE_GUEST_PAGES: {
			struct virtio_video_v10_guest_pages pages;
			uint32_t resource;

			ret = virtio_video_v10_parse_guest_pages(
				view.value, view.length, 1, 4096, &pages);
			if (ret)
				goto out;
			if (pages.resource_id >= stream->counts[queue] ||
			    pages.capacity < stream->params[queue].sizeimage) {
				ret = -ENOSPC;
				goto out;
			}
			resource = base + pages.resource_id;
			ret = detach(stream, resource);
			if (ret)
				goto out;
			ret = virtio_video_resource_create(
				stream->resources, resource,
				queue ? VIRTIO_VIDEO_HOST_WRITE :
					VIRTIO_VIDEO_HOST_READ,
				pages.segments, pages.count, pages.capacity);
			if (ret)
				goto out;
			stream->attached[resource] = (struct stream_resource){
				.attached = true,
				.capacity = pages.capacity,
			};
			value = append_tlv(command, view.type, 8);
			put32(value, pages.resource_id);
			break;
		}
		default:
			ret = -EOPNOTSUPP;
			goto out;
		}
	}
out:
	put32(command->reply + 20, command->reply_length - 24);
	return ret == 1 ? 0 : ret;
}

static int queue_resource(struct virtio_video_v10_stream *stream,
			  struct stream_command *command)
{
	struct virtio_video_v10_resource_request request;
	uint32_t resource, queue = command->queue - 1;
	size_t size = 0;
	int ret;

	if (!stream->configured || command->queue < 1 || command->queue > 2 ||
	    command->length != 96)
		return -EINVAL;
	if ((stream->profile == VIRTIO_VIDEO_PROFILE_CAPTURE &&
	     command->queue != 2) ||
	    (stream->profile == VIRTIO_VIDEO_PROFILE_TX && command->queue != 1))
		return -EINVAL;
	if (command->queue == 2 && stream->blocked)
		return -EAGAIN;
	resource = get32(command->bytes + 16);
	if (resource >= stream->counts[queue])
		return -EINVAL;
	if (resource_pending(stream, command->queue, resource, command))
		return -EBUSY;
	resource += queue * 3;
	if (!stream->attached[resource].attached)
		return -ENOENT;
	ret = virtio_video_v10_parse_resource_queue(
		command->bytes, command->length, 1,
		queue || stream->profile != VIRTIO_VIDEO_PROFILE_ENCODER ? 1 :
									   2,
		stream->attached[resource].capacity, &request);
	if (ret)
		return ret;
	if (!queue && stream->profile == VIRTIO_VIDEO_PROFILE_TX) {
		size = request.data_sizes[0];
		if (request.offsets[0] || !size ||
		    size > stream->params[0].sizeimage ||
		    (stream->params[0].format == VIRTIO_VIDEO_PIX_YUYV &&
		     size != stream->params[0].sizeimage))
			return -EINVAL;
	} else if (!queue) {
		size_t luma =
			stream->params[0].width * stream->params[0].height;

		if (request.offsets[0] || request.offsets[1] != luma ||
		    request.data_sizes[0] != luma ||
		    request.data_sizes[1] != luma / 2)
			return -EINVAL;
		size = luma * 3 / 2;
	}
	if (!stream->started) {
		ret = stream->backend.configure(stream->backend_opaque,
						&stream->params[0],
						&stream->params[1]);
		if (!ret)
			ret = stream->backend.start(stream->backend_opaque);
		if (ret)
			return ret;
		stream->started = true;
	}
	ret = virtio_video_resource_submit(stream->resources, resource,
					   command->cookie, request.timestamp,
					   size);
	if (!ret)
		command->state = COMMAND_ACTIVE;
	return ret;
}

static int run_command(struct virtio_video_v10_stream *stream,
		       struct stream_command *command)
{
	int ret = 0;

	if (command->stream_id || command->queue > 2)
		return -EINVAL;
	if (command->type == VIRTIO_VIDEO_CMD_STREAM_OPEN) {
		if (stream->failed)
			return -EAGAIN;
		if (stream->open || command->queue || command->length != 20 ||
		    get32(command->bytes + 16) != 1)
			return -EINVAL;
		defaults(stream);
		stream->open = true;
		return 0;
	}
	if (!stream->open)
		return -EPIPE;
	switch (command->type) {
	case VIRTIO_VIDEO_CMD_STREAM_CLOSE:
		if (command->queue || command->length != 16)
			return -EINVAL;
		close_stream(stream);
		break;
	case VIRTIO_VIDEO_CMD_STREAM_SET_PARAMS:
	case VIRTIO_VIDEO_CMD_STREAM_GET_PARAMS:
		return parameters(stream, command);
	case VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE:
		return queue_resource(stream, command);
	case VIRTIO_VIDEO_CMD_STREAM_UNBLOCK:
		if (command->queue || command->length != 16 || !stream->blocked)
			return -EINVAL;
		stream->blocked = false;
		break;
	case VIRTIO_VIDEO_CMD_STREAM_QUEUE_RESET: {
		uint32_t queue;

		if (command->queue || command->length != 20 ||
		    (queue = get32(command->bytes + 16)) < 1 || queue > 2)
			return -EINVAL;
		if (stream->started) {
			if (!stream->backend.reset_queue)
				return -EOPNOTSUPP;
			ret = stream->backend.reset_queue(
				stream->backend_opaque,
				queue == 1 ? VIRTIO_VIDEO_HOST_READ :
					     VIRTIO_VIDEO_HOST_WRITE);
			if (ret)
				return ret;
		}
		cancel_queue(stream, queue);
		if (stream->profile != VIRTIO_VIDEO_PROFILE_ENCODER)
			stream->started = false;
		break;
	}
	case VIRTIO_VIDEO_CMD_STREAM_DRAIN:
		if (command->queue != 1 || command->length != 16)
			return -EINVAL;
		if (active_queue(stream, 1, command->order))
			return -EAGAIN;
		return stream->started ?
			       stream->backend.drain(stream->backend_opaque) :
			       0;
	default:
		ret = -EOPNOTSUPP;
	}
	return ret;
}

int virtio_video_v10_stream_command(struct virtio_video_v10_stream *stream,
				    const uint8_t *bytes, size_t length)
{
	struct stream_command *free_command = NULL;
	uint32_t cookie;
	unsigned int index;

	if (!stream || !bytes || length < 16 ||
	    length > VIRTIO_VIDEO_V10_COMMAND_SIZE)
		return -EINVAL;
	if (stream->next_order == UINT64_MAX ||
	    stream->next_reply == UINT64_MAX)
		return -EOVERFLOW;
	cookie = get32(bytes + 12);
	for (index = 0; index < VIRTIO_VIDEO_V10_COMMAND_LIMIT; index++) {
		struct stream_command *command = &stream->commands[index];

		if (command->state == COMMAND_FREE)
			free_command = command;
		else if (command->cookie == cookie)
			return -EEXIST;
	}
	if (!free_command)
		return -EAGAIN;
	memset(free_command, 0, sizeof(*free_command));
	free_command->state = COMMAND_QUEUED;
	free_command->order = stream->next_order++;
	free_command->type = get32(bytes);
	free_command->stream_id = get32(bytes + 4);
	free_command->queue = get32(bytes + 8);
	free_command->cookie = cookie;
	free_command->length = length;
	memcpy(free_command->bytes, bytes, length);
	return 0;
}

int virtio_video_v10_stream_poll(struct virtio_video_v10_stream *stream)
{
	unsigned int pass, index, queue;
	int ret, completed = 0;

	if (!stream)
		return -EINVAL;
	ret = virtio_video_resources_flush(stream->resources);
	if (ret < 0)
		return ret;
	for (pass = 0; pass < VIRTIO_VIDEO_V10_COMMAND_LIMIT; pass++) {
		bool progress = false;

		for (queue = 0; queue < 3; queue++) {
			struct stream_command *next = NULL;

			for (index = 0; index < VIRTIO_VIDEO_V10_COMMAND_LIMIT;
			     index++) {
				struct stream_command *command =
					&stream->commands[index];

				if (command->state == COMMAND_QUEUED &&
				    (command->queue == queue ||
				     (queue == 0 && command->queue > 2)) &&
				    (!next || command->order < next->order))
					next = command;
			}
			if (!next)
				continue;
			if (queue &&
			    next->type !=
				    VIRTIO_VIDEO_CMD_STREAM_RESOURCE_QUEUE &&
			    active_queue(stream, queue, next->order))
				continue;
			ret = run_command(stream, next);
			if (ret == -EAGAIN)
				continue;
			if (ret || next->state == COMMAND_QUEUED)
				finish(stream, next,
				       ret ? VIRTIO_VIDEO_EVENT_FLAG_ERROR : 0);
			progress = true;
		}
		if (!progress)
			break;
	}
	for (;;) {
		struct stream_command *next = NULL;

		for (index = 0; index < VIRTIO_VIDEO_V10_COMMAND_LIMIT;
		     index++) {
			struct stream_command *command =
				&stream->commands[index];

			if (command->state == COMMAND_REPLY &&
			    (!next || command->reply_order < next->reply_order))
				next = command;
		}
		if (!next) {
			if (stream->failed) {
				uint8_t bytes[16] = { 0 };

				put32(bytes, VIRTIO_VIDEO_CMD_STREAM_CLOSE);
				put32(bytes + 12,
				      VIRTIO_VIDEO_EVENT_FLAG_ERROR |
					      VIRTIO_VIDEO_EVENT_FLAG_STANDALONE);
				ret = stream->ops.event(stream->opaque, bytes,
							sizeof(bytes));
				if (ret)
					return ret;
				stream->failed = false;
				completed++;
			}
			return completed;
		}
		ret = stream->ops.event(stream->opaque, next->reply,
					next->reply_length);
		if (ret)
			return ret;
		next->state = COMMAND_FREE;
		completed++;
	}
}

int virtio_video_v10_stream_complete(struct virtio_video_v10_stream *stream,
				     uint64_t token, int status,
				     size_t bytesused, uint64_t timestamp,
				     uint32_t frame_flags)
{
	return stream ? virtio_video_resource_complete_flags(
				stream->resources, token, status, bytesused,
				timestamp, frame_flags) :
			-EINVAL;
}

struct virtio_video_resources *
virtio_video_v10_stream_resources(struct virtio_video_v10_stream *stream)
{
	return stream ? stream->resources : NULL;
}

int virtio_video_v10_stream_profile(struct virtio_video_v10_stream *stream,
				    enum virtio_video_profile profile)
{
	if (!stream || stream->open || profile > VIRTIO_VIDEO_PROFILE_TX)
		return -EINVAL;
	stream->profile = profile;
	return 0;
}

void virtio_video_v10_stream_reset(struct virtio_video_v10_stream *stream)
{
	if (!stream)
		return;
	virtio_video_resources_reset(stream->resources);
	memset(stream->commands, 0, sizeof(stream->commands));
	memset(stream->attached, 0, sizeof(stream->attached));
	stream->open = stream->started = stream->blocked = stream->failed =
		false;
	defaults(stream);
}

void virtio_video_v10_stream_abort(struct virtio_video_v10_stream *stream)
{
	if (stream && stream->open) {
		close_stream(stream);
		stream->failed = true;
	}
}

void virtio_video_v10_stream_destroy(struct virtio_video_v10_stream *stream)
{
	if (!stream)
		return;
	virtio_video_resources_destroy(stream->resources);
	free(stream);
}

struct virtio_video_v10_stream *virtio_video_v10_stream_create(
	const struct virtio_video_v10_stream_ops *ops, void *opaque,
	const struct virtio_video_backend_ops *backend, void *backend_opaque)
{
	static const struct virtio_video_resource_ops resource_ops = {
		.read = dma_read,
		.write = dma_write,
		.event = resource_event,
	};
	struct virtio_video_v10_stream *stream;

	if (!ops || !ops->read || !ops->write || !ops->event || !backend ||
	    !backend->configure || !backend->start || !backend->submit ||
	    !backend->drain || !backend->cancel || !backend->stop)
		return NULL;
	stream = calloc(1, sizeof(*stream));
	if (!stream)
		return NULL;
	stream->ops = *ops;
	stream->backend = *backend;
	stream->opaque = opaque;
	stream->backend_opaque = backend_opaque;
	stream->resources = virtio_video_resources_create(
		&resource_ops, stream, backend, backend_opaque);
	if (!stream->resources) {
		free(stream);
		return NULL;
	}
	defaults(stream);
	stream->next_order = stream->next_reply = 1;
	return stream;
}
