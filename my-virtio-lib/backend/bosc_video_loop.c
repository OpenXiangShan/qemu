#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "bosc_video_loop.h"

struct BoscVideoLoop {
	void (*notify)(void *opaque);
	void *notify_opaque;
	pthread_mutex_t mutex;
	pthread_cond_t condition;
	pthread_t worker;
	bool quit;
	bool active;
	bool draining;
	bool drained;
	bool paused;
	bool processing;
	bool yuyv;
	size_t raw_size;
	int error;
	uint64_t generation;
	BoscVideoCodec *decoder;
	BoscVideoImage packets[BOSC_VIDEO_LOOP_DEPTH];
	BoscVideoImage images[BOSC_VIDEO_LOOP_DEPTH];
	unsigned packet_head, packet_count;
	unsigned image_head, image_count;
	BoscVideoLoopStats stats;
};

static void clear_queues(BoscVideoLoop *loop)
{
	unsigned index;

	for (index = 0; index < BOSC_VIDEO_LOOP_DEPTH; index++) {
		free(loop->packets[index].data);
		free(loop->images[index].data);
		loop->packets[index] = (BoscVideoImage){ 0 };
		loop->images[index] = (BoscVideoImage){ 0 };
	}
	loop->packet_count = loop->image_count = 0;
	loop->packet_head = loop->image_head = 0;
}

static void *decode_worker(void *opaque)
{
	BoscVideoLoop *loop = opaque;

	pthread_mutex_lock(&loop->mutex);
	while (!loop->quit) {
		BoscVideoImage packet, image = { 0 };
		uint64_t generation;
		int ret;

		while (!loop->quit &&
		       (!loop->active || !loop->packet_count ||
			loop->image_count == BOSC_VIDEO_LOOP_DEPTH)) {
			pthread_cond_wait(&loop->condition, &loop->mutex);
		}
		if (loop->quit) {
			break;
		}
		packet = loop->packets[loop->packet_head];
		loop->packets[loop->packet_head] = (BoscVideoImage){ 0 };
		loop->packet_head =
			(loop->packet_head + 1) % BOSC_VIDEO_LOOP_DEPTH;
		loop->packet_count--;
		loop->processing = true;
		generation = loop->generation;
		pthread_mutex_unlock(&loop->mutex);
		if (loop->yuyv) {
			image = packet;
			packet = (BoscVideoImage){ 0 };
			ret = 0;
		} else {
			ret = bosc_video_decode(loop->decoder, packet.data,
						packet.size, packet.timestamp,
						&image);
		}
		free(packet.data);
		pthread_mutex_lock(&loop->mutex);
		loop->processing = false;
		if (!loop->active || loop->generation != generation) {
			free(image.data);
		} else if (ret) {
			free(image.data);
			loop->error = ret;
			loop->active = false;
			clear_queues(loop);
		} else {
			unsigned tail = (loop->image_head + loop->image_count) %
					BOSC_VIDEO_LOOP_DEPTH;

			loop->images[tail] = image;
			loop->image_count++;
			if (loop->image_count > loop->stats.peak_images) {
				loop->stats.peak_images = loop->image_count;
			}
		}
		pthread_cond_broadcast(&loop->condition);
		if (loop->notify) {
			loop->notify(loop->notify_opaque);
		}
	}
	pthread_mutex_unlock(&loop->mutex);
	return NULL;
}

BoscVideoLoop *bosc_video_loop_new(void)
{
	BoscVideoLoop *loop = calloc(1, sizeof(*loop));
	pthread_condattr_t attributes;
	int ret;

	if (!loop) {
		return NULL;
	}
	if (pthread_mutex_init(&loop->mutex, NULL)) {
		free(loop);
		return NULL;
	}
	ret = pthread_condattr_init(&attributes);
	if (ret) {
		goto fail_mutex;
	}
	ret = pthread_condattr_setclock(&attributes, CLOCK_MONOTONIC);
	if (!ret) {
		ret = pthread_cond_init(&loop->condition, &attributes);
	}
	pthread_condattr_destroy(&attributes);
	if (ret) {
		goto fail_mutex;
	}
	if (pthread_create(&loop->worker, NULL, decode_worker, loop)) {
		pthread_cond_destroy(&loop->condition);
		goto fail_mutex;
	}
	return loop;
fail_mutex:
	pthread_mutex_destroy(&loop->mutex);
	free(loop);
	return NULL;
}

