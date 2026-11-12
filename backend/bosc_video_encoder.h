#ifndef BOSC_VIDEO_ENCODER_H
#define BOSC_VIDEO_ENCODER_H

#include "bosc_video_codec.h"

#define BOSC_VIDEO_ENCODER_DEPTH 3U
#define BOSC_VIDEO_ENCODER_EVENTS (2U * BOSC_VIDEO_ENCODER_DEPTH)

typedef struct BoscVideoEncoder BoscVideoEncoder;

typedef struct BoscVideoEncodeBuffer {
	uint64_t token;
	uint64_t timestamp;
	uint8_t *data;
	size_t capacity;
	size_t bytesused;
} BoscVideoEncodeBuffer;

typedef struct BoscVideoEncodeEvent {
	uint64_t token;
	uint64_t timestamp;
	size_t bytesused;
	int error;
	bool output;
	bool key_frame;
	BoscVideoEncodeBuffer buffer;
} BoscVideoEncodeEvent;

typedef struct BoscVideoEncoderStats {
	unsigned inputs;
	unsigned outputs;
	unsigned events;
	unsigned processing;
	unsigned pending_packet;
	uint64_t encoded;
	uint64_t delivered;
} BoscVideoEncoderStats;

BoscVideoEncoder *bosc_video_encoder_new(void);
void bosc_video_encoder_free(BoscVideoEncoder *encoder);
int bosc_video_encoder_start(BoscVideoEncoder *encoder, unsigned width,
			     unsigned height, uint64_t *generation);
void bosc_video_encoder_stop(BoscVideoEncoder *encoder, int error);
int bosc_video_encoder_input(BoscVideoEncoder *encoder, uint64_t generation,
			     const BoscVideoEncodeBuffer *buffer);
int bosc_video_encoder_output(BoscVideoEncoder *encoder, uint64_t generation,
			      const BoscVideoEncodeBuffer *buffer);
int bosc_video_encoder_event(BoscVideoEncoder *encoder, uint64_t generation,
			     BoscVideoEncodeEvent *event);
int bosc_video_encoder_wait(BoscVideoEncoder *encoder, uint64_t generation,
			    unsigned timeout_ms);
int bosc_video_encoder_drain(BoscVideoEncoder *encoder, uint64_t generation);
void bosc_video_encoder_cancel(BoscVideoEncoder *encoder, uint64_t token);
int bosc_video_encoder_reset_queue(BoscVideoEncoder *encoder,
				   uint64_t generation, bool output);
void bosc_video_encoder_pause(BoscVideoEncoder *encoder, bool paused);
void bosc_video_encoder_stats(BoscVideoEncoder *encoder,
			      BoscVideoEncoderStats *stats);

void bosc_video_encoder_set_notify(BoscVideoEncoder *worker,
				   void (*notify)(void *opaque), void *opaque);

#endif
