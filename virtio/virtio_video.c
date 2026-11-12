#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include "virtio_video.h"
#include "virtio_video_v10_stream.h"
#include "virtio_video_v10_queue.h"
#include "virtio_video_v10_wire.h"
#include "virtio_mmio.h"
#include "virtio_config.h"
#include "utils.h"
#include "virtio_backend.h"
#include "bosc_video_v10_caps.h"

#define VIDEO_QUEUE_SIZE 128U

/* Unique across transports and resets, including a backend handle reused by
 * a new protocol device. Resource tokens remain private to each transport. */
static uint64_t next_generation;

static uint64_t new_generation(void)
{
	return __atomic_add_fetch(&next_generation, 1, __ATOMIC_RELAXED);
}

struct video_device {
	struct virtio_device *dev;
	struct virtio_queue queues[2];
	struct virtio_video_v10_stream *stream;
	uint8_t *caps;
	size_t caps_length;
	uint32_t queue_sizes[2];
	bool ready;
	bool backend_failed;
	bool pending;
	uint16_t pending_head;
	uint32_t pending_used;
	enum virtio_video_profile profile;
	uint64_t generation;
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

static int read_dma(void *opaque, uint64_t address, void *bytes, size_t length)
{
	struct video_device *video = opaque;

	return libvirtio_gphys_read(video->dev, address, bytes, length) ==
			       (int)length ?
		       0 :
		       -EIO;
}

static int write_dma(void *opaque, uint64_t address, const void *bytes,
		     size_t length)
{
	struct video_device *video = opaque;

	return libvirtio_gphys_write(video->dev, address, (void *)bytes,
				     length) == (int)length ?
		       0 :
		       -EIO;
}

static int event(void *opaque, const uint8_t *bytes, size_t length)
{
	struct video_device *video = opaque;

	if (!video->queues[1].desc_count)
		return -EAGAIN;
	return virtio_video_v10_eventq_send(video->dev, &video->queues[1], 1,
					    bytes, length);
}

static int publish(struct video_device *video)
{
	struct virtio_queue *queue = &video->queues[0];

	if (virtio_queue_set_used_elem_checked(queue, video->pending_head,
					       video->pending_used))
		return -EAGAIN;
	video->pending = false;
	if (virtio_queue_should_signal(queue) && video->dev->vn &&
	    video->dev->vn->notify)
		video->dev->vn->notify(video->dev, 0);
	return 0;
}

static int command_step(struct video_device *video)
{
	struct virtio_queue *queue = &video->queues[0];
	struct virtio_iovec iov[VIRTIO_QUEUE_MAX_DESC];
	uint8_t bytes[VIRTIO_VIDEO_V10_COMMAND_SIZE];
	uint32_t count = 0, total = 0, length = 0;
	uint32_t index, first_write = UINT32_MAX;
	uint16_t head;
	int ret;

	if (video->pending)
		return publish(video);
	if (!queue->desc_count || !virtio_queue_available(queue))
		return -EAGAIN;
	ret = virtio_queue_pop_checked(queue, &head);
	if (ret)
		return -EAGAIN;
	ret = virtio_queue_get_head_iovec(queue, head, iov, &count, &total,
					  NULL);
	if (ret == VIRTIO_EFAIL)
		goto retry;
	if (ret)
		goto malformed;
	for (index = 0; index < count; index++) {
		if (iov[index].flags) {
			if (first_write == UINT32_MAX)
				first_write = index;
			continue;
		}
		if (first_write != UINT32_MAX ||
		    iov[index].len > sizeof(bytes) - length)
			goto malformed;
		if (iov[index].len && read_dma(video, iov[index].addr,
					       bytes + length, iov[index].len))
			goto retry;
		length += iov[index].len;
	}
	if (length == 4 && get32(bytes) == VIRTIO_VIDEO_CMD_DEVICE_QUERY_CAPS) {
		queue->last_avail_idx--;
		return virtio_video_v10_query_caps_step(
			video->dev, queue, 0, video->caps, video->caps_length);
	} else {
		ret = virtio_video_v10_stream_command(video->stream, bytes,
						      length);
		if (ret == -EAGAIN)
			goto retry;
		video->pending_used = 0;
	}
	video->pending = true;
	video->pending_head = head;
	return publish(video);
malformed:
	video->pending_used = 0;
	video->pending = true;
	video->pending_head = head;
	return publish(video);
retry:
	queue->last_avail_idx--;
	return -EAGAIN;
}

static void poll_stream(struct video_device *video)
{
	int ret = virtio_video_v10_stream_poll(video->stream);

	/* Preserve already completed results while eventq is exhausted. Abort
	 * only after those replies have been delivered, then cancel active work.
	 * This also defers all backend writes until after read_done(). */
	if ((video->backend_failed && ret >= 0) ||
	    (ret < 0 && ret != -EAGAIN)) {
		video->backend_failed = false;
		virtio_video_v10_stream_abort(video->stream);
		virtio_video_v10_stream_poll(video->stream);
	}
}

static void process(void *opaque)
{
	struct video_device *video = opaque;
	unsigned int budget;

	if (!video || !video->stream || !video->ready)
		return;
	poll_stream(video);
	for (budget = 0; budget < VIDEO_QUEUE_SIZE; budget++) {
		if (command_step(video))
			break;
		poll_stream(video);
	}
}

static uint64_t features(struct virtio_device *dev)
{
	struct video_device *video = dev->emu_data;

	return (1ULL << VMM_VIRTIO_F_VERSION_1) |
	       (1ULL << VMM_VIRTIO_RING_F_EVENT_IDX) |
	       (video->profile ? 0 : (1ULL << VIRTIO_VIDEO_F_ENCODER)) |
	       (1ULL << VIRTIO_VIDEO_F_RESOURCE_GUEST_PAGES) |
	       (1ULL << VIRTIO_VIDEO_F_RESOURCE_NON_CONTIG);
}

static void set_features(struct virtio_device *dev, uint32_t select,
			 uint32_t value)
{
	(void)dev;
	(void)select;
	(void)value;
}

static int init_queue(struct virtio_device *dev, uint32_t number,
		      uint32_t page_size, uint32_t align, uint32_t pfn)
{
	(void)dev;
	(void)number;
	(void)page_size;
	(void)align;
	(void)pfn;
	return -EINVAL;
}

static int init_address(struct virtio_device *dev, uint32_t number,
			uint64_t desc, uint64_t avail, uint64_t used,
			uint32_t size)
{
	struct video_device *video = dev->emu_data;

	if (number >= 2 || !size || size > VIDEO_QUEUE_SIZE ||
	    (size & (size - 1)))
		return -EINVAL;
	return virtio_queue_setup_addr(dev, &video->queues[number], desc, avail,
				       used, size);
}

static void reset_queue(struct virtio_device *dev, uint32_t number)
{
	struct video_device *video = dev->emu_data;

	if (number < 2)
		my_virtio_queue_reset(&video->queues[number]);
	virtio_video_v10_stream_reset(video->stream);
	video->pending = false;
}

static int pfn_queue(struct virtio_device *dev, uint32_t number)
{
	(void)dev;
	(void)number;
	return 0;
}

static int size_queue(struct virtio_device *dev, uint32_t number)
{
	struct video_device *video = dev->emu_data;

	return number < 2 ? video->queue_sizes[number] : 0;
}

static int set_size(struct virtio_device *dev, uint32_t number, int size)
{
	struct video_device *video = dev->emu_data;

	if (number >= 2 || size <= 0 || size > VIDEO_QUEUE_SIZE ||
	    (size & (size - 1)))
		return -EINVAL;
	video->queue_sizes[number] = size;
	return size;
}

static int notify(struct virtio_device *dev, uint32_t number)
{
	(void)dev;
	return number < 2 ? 0 : -EINVAL;
}

static int reset(struct virtio_device *dev)
{
	struct video_device *video = dev->emu_data;

	video->ready = video->pending = video->backend_failed = false;
	virtio_video_v10_stream_reset(video->stream);
	reset_queue(dev, 0);
	reset_queue(dev, 1);
	video->queue_sizes[0] = video->queue_sizes[1] = VIDEO_QUEUE_SIZE;
	return 0;
}

static void status_changed(struct virtio_device *dev, uint32_t status)
{
	struct video_device *video = dev->emu_data;

	video->ready = !!(status & VMM_VIRTIO_CONFIG_S_DRIVER_OK);
}

static int config_read(struct virtio_device *dev, uint32_t offset,
		       void *destination, uint32_t length)
{
	struct video_device *video = dev->emu_data;
	uint8_t bytes[12];

	if (offset > sizeof(bytes) || length > sizeof(bytes) - offset)
		return -EINVAL;
	put32(bytes, 1);
	put32(bytes + 4, video->caps_length);
	put32(bytes + 8, video->profile ? BOSC_VIDEO_VERSION : 0);
	memcpy(destination, bytes + offset, length);
	return 0;
}

static int config_write(struct virtio_device *dev, uint32_t offset,
			void *source, uint32_t length)
{
	(void)dev;
	(void)offset;
	(void)source;
	(void)length;
	return -EINVAL;
}

/* All backend calls pass through the generic embedding callback. */
static int backend_request(struct video_device *video,
			   struct virtio_video_request *request)
{
	struct virtio_mmio_dev *mmio =
		container_of(video->dev, struct virtio_mmio_dev, dev);
	struct virtio_backend_io io = {
		.type = VIRTIO_BACKEND_IO_REQUEST,
		.buf = request,
		.len = sizeof(*request),
	};