int bosc_video_loop_start(BoscVideoLoop *loop, unsigned width, unsigned height,
			  bool yuyv, uint64_t *generation)
{
	int ret = 0;

	if (!loop || !generation ||
	    !((width == 320 && height == 240) ||
	      (width == 640 && height == 480))) {
		return -EINVAL;
	}
	pthread_mutex_lock(&loop->mutex);
	if (loop->active || loop->processing || loop->decoder) {
		ret = -EBUSY;
	} else if (loop->generation == UINT64_MAX) {
		ret = -EOVERFLOW;
	} else if (!yuyv && !(loop->decoder = bosc_video_codec_new(
				      width, height, false))) {
		ret = -ENODEV;
	} else {
		clear_queues(loop);
		loop->yuyv = yuyv;
		loop->raw_size = (size_t)width * height * 2;
		loop->error = 0;
		loop->draining = loop->drained = false;
		loop->active = true;
		loop->stats = (BoscVideoLoopStats){ 0 };
		*generation = ++loop->generation;
	}
	pthread_mutex_unlock(&loop->mutex);
	return ret;
}

void bosc_video_loop_stop(BoscVideoLoop *loop, int error)
{
	if (!loop) {
		return;
	}
	pthread_mutex_lock(&loop->mutex);
	loop->active = false;
	loop->error = error < 0 ? error : -ECANCELED;
	pthread_cond_broadcast(&loop->condition);
	while (loop->processing) {
		pthread_cond_wait(&loop->condition, &loop->mutex);
	}
	clear_queues(loop);
	bosc_video_codec_free(loop->decoder);
	loop->decoder = NULL;
	pthread_mutex_unlock(&loop->mutex);
}

void bosc_video_loop_free(BoscVideoLoop *loop)
{
	if (!loop) {
		return;
	}
	bosc_video_loop_stop(loop, -ECANCELED);
	pthread_mutex_lock(&loop->mutex);
	loop->quit = true;
	pthread_cond_broadcast(&loop->condition);
	pthread_mutex_unlock(&loop->mutex);
	pthread_join(loop->worker, NULL);
	pthread_cond_destroy(&loop->condition);
	pthread_mutex_destroy(&loop->mutex);
	free(loop);
}

static int session_error(BoscVideoLoop *loop, uint64_t generation)
{
	if (generation != loop->generation) {
		return -ESTALE;
	}
	return loop->active ? 0 : loop->error ? loop->error : -EPIPE;
}

int bosc_video_loop_tx(BoscVideoLoop *loop, uint64_t generation,
		       const BoscVideoImage *packet)
{
	int ret;

	if (!loop || !packet || !packet->data || !packet->size ||
	    packet->size > 2 * 1024 * 1024 || packet->timestamp > INT64_MAX) {
		return -EINVAL;
	}
	pthread_mutex_lock(&loop->mutex);
	ret = session_error(loop, generation);
	if (!ret && loop->draining) {
		ret = -EPIPE;
	}
	if (!ret && loop->yuyv && packet->size != loop->raw_size) {
		ret = -EINVAL;
	}
	if (!ret && loop->packet_count == BOSC_VIDEO_LOOP_DEPTH) {
		ret = -EAGAIN;
	}
	if (!ret) {
		unsigned tail = (loop->packet_head + loop->packet_count) %
				BOSC_VIDEO_LOOP_DEPTH;
		uint8_t *data = malloc(packet->size);

		if (!data) {
			ret = -ENOMEM;
		} else {
			memcpy(data, packet->data, packet->size);
			loop->packets[tail] = *packet;
			loop->packets[tail].data = data;
			loop->packet_count++;
			loop->stats.submitted++;
			if (loop->packet_count > loop->stats.peak_packets) {
				loop->stats.peak_packets = loop->packet_count;
			}
			pthread_cond_broadcast(&loop->condition);
		}
	}
	pthread_mutex_unlock(&loop->mutex);
	return ret;
}

