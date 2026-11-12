#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "bosc_video_encoder.h"

struct BoscVideoEncoder {
	void (*notify)(void *opaque);
	void *notify_opaque;
	pthread_mutex_t mutex;
	pthread_cond_t condition;
	pthread_t worker;
	BoscVideoCodec *codec;
	BoscVideoImage packet;
	BoscVideoEncodeBuffer inputs[BOSC_VIDEO_ENCODER_DEPTH];
	BoscVideoEncodeBuffer outputs[BOSC_VIDEO_ENCODER_DEPTH];
	BoscVideoEncodeEvent events[BOSC_VIDEO_ENCODER_EVENTS];
	BoscVideoEncodeBuffer inflight;
	BoscVideoEncoderStats stats;
	uint64_t generation;
	size_t raw_size;
	unsigned input_head, input_count;
	unsigned output_head, output_count;
	unsigned event_head, event_count;
	unsigned width, height;
	int error;
	bool active, quit, draining, paused, processing, cancel_inflight,
		resetting;
};

static int session_error(BoscVideoEncoder *encoder, uint64_t generation)
{
	if (encoder->generation != generation) {
		return -ESTALE;
	}
	return encoder->active ? 0 : encoder->error ? encoder->error : -EPIPE;
}

static void push_event(BoscVideoEncoder *encoder,
		       const BoscVideoEncodeBuffer *buffer, uint64_t timestamp,
		       size_t bytesused, int error, bool output)
{
	unsigned tail = (encoder->event_head + encoder->event_count) %
			BOSC_VIDEO_ENCODER_EVENTS;

	encoder->events[tail] = (BoscVideoEncodeEvent){
		.token = buffer->token,
		.timestamp = timestamp,
		.bytesused = bytesused,
		.error = error,
		.output = output,
		.key_frame = output && !error && !(encoder->packet.data[0] & 1),
		.buffer = *buffer,
	};
	encoder->event_count++;
	if (encoder->notify) {
		encoder->notify(encoder->notify_opaque);
	}
}

static void *encode_worker(void *opaque)
{
	BoscVideoEncoder *encoder = opaque;

	pthread_mutex_lock(&encoder->mutex);
	while (!encoder->quit) {
		BoscVideoImage packet = { 0 };
		BoscVideoEncodeBuffer input, output;
		uint64_t generation;
		int ret;

		while (!encoder->quit &&
		       (!encoder->active || encoder->resetting ||
			encoder->event_count == BOSC_VIDEO_ENCODER_EVENTS ||
			(encoder->packet.data ? !encoder->output_count :
						!encoder->input_count))) {
			pthread_cond_wait(&encoder->condition, &encoder->mutex);
		}
		if (encoder->quit) {
			break;
		}
		if (encoder->packet.data) {
			output = encoder->outputs[encoder->output_head];
			encoder->output_head = (encoder->output_head + 1) %
					       BOSC_VIDEO_ENCODER_DEPTH;
			encoder->output_count--;
			ret = encoder->packet.size > output.capacity ? -ENOSPC :
								       0;
			if (!ret) {
				memcpy(output.data, encoder->packet.data,
				       encoder->packet.size);
				encoder->stats.delivered++;
			}
			push_event(encoder, &output, encoder->packet.timestamp,
				   ret ? 0 : encoder->packet.size, ret, true);
			if (!ret) {
				free(encoder->packet.data);
				encoder->packet = (BoscVideoImage){ 0 };
			}
			pthread_cond_broadcast(&encoder->condition);
			continue;
		}
		input = encoder->inputs[encoder->input_head];
		encoder->input_head =
			(encoder->input_head + 1) % BOSC_VIDEO_ENCODER_DEPTH;
		encoder->input_count--;
		encoder->inflight = input;
		encoder->processing = true;
		encoder->cancel_inflight = false;
		generation = encoder->generation;
		pthread_mutex_unlock(&encoder->mutex);
		ret = bosc_video_encode(encoder->codec, input.data,
					input.bytesused, input.timestamp,
					&packet);
		pthread_mutex_lock(&encoder->mutex);
		encoder->processing = false;
		encoder->inflight = (BoscVideoEncodeBuffer){ 0 };
		if (encoder->cancel_inflight) {
			encoder->active = false;
			encoder->error = -ECANCELED;
		}
		if (!encoder->active || encoder->generation != generation) {
			free(packet.data);
		} else {
			push_event(encoder, &input, input.timestamp,
				   input.bytesused, ret, false);
			if (ret) {
				free(packet.data);
				encoder->error = ret;
				encoder->active = false;
			} else {
				encoder->packet = packet;
				encoder->stats.encoded++;
			}
		}
		pthread_cond_broadcast(&encoder->condition);
	}
	pthread_mutex_unlock(&encoder->mutex);
	return NULL;
}