	request->magic = VIRTIO_VIDEO_MESSAGE_MAGIC;
	request->generation = video->generation;
	return mmio->ops->backend_write(&io, mmio->priv);
}

static int backend_configure(void *opaque,
			     const struct virtio_video_params *input,
			     const struct virtio_video_params *output)
{
	struct virtio_video_request request = {
		.type = VIDEO_CONFIGURE,
		.input = *input,
		.output = *output,
	};

	return backend_request(opaque, &request);
}

static int backend_start(void *opaque)
{
	struct virtio_video_request request = { .type = VIDEO_START };

	return backend_request(opaque, &request);
}

static int backend_submit(void *opaque,
			  const struct virtio_video_host_buffer *buffer)
{
	struct virtio_video_request request = { .type = VIDEO_SUBMIT,
						.buffer = *buffer };

	return backend_request(opaque, &request);
}

static int backend_drain(void *opaque)
{
	struct virtio_video_request request = { .type = VIDEO_DRAIN };

	return backend_request(opaque, &request);
}

static void backend_cancel(void *opaque, uint64_t token)
{
	struct virtio_video_request request = { .type = VIDEO_CANCEL,
						.buffer.token = token };

	backend_request(opaque, &request);
}

static void backend_stop(void *opaque)
{
	struct video_device *video = opaque;
	struct virtio_video_request request = { .type = VIDEO_STOP };

	/* Invalidates records already borrowed by an embedding device thread. */
	video->generation = new_generation();
	backend_request(video, &request);
}

static int backend_reset_queue(void *opaque,
			       enum virtio_video_direction direction)
{
	struct virtio_video_request request = {
		.type = VIDEO_RESET_QUEUE,
		.buffer.direction = direction,
	};