int bosc_video_loop_rx(BoscVideoLoop *loop, uint64_t generation,
		       BoscVideoImage *image)
{
	int ret;

	if (!loop || !image) {
		return -EINVAL;
	}
	*image = (BoscVideoImage){ 0 };
	pthread_mutex_lock(&loop->mutex);
	ret = session_error(loop, generation);
	if (!ret && (!loop->image_count || loop->paused)) {
		ret = -EAGAIN;
	}
	if (!ret) {
		*image = loop->images[loop->image_head];
		loop->images[loop->image_head] = (BoscVideoImage){ 0 };
		loop->image_head =
			(loop->image_head + 1) % BOSC_VIDEO_LOOP_DEPTH;
		loop->image_count--;
		loop->stats.delivered++;
		pthread_cond_broadcast(&loop->condition);
	}
	pthread_mutex_unlock(&loop->mutex);
	return ret;
}

int bosc_video_loop_wait(BoscVideoLoop *loop, uint64_t generation,
			 unsigned timeout_ms)
{
	struct timespec deadline;
	int ret;

	if (!loop || clock_gettime(CLOCK_MONOTONIC, &deadline)) {
		return -EINVAL;
	}
	deadline.tv_sec += timeout_ms / 1000;
	deadline.tv_nsec += (long)(timeout_ms % 1000) * 1000000;
	if (deadline.tv_nsec >= 1000000000) {
		deadline.tv_nsec -= 1000000000;
		deadline.tv_sec++;
	}
	pthread_mutex_lock(&loop->mutex);
	while (!(ret = session_error(loop, generation)) &&
	       (!loop->image_count || loop->paused)) {
		ret = pthread_cond_timedwait(&loop->condition, &loop->mutex,
					     &deadline);
		if (ret) {
			ret = -ret;
			break;
		}
	}
	pthread_mutex_unlock(&loop->mutex);
	return ret;
}

int bosc_video_loop_drain(BoscVideoLoop *loop, uint64_t generation)
{
	int ret;

	if (!loop) {
		return -EINVAL;
	}
	pthread_mutex_lock(&loop->mutex);
	ret = session_error(loop, generation);
	if (!ret) {
		loop->draining = true;
		if (loop->packet_count || loop->image_count ||
		    loop->processing) {
			ret = -EAGAIN;
		} else if (!loop->drained) {
			ret = loop->yuyv ?
				      0 :
				      bosc_video_codec_drain(loop->decoder);
			loop->drained = true;
			if (ret) {
				loop->error = ret;
				loop->active = false;
			}
		}
	}
	pthread_mutex_unlock(&loop->mutex);
	return ret;
}

void bosc_video_loop_pause(BoscVideoLoop *loop, bool paused)
{
	pthread_mutex_lock(&loop->mutex);
	loop->paused = paused;
	pthread_cond_broadcast(&loop->condition);
	pthread_mutex_unlock(&loop->mutex);
}

void bosc_video_loop_stats(BoscVideoLoop *loop, BoscVideoLoopStats *stats)
{
	pthread_mutex_lock(&loop->mutex);
	*stats = loop->stats;
	stats->packets = loop->packet_count;
	stats->images = loop->image_count;
	stats->processing = loop->processing;
	pthread_mutex_unlock(&loop->mutex);
}

void bosc_video_loop_set_notify(BoscVideoLoop *loop,
				void (*notify)(void *opaque), void *opaque)
{
	pthread_mutex_lock(&loop->mutex);
	loop->notify = notify;
	loop->notify_opaque = opaque;
	pthread_mutex_unlock(&loop->mutex);
}