BoscVideoEncoder *bosc_video_encoder_new(void)
{
	BoscVideoEncoder *encoder = calloc(1, sizeof(*encoder));
	pthread_condattr_t attributes;
	int ret;

	if (!encoder) {
		return NULL;
	}
	if (pthread_mutex_init(&encoder->mutex, NULL)) {
		free(encoder);
		return NULL;
	}
	ret = pthread_condattr_init(&attributes);
	if (ret) {
		goto fail_mutex;
	}
	ret = pthread_condattr_setclock(&attributes, CLOCK_MONOTONIC);
	if (!ret) {
		ret = pthread_cond_init(&encoder->condition, &attributes);
	}
	pthread_condattr_destroy(&attributes);
	if (ret) {
		goto fail_mutex;
	}
	if (pthread_create(&encoder->worker, NULL, encode_worker, encoder)) {
		pthread_cond_destroy(&encoder->condition);
		goto fail_mutex;
	}
	return encoder;
fail_mutex:
	pthread_mutex_destroy(&encoder->mutex);
	free(encoder);
	return NULL;
}

int bosc_video_encoder_start(BoscVideoEncoder *encoder, unsigned width,
			     unsigned height, uint64_t *generation)
{
	int ret = 0;

	if (!encoder || !generation ||
	    !((width == 320 && height == 240) ||
	      (width == 640 && height == 480))) {
		return -EINVAL;
	}
	pthread_mutex_lock(&encoder->mutex);
	if (encoder->active || encoder->processing || encoder->codec) {
		ret = -EBUSY;
	} else if (encoder->generation == UINT64_MAX) {
		ret = -EOVERFLOW;
	} else if (!(encoder->codec =
			     bosc_video_codec_new(width, height, true))) {
		ret = -ENODEV;
	} else {
		encoder->input_head = encoder->input_count = 0;
		encoder->output_head = encoder->output_count = 0;
		encoder->event_head = encoder->event_count = 0;
		encoder->stats = (BoscVideoEncoderStats){ 0 };
		encoder->raw_size = (size_t)width * height * 3 / 2;
		encoder->width = width;
		encoder->height = height;
		encoder->error = 0;
		encoder->draining = encoder->resetting = false;
		encoder->active = true;
		*generation = ++encoder->generation;
		pthread_cond_broadcast(&encoder->condition);
	}
	pthread_mutex_unlock(&encoder->mutex);
	return ret;
}

void bosc_video_encoder_stop(BoscVideoEncoder *encoder, int error)
{
	if (!encoder) {
		return;
	}
	pthread_mutex_lock(&encoder->mutex);
	encoder->active = false;
	encoder->error = error < 0 ? error : -ECANCELED;
	pthread_cond_broadcast(&encoder->condition);
	while (encoder->processing) {
		pthread_cond_wait(&encoder->condition, &encoder->mutex);
	}
	encoder->input_count = encoder->output_count = encoder->event_count = 0;
	encoder->input_head = encoder->output_head = encoder->event_head = 0;
	free(encoder->packet.data);
	encoder->packet = (BoscVideoImage){ 0 };
	bosc_video_codec_free(encoder->codec);
	encoder->codec = NULL;
	pthread_mutex_unlock(&encoder->mutex);
}

