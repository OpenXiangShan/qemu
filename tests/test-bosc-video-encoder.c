#include <assert.h>
#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "bosc_video_encoder.h"
#include "video_abc_image.h"

static BoscVideoEncodeEvent next_event(BoscVideoEncoder *encoder,
				       uint64_t generation)
{
	BoscVideoEncodeEvent event;

	assert(!bosc_video_encoder_wait(encoder, generation, 2000));
	assert(!bosc_video_encoder_event(encoder, generation, &event));
	return event;
}

static void test_encoder(unsigned width, unsigned height)
{
	BoscVideoEncoder *encoder = bosc_video_encoder_new();
	BoscVideoCodec *decoder = bosc_video_codec_new(width, height, false);
	BoscVideoEncodeBuffer input[3] = { 0 }, output[3] = { 0 };
	BoscVideoEncoderStats stats;
	BoscVideoEncodeEvent event;
	BoscVideoImage image;
	uint64_t generation, previous;
	size_t raw_size = (size_t)width * height * 3 / 2;
	unsigned frame, index, plane;

	double minimum[3] = { INFINITY, INFINITY, INFINITY };

	assert(encoder && decoder);
	for (index = 0; index < 3; index++) {
		input[index].data = malloc(raw_size);
		input[index].capacity = input[index].bytesused = raw_size;
		output[index].data = malloc(raw_size);
		output[index].capacity = raw_size;
		assert(input[index].data && output[index].data);
	}
	assert(!bosc_video_encoder_start(encoder, width, height, &generation));
	for (frame = 0; frame < 64; frame++) {
		struct abc_identity expected = { .session = 123,
						 .frame = frame };
		struct abc_quality quality;

		index = frame % 3;
		input[index].token = 2 * frame + 1;
		input[index].timestamp = frame * 33333;
		output[index].token = 2 * frame + 2;
		assert(!bosc_video_source_nv12(input[index].data, raw_size,
					       width, height, 123, frame));
		assert(!bosc_video_encoder_input(encoder, generation,
						 &input[index]));
		assert(bosc_video_encoder_input(encoder, generation,
						&input[index]) == -EEXIST);
		event = next_event(encoder, generation);
		assert(!event.output && !event.error &&
		       event.token == input[index].token &&
		       event.bytesused == raw_size);
		memset(input[index].data, 0xa5, raw_size);
		if (frame == 0) {
			assert(bosc_video_encoder_wait(encoder, generation,
						       5) == -ETIMEDOUT);
		}
		assert(!bosc_video_encoder_output(encoder, generation,
						  &output[index]));
		event = next_event(encoder, generation);
		assert(event.output && !event.error &&
		       event.token == output[index].token &&
		       event.timestamp == frame * 33333 &&
		       event.bytesused > 3 && event.bytesused < raw_size);
		assert(!bosc_video_decode(decoder, output[index].data,
					  event.bytesused, event.timestamp,
					  &image));
		assert(!abc_validate_nv12(image.data, image.size, width, height,
					  expected, &quality));
		for (plane = 0; plane < 3; plane++) {
			minimum[plane] =
				fmin(minimum[plane], quality.psnr[plane]);
			assert(quality.psnr[plane] >= 35.0);
		}
		free(image.data);
	}
	assert(!bosc_video_encoder_drain(encoder, generation));
	bosc_video_encoder_stats(encoder, &stats);
	assert(stats.encoded == 64 && stats.delivered == 64);
	assert(!stats.inputs && !stats.outputs && !stats.events &&
	       !stats.processing && !stats.pending_packet);
	bosc_video_encoder_stop(encoder, -ECANCELED);
	previous = generation;
	assert(!bosc_video_encoder_start(encoder, width, height, &generation));
	assert(generation != previous);
	assert(bosc_video_encoder_input(encoder, previous, &input[0]) ==
	       -ESTALE);
	bosc_video_encoder_stop(encoder, -ECANCELED);
	for (index = 0; index < 3; index++) {
		free(input[index].data);
		free(output[index].data);
	}
	bosc_video_codec_free(decoder);
	bosc_video_encoder_free(encoder);
	printf("ABC_ENCODER_UNIT_PASS width=%u height=%u frames=64 min_y=%.3f min_u=%.3f min_v=%.3f early_a=pass\n",
	       width, height, minimum[0], minimum[1], minimum[2]);
}

