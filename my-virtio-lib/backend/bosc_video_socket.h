#ifndef BOSC_VIDEO_SOCKET_H
#define BOSC_VIDEO_SOCKET_H

#include <stddef.h>
#include <stdint.h>

typedef struct BoscVideoSocket BoscVideoSocket;

typedef struct BoscVideoSocketBuffer {
	const uint8_t *data;
	size_t size;
	uint64_t token, timestamp;
	uint32_t width, height, fourcc;
} BoscVideoSocketBuffer;

BoscVideoSocket *bosc_video_socket_new(const char *path);
void bosc_video_socket_free(BoscVideoSocket *socket);
int bosc_video_socket_submit(BoscVideoSocket *socket,
			     const BoscVideoSocketBuffer *buffer);
int bosc_video_socket_event(BoscVideoSocket *socket, uint64_t *token,
			    int *status);
void bosc_video_socket_cancel(BoscVideoSocket *socket);

void bosc_video_socket_set_notify(BoscVideoSocket *worker,
				  void (*notify)(void *opaque), void *opaque);

#endif