void bosc_video_encoder_free(BoscVideoEncoder *encoder)
{
	if (!encoder) {
		return;
	}
	bosc_video_encoder_stop(encoder, -ECANCELED);
	pthread_mutex_lock(&encoder->mutex);
	encoder->quit = true;
	pthread_cond_broadcast(&encoder->condition);
	pthread_mutex_unlock(&encoder->mutex);
	pthread_join(encoder->worker, NULL);
	pthread_cond_destroy(&encoder->condition);
	pthread_mutex_destroy(&encoder->mutex);
	free(encoder);
}

static bool has_token(BoscVideoEncoder *encoder, uint64_t token)
{
	unsigned index;

	if (encoder->processing && encoder->inflight.token == token) {
		return true;
	}
	for (index = 0; index < encoder->input_count; index++) {
		if (encoder->inputs[(encoder->input_head + index) %
				    BOSC_VIDEO_ENCODER_DEPTH]
			    .token == token) {
			return true;
		}
	}
	for (index = 0; index < encoder->output_count; index++) {
		if (encoder->outputs[(encoder->output_head + index) %
				     BOSC_VIDEO_ENCODER_DEPTH]
			    .token == token) {
			return true;
		}
	}
	for (index = 0; index < encoder->event_count; index++) {
		if (encoder->events[(encoder->event_head + index) %
				    BOSC_VIDEO_ENCODER_EVENTS]
			    .token == token) {
			return true;
		}
	}
	return false;
}

static int submit(BoscVideoEncoder *encoder, uint64_t generation,
		  const BoscVideoEncodeBuffer *buffer, bool output)
{
	int ret;

	if (!encoder || !buffer || !buffer->token || !buffer->data ||
	    !buffer->capacity || buffer->capacity > 2 * 1024 * 1024 ||
	    buffer->timestamp > INT64_MAX) {
		return -EINVAL;
	}
	pthread_mutex_lock(&encoder->mutex);
	ret = session_error(encoder, generation);
	if (!ret && encoder->draining && !output) {
		ret = -EPIPE;
	}
	if (!ret && ((!output && (buffer->bytesused != encoder->raw_size ||
				  buffer->capacity < buffer->bytesused)) ||
		     (output && buffer->bytesused))) {
		ret = -EINVAL;
	}
	if (!ret && has_token(encoder, buffer->token)) {
		ret = -EEXIST;
	}
	if (!ret && (output ? encoder->output_count : encoder->input_count) ==
			    BOSC_VIDEO_ENCODER_DEPTH) {
		ret = -EAGAIN;
	}
	if (!ret) {
		BoscVideoEncodeBuffer *queue =
			output ? encoder->outputs : encoder->inputs;
		unsigned head =
			output ? encoder->output_head : encoder->input_head;
		unsigned count = output ? encoder->output_count++ :
					  encoder->input_count++;

		queue[(head + count) % BOSC_VIDEO_ENCODER_DEPTH] = *buffer;
		pthread_cond_broadcast(&encoder->condition);
	}
	pthread_mutex_unlock(&encoder->mutex);
	return ret;
}

int bosc_video_encoder_input(BoscVideoEncoder *encoder, uint64_t generation,
			     const BoscVideoEncodeBuffer *buffer)
{
	return submit(encoder, generation, buffer, false);
}

int bosc_video_encoder_output(BoscVideoEncoder *encoder, uint64_t generation,
			      const BoscVideoEncodeBuffer *buffer)
{
	return submit(encoder, generation, buffer, true);
}

