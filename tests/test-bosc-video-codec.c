#include <assert.h>
#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "bosc_video_loop.h"
#include "video_abc_image.h"

static void test_vp8(unsigned width, unsigned height)
{
	BoscVideoCodec *encoder = bosc_video_codec_new(width, height, true);
	BoscVideoLoop *loop = bosc_video_loop_new();
	BoscVideoLoopStats stats;
	uint64_t generation, old_generation;
	size_t size = width * height * 3 / 2;
	uint8_t *source = malloc(size);

	double minimum[3] = { INFINITY, INFINITY, INFINITY };
	unsigned frame, plane;
	BoscVideoImage image, packet;

	assert(encoder && loop && source);
	assert(!bosc_video_loop_start(loop, width, height, false, &generation));
	for (frame = 0; frame < 64; frame++) {
		struct abc_identity expected = { .session = 91,
						 .frame = frame };
		struct abc_quality quality;

		assert(!bosc_video_source_nv12(source, size, width, height, 91,
					       frame));
		assert(!abc_validate_nv12(source, size, width, height, expected,
					  &quality));
		assert(!bosc_video_encode(encoder, source, size, frame * 33333,
					  &packet));
		assert(packet.size > 3 && packet.size < size);
		memset(source, 0, size);
		assert(!bosc_video_loop_tx(loop, generation, &packet));
		memset(packet.data, 0xa5, packet.size);
		free(packet.data);
		assert(!bosc_video_loop_wait(loop, generation, 2000));
		assert(!bosc_video_loop_rx(loop, generation, &image));
		assert(image.timestamp == frame * 33333);
		assert(!abc_validate_nv12(image.data, image.size, width, height,
					  expected, &quality));
		for (plane = 0; plane < 3; plane++) {
			minimum[plane] =
				fmin(minimum[plane], quality.psnr[plane]);
		}
		free(image.data);
	}
	assert(!bosc_video_codec_drain(encoder));
	assert(!bosc_video_loop_drain(loop, generation));
	bosc_video_loop_stats(loop, &stats);
	assert(stats.submitted == 64 && stats.delivered == 64);
	assert(!stats.packets && !stats.images && !stats.processing);
	assert(stats.peak_packets <= 3 && stats.peak_images <= 3);
	bosc_video_loop_stop(loop, -ECANCELED);
	assert(bosc_video_loop_rx(loop, generation, &image) == -ECANCELED);
	old_generation = generation;
	assert(!bosc_video_loop_start(loop, width, height, false, &generation));
	assert(generation != old_generation);
	assert(bosc_video_loop_rx(loop, old_generation, &image) == -ESTALE);
	packet = (BoscVideoImage){ .data = (uint8_t *)"not-a-vp8-packet",
				   .size = 16 };
	assert(!bosc_video_loop_tx(loop, generation, &packet));
	assert(bosc_video_loop_wait(loop, generation, 2000) == -EBADMSG);
	assert(bosc_video_loop_rx(loop, generation, &image) == -EBADMSG);
	bosc_video_loop_stop(loop, -ECANCELED);
	bosc_video_codec_free(encoder);
	encoder = bosc_video_codec_new(width, height, true);
	assert(encoder);
	assert(!bosc_video_loop_start(loop, width, height, false, &generation));
	assert(!bosc_video_source_nv12(source, size, width, height, 92, 0));
	assert(!bosc_video_encode(encoder, source, size, 0, &packet));
	assert(!(packet.data[0] & 1));
	{
		BoscVideoCodec *decoder =
			bosc_video_codec_new(width, height, false);
		uint8_t original_low = packet.data[6];
		uint8_t original_high = packet.data[7];

		assert(decoder);
		packet.data[6] = 0xff;
		packet.data[7] = 0x3f;
		assert(bosc_video_decode(decoder, packet.data, packet.size, 0,
					 &image) == -EBADMSG);
		packet.data[6] = original_low;
		packet.data[7] = original_high;
		bosc_video_codec_free(decoder);
	}
	assert(!bosc_video_loop_tx(loop, generation, &packet));
	assert(!bosc_video_loop_wait(loop, generation, 2000));
	assert(!bosc_video_loop_rx(loop, generation, &image));
	{
		struct abc_quality quality;
		struct abc_identity expected = { .session = 92 };

		assert(!abc_validate_nv12(image.data, image.size, width, height,
					  expected, &quality));
	}
	free(packet.data);
	free(image.data);
	bosc_video_loop_free(loop);
	bosc_video_codec_free(encoder);
	free(source);
	printf("ABC_CODEC_UNIT_PASS width=%u height=%u frames=64 min_y=%.3f min_u=%.3f min_v=%.3f\n",
	       width, height, minimum[0], minimum[1], minimum[2]);
}