static void test_pressure_and_cancel(void)
{
	BoscVideoEncoder *encoder = bosc_video_encoder_new();
	BoscVideoEncodeBuffer input[4] = { 0 }, output = { 0 };
	BoscVideoEncoderStats stats;
	BoscVideoEncodeEvent event;
	uint64_t generation;
	unsigned index;
	size_t raw_size = 320 * 240 * 3 / 2;

	assert(encoder);
	for (index = 0; index < 4; index++) {
		input[index].data = malloc(raw_size);
		input[index].capacity = input[index].bytesused = raw_size;
		input[index].token = index + 1;
		assert(input[index].data);
		assert(!bosc_video_source_nv12(input[index].data, raw_size, 320,
					       240, 124, index));
	}
	output.data = malloc(raw_size);
	output.capacity = raw_size;
	output.token = 100;
	assert(output.data);
	assert(!bosc_video_encoder_start(encoder, 320, 240, &generation));
	bosc_video_encoder_pause(encoder, true);
	assert(!bosc_video_encoder_input(encoder, generation, &input[0]));
	for (index = 0; index < 2000; index++) {
		bosc_video_encoder_stats(encoder, &stats);
		if (stats.pending_packet && stats.events) {
			break;
		}
		usleep(1000);
	}
	assert(index < 2000);
	assert(bosc_video_encoder_event(encoder, generation, &event) ==
	       -EAGAIN);
	assert(bosc_video_encoder_wait(encoder, generation, 5) == -ETIMEDOUT);
	bosc_video_encoder_pause(encoder, false);
	event = next_event(encoder, generation);
	assert(!event.output && event.token == 1);
	for (index = 1; index < 4; index++) {
		assert(!bosc_video_encoder_input(encoder, generation,
						 &input[index]));
	}
	assert(bosc_video_encoder_input(encoder, generation, &input[0]) ==
	       -EAGAIN);
	bosc_video_encoder_cancel(encoder, input[2].token);
	bosc_video_encoder_stats(encoder, &stats);
	assert(stats.inputs == 2 && stats.pending_packet);
	bosc_video_encoder_cancel(encoder, input[1].token);
	bosc_video_encoder_cancel(encoder, input[3].token);
	assert(bosc_video_encoder_drain(encoder, generation) == -EAGAIN);
	output.capacity = 1;
	assert(!bosc_video_encoder_output(encoder, generation, &output));
	event = next_event(encoder, generation);
	assert(event.output && event.token == 100 && event.error == -ENOSPC);
	bosc_video_encoder_stats(encoder, &stats);
	assert(stats.pending_packet && !stats.delivered);
	output.capacity = raw_size;
	output.token++;
	assert(!bosc_video_encoder_output(encoder, generation, &output));
	event = next_event(encoder, generation);
	assert(event.output && !event.error && event.token == 101);
	assert(!bosc_video_encoder_drain(encoder, generation));
	bosc_video_encoder_stop(encoder, -ECANCELED);
	assert(bosc_video_encoder_event(encoder, generation, &event) ==
	       -ECANCELED);
	for (index = 0; index < 4; index++) {
		free(input[index].data);
	}
	free(output.data);
	bosc_video_encoder_free(encoder);
	puts("ABC_ENCODER_PRESSURE_PASS depth=3 cancel=barrier undersize=retry pause=drain=pass");
}