int bosc_video_encoder_event(BoscVideoEncoder *encoder, uint64_t generation,
			     BoscVideoEncodeEvent *event)
{
	int ret;

	if (!encoder || !event) {
		return -EINVAL;
	}
	pthread_mutex_lock(&encoder->mutex);
	ret = session_error(encoder, generation);
	if (encoder->generation == generation && encoder->event_count) {
		ret = encoder->paused ? -EAGAIN : 0;
	} else if (!ret) {
		ret = -EAGAIN;
	}
	if (!ret) {
		*event = encoder->events[encoder->event_head];
		encoder->event_head =
			(encoder->event_head + 1) % BOSC_VIDEO_ENCODER_EVENTS;
		encoder->event_count--;
		pthread_cond_broadcast(&encoder->condition);
	}
	pthread_mutex_unlock(&encoder->mutex);
	return ret;
}

int bosc_video_encoder_wait(BoscVideoEncoder *encoder, uint64_t generation,
			    unsigned timeout_ms)
{
	struct timespec deadline;
	int ret;

	if (!encoder || clock_gettime(CLOCK_MONOTONIC, &deadline)) {
		return -EINVAL;
	}
	deadline.tv_sec += timeout_ms / 1000;
	deadline.tv_nsec += (long)(timeout_ms % 1000) * 1000000;
	if (deadline.tv_nsec >= 1000000000) {
		deadline.tv_nsec -= 1000000000;
		deadline.tv_sec++;
	}
	pthread_mutex_lock(&encoder->mutex);
	while (!(ret = session_error(encoder, generation)) &&
	       (!encoder->event_count || encoder->paused)) {
		ret = pthread_cond_timedwait(&encoder->condition,
					     &encoder->mutex, &deadline);
		if (ret) {
			ret = -ret;
			break;
		}
	}
	if (ret && encoder->generation == generation && encoder->event_count &&
	    !encoder->paused) {
		ret = 0;
	}
	pthread_mutex_unlock(&encoder->mutex);
	return ret;
}

int bosc_video_encoder_drain(BoscVideoEncoder *encoder, uint64_t generation)
{
	int ret;

	if (!encoder) {
		return -EINVAL;
	}
	pthread_mutex_lock(&encoder->mutex);
	ret = session_error(encoder, generation);
	if (!ret) {
		encoder->draining = true;
		if (encoder->input_count || encoder->packet.data ||
		    encoder->processing || encoder->event_count) {
			ret = -EAGAIN;
		} else {
			encoder->draining = false;
		}
	}
	pthread_mutex_unlock(&encoder->mutex);
	return ret;
}

static bool remove_buffer(BoscVideoEncodeBuffer *queue, unsigned head,
			  unsigned *count, uint64_t token)
{
	unsigned index, next;

	for (index = 0; index < *count; index++) {
		if (queue[(head + index) % BOSC_VIDEO_ENCODER_DEPTH].token ==
		    token) {
			for (next = index; next + 1 < *count; next++) {
				queue[(head + next) %
				      BOSC_VIDEO_ENCODER_DEPTH] =
					queue[(head + next + 1) %
					      BOSC_VIDEO_ENCODER_DEPTH];
			}
			(*count)--;
			return true;
		}
	}
	return false;
}

void bosc_video_encoder_cancel(BoscVideoEncoder *encoder, uint64_t token)
{
	unsigned index, next;

	if (!encoder || !token) {
		return;
	}
	pthread_mutex_lock(&encoder->mutex);
	remove_buffer(encoder->inputs, encoder->input_head,
		      &encoder->input_count, token);
	remove_buffer(encoder->outputs, encoder->output_head,
		      &encoder->output_count, token);
	if (encoder->processing && encoder->inflight.token == token) {
		encoder->cancel_inflight = true;
		while (encoder->processing &&
		       encoder->inflight.token == token) {
			pthread_cond_wait(&encoder->condition, &encoder->mutex);
		}
	}
	for (index = 0; index < encoder->event_count; index++) {
		if (encoder->events[(encoder->event_head + index) %
				    BOSC_VIDEO_ENCODER_EVENTS]
			    .token == token) {
			for (next = index; next + 1 < encoder->event_count;
			     next++) {
				encoder->events[(encoder->event_head + next) %
						BOSC_VIDEO_ENCODER_EVENTS] =
					encoder->events
						[(encoder->event_head + next +
						  1) %
						 BOSC_VIDEO_ENCODER_EVENTS];
			}
			encoder->event_count--;
			break;
		}
	}
	pthread_cond_broadcast(&encoder->condition);
	pthread_mutex_unlock(&encoder->mutex);
}