	return backend_request(opaque, &request);
}

static const struct virtio_video_backend_ops backend_ops = {
	.configure = backend_configure,
	.start = backend_start,
	.submit = backend_submit,
	.drain = backend_drain,
	.cancel = backend_cancel,
	.stop = backend_stop,
	.reset_queue = backend_reset_queue,
};

static int receive(void *bytes, int length, void *opaque)
{
	struct video_device *video = opaque;
	struct virtio_video_backend_completion completion;
	int ret;

	if (!bytes || length != sizeof(completion))
		return -EINVAL;
	memcpy(&completion, bytes, sizeof(completion));
	if (completion.magic != VIRTIO_VIDEO_MESSAGE_MAGIC)
		return -EINVAL;
	/* Stale and duplicate records are consumed so they cannot wedge read(). */
	if (completion.generation != video->generation)
		return length;
	if (completion.fatal) {
		video->backend_failed = true;
		return length;
	}
	ret = virtio_video_resource_complete_flags(
		virtio_video_v10_stream_resources(video->stream),
		completion.resource_token, completion.status,
		completion.bytesused, completion.timestamp,
		completion.frame_flags);
	return !ret || ret == -ESTALE ? length : ret;
}

static int connect(struct virtio_device *dev, struct virtio_emulator *emulator)
{
	struct virtio_mmio_dev *mmio =
		container_of(dev, struct virtio_mmio_dev, dev);
	struct video_device *video = calloc(1, sizeof(*video));

	if (!video)
		return -ENOMEM;
	if (!mmio->ops || !mmio->ops->backend_write) {
		free(video);
		return -EINVAL;
	}
	video->profile = emulator->id_table[0].type == BOSC_VIDEO_CAPTURE_ID ?
				 VIRTIO_VIDEO_PROFILE_CAPTURE :
			 emulator->id_table[0].type == BOSC_VIDEO_TX_ID ?
				 VIRTIO_VIDEO_PROFILE_TX :
				 VIRTIO_VIDEO_PROFILE_ENCODER;
	video->dev = dev;
	video->queue_sizes[0] = video->queue_sizes[1] = VIDEO_QUEUE_SIZE;
	video->generation = new_generation();
	video->caps_length = video->profile ? 8 : BOSC_VIDEO_V10_CAPS_LENGTH;
	video->caps = calloc(1, video->caps_length);
	if (!video->caps) {
		free(video);
		return -ENOMEM;
	}
	if (!video->profile)
		bosc_video_v10_encode_caps(video->caps, video->caps_length);
	{
		static const struct virtio_video_v10_stream_ops stream_ops = {
			.read = read_dma,
			.write = write_dma,
			.event = event,
		};

		video->stream = virtio_video_v10_stream_create(
			&stream_ops, video, &backend_ops, video);
	}
	if (!video->stream) {
		free(video->caps);
		free(video);
		return -ENOMEM;
	}
	virtio_video_v10_stream_profile(video->stream, video->profile);
	dev->emu_data = video;
	mmio->cb.receive = receive;
	mmio->cb.process_req = process;
	mmio->cb.data = video;
	return 0;
}

static void disconnect(struct virtio_device *dev)
{
	struct video_device *video = dev->emu_data;

	if (!video)
		return;
	virtio_video_v10_stream_destroy(video->stream);
	free(video->caps);
	free(video);
	dev->emu_data = NULL;
}

static struct virtio_device_id ids[] = {
	{ .type = VIRTIO_VIDEO_V10_DEVICE_ID },
	{ 0 },
};

static struct virtio_emulator emulator = {
	.name = VIRTIO_EMU_NAME_VIDEO,
	.id_table = ids,
	.get_host_features = features,
	.set_guest_features = set_features,
	.init_vq = init_queue,
	.init_vq_addr = init_address,
	.reset_vq = reset_queue,
	.get_pfn_vq = pfn_queue,
	.get_size_vq = size_queue,
	.set_size_vq = set_size,
	.notify_vq = notify,
	.status_changed = status_changed,
	.read_config = config_read,
	.write_config = config_write,
	.reset = reset,
	.connect = connect,
	.disconnect = disconnect,
};

struct virtio_emulator *virtio_video_emulator_create(void)
{
	return &emulator;
}

static struct virtio_device_id capture_ids[] = {
	{ .type = BOSC_VIDEO_CAPTURE_ID },
	{ 0 },
};
static struct virtio_device_id tx_ids[] = {
	{ .type = BOSC_VIDEO_TX_ID },
	{ 0 },
};
static struct virtio_emulator capture_emulator, tx_emulator;

struct virtio_emulator *virtio_video_capture_emulator_create(void)
{
	capture_emulator = emulator;
	capture_emulator.name = VIRTIO_EMU_NAME_VIDEO_CAPTURE;
	capture_emulator.id_table = capture_ids;
	return &capture_emulator;
}

struct virtio_emulator *virtio_video_tx_emulator_create(void)
{
	tx_emulator = emulator;
	tx_emulator.name = VIRTIO_EMU_NAME_VIDEO_TX;
	tx_emulator.id_table = tx_ids;
	return &tx_emulator;
}