static void test_event_backpressure(void)
{
	BoscVideoEncoder *encoder = bosc_video_encoder_new();
	BoscVideoEncodeBuffer inputs[3] = { 0 }, outputs[3] = { 0 };
	BoscVideoEncoderStats stats;
	BoscVideoEncodeEvent event;
	uint64_t generation;
	unsigned index;
	size_t raw_size = 320 * 240 * 3 / 2;

	assert(encoder);
	assert(!bosc_video_encoder_start(encoder, 320, 240, &generation));
	bosc_video_encoder_pause(encoder, true);
	for (index = 0; index < 3; index++) {
		inputs[index].data = malloc(raw_size);
		outputs[index].data = malloc(raw_size);
		assert(inputs[index].data && outputs[index].data);
		inputs[index].token = 2 * index + 1;
		inputs[index].timestamp = index * 33333;
		inputs[index].capacity = inputs[index].bytesused = raw_size;
		outputs[index].token = 2 * index + 2;
		outputs[index].capacity = raw_size;
		assert(!bosc_video_source_nv12(inputs[index].data, raw_size,
					       320, 240, 125, index));
		assert(!bosc_video_encoder_input(encoder, generation,
						 &inputs[index]));
		assert(!bosc_video_encoder_output(encoder, generation,
						  &outputs[index]));
	}
	for (index = 0; index < 2000; index++) {
		bosc_video_encoder_stats(encoder, &stats);
		assert(stats.events <= BOSC_VIDEO_ENCODER_EVENTS);
		if (stats.events == BOSC_VIDEO_ENCODER_EVENTS) {
			break;
		}
		usleep(1000);
	}
	assert(index < 2000 && stats.encoded == 3 && stats.delivered == 3);
	assert(bosc_video_encoder_drain(encoder, generation) == -EAGAIN);
	bosc_video_encoder_pause(encoder, false);
	for (index = 0; index < 6; index++) {
		event = next_event(encoder, generation);
		assert(event.token == index + 1 && !event.error &&
		       event.output == !!(index % 2));
	}
	assert(!bosc_video_encoder_drain(encoder, generation));
	bosc_video_encoder_stop(encoder, -ECANCELED);
	for (index = 0; index < 3; index++) {
		free(inputs[index].data);
		free(outputs[index].data);
	}
	bosc_video_encoder_free(encoder);
	puts("ABC_ENCODER_EVENTQ_PASS events=6 pause=drain=pass");
}

static void test_inflight_cancel(void)
{
	BoscVideoEncoder *encoder = bosc_video_encoder_new();
	BoscVideoEncodeBuffer input = { 0 }, output = { 0 };
	BoscVideoEncoderStats stats;
	BoscVideoEncodeEvent event;
	uint64_t generation, previous;
	size_t raw_size = 640 * 480 * 3 / 2;
	unsigned tries;

	assert(encoder);
	input.data = malloc(raw_size);
	output.data = malloc(raw_size);
	assert(input.data && output.data);
	input.token = 1;
	input.capacity = input.bytesused = raw_size;
	output.token = 2;
	output.capacity = raw_size;
	assert(!bosc_video_source_nv12(input.data, raw_size, 640, 480, 126, 0));
	assert(!bosc_video_encoder_start(encoder, 640, 480, &generation));
	assert(!bosc_video_encoder_input(encoder, generation, &input));
	for (tries = 0; tries < 100000; tries++) {
		bosc_video_encoder_stats(encoder, &stats);
		if (stats.processing) {
			break;
		}
	}
	assert(tries < 100000);
	bosc_video_encoder_cancel(encoder, input.token);
	memset(input.data, 0xa5, raw_size);
	assert(bosc_video_encoder_wait(encoder, generation, 5) == -ECANCELED);
	assert(bosc_video_encoder_event(encoder, generation, &event) ==
	       -ECANCELED);
	previous = generation;
	bosc_video_encoder_stop(encoder, -ECANCELED);
	assert(!bosc_video_encoder_start(encoder, 640, 480, &generation));
	assert(generation != previous);
	input.token = 3;
	assert(!bosc_video_source_nv12(input.data, raw_size, 640, 480, 127, 0));
	assert(!bosc_video_encoder_input(encoder, generation, &input));
	event = next_event(encoder, generation);
	assert(!event.error && !event.output && event.token == input.token);
	assert(!bosc_video_encoder_output(encoder, generation, &output));
	event = next_event(encoder, generation);
	assert(!event.error && event.output && event.token == output.token);
	assert(!(output.data[0] & 1));
	bosc_video_encoder_stop(encoder, -ECANCELED);
	free(input.data);
	free(output.data);
	bosc_video_encoder_free(encoder);
	puts("ABC_ENCODER_CANCEL_PASS inflight=barrier restart=keyframe");
}

int main(void)
{
	test_encoder(320, 240);
	test_encoder(640, 480);
	test_pressure_and_cancel();
	test_event_backpressure();
	test_inflight_cancel();
	return 0;
}