void bosc_video_encoder_pause(BoscVideoEncoder *encoder, bool paused)
{
	pthread_mutex_lock(&encoder->mutex);
	encoder->paused = paused;
	pthread_cond_broadcast(&encoder->condition);
	pthread_mutex_unlock(&encoder->mutex);
}

int bosc_video_encoder_reset_queue(BoscVideoEncoder *encoder,
				   uint64_t generation, bool output)
{
	BoscVideoEncodeEvent retained[BOSC_VIDEO_ENCODER_EVENTS];
	BoscVideoEncodeBuffer outputs[BOSC_VIDEO_ENCODER_DEPTH];
	BoscVideoCodec *codec;
	unsigned index, count = 0, output_count = 0;
	int ret;

	if (!encoder) {
		return -EINVAL;
	}
	pthread_mutex_lock(&encoder->mutex);
	ret = session_error(encoder, generation);
	if (ret) {
		pthread_mutex_unlock(&encoder->mutex);
		return ret;
	}
	encoder->resetting = true;
	while (encoder->processing) {
		pthread_cond_wait(&encoder->condition, &encoder->mutex);
	}
	for (index = 0; index < encoder->output_count; index++) {
		outputs[output_count++] =
			encoder->outputs[(encoder->output_head + index) %
					 BOSC_VIDEO_ENCODER_DEPTH];
	}
	for (index = 0; index < encoder->event_count; index++) {
		BoscVideoEncodeEvent event =
			encoder->events[(encoder->event_head + index) %
					BOSC_VIDEO_ENCODER_EVENTS];

		if (!output && event.output) {
			if (output_count == BOSC_VIDEO_ENCODER_DEPTH) {
				encoder->resetting = false;
				encoder->active = false;
				encoder->error = -EOVERFLOW;
				pthread_mutex_unlock(&encoder->mutex);
				return -EOVERFLOW;
			}
			outputs[output_count++] = event.buffer;
		} else if (output && !event.output) {
			retained[count++] = event;
		}
	}
	encoder->event_head = 0;
	encoder->event_count = count;
	memcpy(encoder->events, retained, count * sizeof(*retained));
	encoder->output_head = 0;
	encoder->output_count = output ? 0 : output_count;
	if (!output) {
		memcpy(encoder->outputs, outputs,
		       output_count * sizeof(*outputs));
		encoder->input_head = encoder->input_count = 0;
	}
	free(encoder->packet.data);
	encoder->packet = (BoscVideoImage){ 0 };
	codec = bosc_video_codec_new(encoder->width, encoder->height, true);
	bosc_video_codec_free(encoder->codec);
	encoder->codec = codec;
	encoder->draining = encoder->resetting = false;
	if (!codec) {
		encoder->active = false;
		encoder->error = -ENODEV;
		ret = -ENODEV;
	}
	pthread_cond_broadcast(&encoder->condition);
	pthread_mutex_unlock(&encoder->mutex);
	return ret;
}

void bosc_video_encoder_stats(BoscVideoEncoder *encoder,
			      BoscVideoEncoderStats *stats)
{
	pthread_mutex_lock(&encoder->mutex);
	*stats = encoder->stats;
	stats->inputs = encoder->input_count;
	stats->outputs = encoder->output_count;
	stats->events = encoder->event_count;
	stats->processing = encoder->processing;
	stats->pending_packet = !!encoder->packet.data;
	pthread_mutex_unlock(&encoder->mutex);
}

void bosc_video_encoder_set_notify(BoscVideoEncoder *encoder,
				   void (*notify)(void *opaque), void *opaque)
{
	pthread_mutex_lock(&encoder->mutex);
	encoder->notify = notify;
	encoder->notify_opaque = opaque;
	pthread_mutex_unlock(&encoder->mutex);
}