static void test_bounded_yuyv(void)
{
	BoscVideoLoop *loop = bosc_video_loop_new();
	BoscVideoLoopStats stats;
	size_t size = 320 * 240 * 2;
	uint8_t *source = malloc(size);
	BoscVideoImage packet = { .data = source, .size = size }, image;
	uint64_t generation, old_generation;
	unsigned submitted = 0, tries, received;

	assert(loop && source);
	memset(source, 0x5a, size);
	assert(!bosc_video_loop_start(loop, 320, 240, true, &generation));
	bosc_video_loop_pause(loop, true);
	for (tries = 0; tries < 2000 && submitted < 6; tries++) {
		int ret;

		packet.timestamp = submitted;
		ret = bosc_video_loop_tx(loop, generation, &packet);
		assert(!ret || ret == -EAGAIN);
		if (!ret) {
			submitted++;
		}
		usleep(1000);
	}
	assert(submitted == 6);
	for (tries = 0; tries < 2000; tries++) {
		bosc_video_loop_stats(loop, &stats);
		assert(stats.packets <= 3 && stats.images <= 3 &&
		       stats.processing <= 1);
		if (stats.images == 3 && stats.packets == 3 &&
		    !stats.processing) {
			break;
		}
		usleep(1000);
	}
	assert(tries < 2000);
	assert(bosc_video_loop_tx(loop, generation, &packet) == -EAGAIN);
	assert(bosc_video_loop_rx(loop, generation, &image) == -EAGAIN);
	assert(bosc_video_loop_wait(loop, generation, 5) == -ETIMEDOUT);
	assert(bosc_video_loop_drain(loop, generation) == -EAGAIN);
	bosc_video_loop_pause(loop, false);
	for (received = 0; received < submitted; received++) {
		assert(!bosc_video_loop_wait(loop, generation, 2000));
		assert(!bosc_video_loop_rx(loop, generation, &image));
		assert(image.timestamp == received);
		assert(!abc_validate_yuyv(image.data, image.size, source,
					  size));
		free(image.data);
	}
	assert(!bosc_video_loop_drain(loop, generation));
	bosc_video_loop_stats(loop, &stats);
	assert(stats.peak_packets == 3 && stats.peak_images == 3);
	assert(stats.submitted == 6 && stats.delivered == 6);
	for (tries = 0; tries < 64; tries++) {
		bosc_video_loop_stop(loop, -ECANCELED);
		old_generation = generation;
		assert(!bosc_video_loop_start(loop, 320, 240, true,
					      &generation));
		assert(bosc_video_loop_tx(loop, old_generation, &packet) ==
		       -ESTALE);
		assert(!bosc_video_loop_tx(loop, generation, &packet));
		bosc_video_loop_stop(loop, -ECANCELED);
		assert(bosc_video_loop_rx(loop, generation, &image) ==
		       -ECANCELED);
	}
	bosc_video_loop_free(loop);
	free(source);
	puts("ABC_LOOP_UNIT_PASS yuyv=exact queue_limits=3+3+1 pause=backpressure=cancel=restart=pass");
}

int main(void)
{
	test_vp8(320, 240);
	test_vp8(640, 480);
	test_bounded_yuyv();
	return 0;
}
