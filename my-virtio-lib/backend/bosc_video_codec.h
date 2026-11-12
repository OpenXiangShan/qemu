#ifndef BOSC_VIDEO_CODEC_H
#define BOSC_VIDEO_CODEC_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef struct BoscVideoCodec BoscVideoCodec;

typedef struct BoscVideoImage {
	uint8_t *data;
	size_t size;
	uint64_t timestamp;
} BoscVideoImage;

BoscVideoCodec *bosc_video_codec_new(unsigned width, unsigned height,
				     bool encoder);
void bosc_video_codec_free(BoscVideoCodec *codec);
int bosc_video_encode(BoscVideoCodec *codec, const uint8_t *nv12, size_t size,
		      uint64_t timestamp, BoscVideoImage *packet);
int bosc_video_decode(BoscVideoCodec *codec, const uint8_t *packet, size_t size,
		      uint64_t timestamp, BoscVideoImage *image);
int bosc_video_codec_drain(BoscVideoCodec *codec);
int bosc_video_source_nv12(uint8_t *image, size_t capacity, unsigned width,
			   unsigned height, uint32_t session, uint32_t frame);

#endif
