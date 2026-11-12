#ifndef BOSC_VIDEO_LOOP_H
#define BOSC_VIDEO_LOOP_H

#include "bosc_video_codec.h"

#define BOSC_VIDEO_LOOP_DEPTH 3U

typedef struct BoscVideoLoop BoscVideoLoop;

typedef struct BoscVideoLoopStats {
	unsigned packets;
	unsigned images;
	unsigned processing;
	unsigned peak_packets;
	unsigned peak_images;
	uint64_t submitted;
	uint64_t delivered;
} BoscVideoLoopStats;

BoscVideoLoop *bosc_video_loop_new(void);
void bosc_video_loop_free(BoscVideoLoop *loop);
int bosc_video_loop_start(BoscVideoLoop *loop, unsigned width, unsigned height,
			  bool yuyv, uint64_t *generation);
void bosc_video_loop_stop(BoscVideoLoop *loop, int error);
int bosc_video_loop_tx(BoscVideoLoop *loop, uint64_t generation,
		       const BoscVideoImage *packet);
int bosc_video_loop_rx(BoscVideoLoop *loop, uint64_t generation,
		       BoscVideoImage *image);
int bosc_video_loop_wait(BoscVideoLoop *loop, uint64_t generation,
			 unsigned timeout_ms);
int bosc_video_loop_drain(BoscVideoLoop *loop, uint64_t generation);
void bosc_video_loop_pause(BoscVideoLoop *loop, bool paused);
void bosc_video_loop_stats(BoscVideoLoop *loop, BoscVideoLoopStats *stats);

void bosc_video_loop_set_notify(BoscVideoLoop *worker,
				void (*notify)(void *opaque), void *opaque);

#endif
