#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include "bosc_video_socket.h"

struct fixture {
	int listener;
	unsigned mode;
	bool received;
	pthread_mutex_t lock;
	pthread_cond_t condition;
};

static void exact(int fd, uint8_t *data, size_t length)
{
	while (length) {
		ssize_t result = recv(fd, data, length, 0);

		assert(result > 0 && (size_t)result <= length);
		length -= result;
		data += result;
	}
}

static void *receiver(void *opaque)
{
	struct fixture *fixture = opaque;
	uint8_t bytes[96], reply[16] = { 0x4d, 0x56, 0x41, 0x4b };
	int fd = accept(fixture->listener, NULL, NULL);

	assert(fd >= 0);
	exact(fd, bytes, sizeof(bytes));
	pthread_mutex_lock(&fixture->lock);
	fixture->received = true;
	pthread_cond_broadcast(&fixture->condition);
	pthread_mutex_unlock(&fixture->lock);
	if (!fixture->mode) {
		reply[8] = 1;
		assert(send(fd, reply, sizeof(reply), 0) == sizeof(reply));
	} else if (fixture->mode >= 2) {
		assert(recv(fd, bytes, 1, 0) == 0);
	}
	close(fd);
	return NULL;
}

int main(void)
{
	char directory[] = "/tmp/bosc-video-socket.XXXXXX";
	unsigned mode;

	assert(mkdtemp(directory));
	for (mode = 0; mode < 4; mode++) {
		struct sockaddr_un address = { .sun_family = AF_UNIX };
		struct fixture fixture = { .mode = mode,
					   .lock = PTHREAD_MUTEX_INITIALIZER,
					   .condition =
						   PTHREAD_COND_INITIALIZER };
		BoscVideoSocket *connection;
		BoscVideoSocketBuffer buffer = { .data = malloc(64),
						 .size = 64,
						 .token = 77,
						 .width = 320,
						 .height = 240,
						 .fourcc = 0x56595559 };
		pthread_t thread;
		unsigned wait;
		uint64_t token = 0;
		int status = 0, ret = -EAGAIN;

		assert(buffer.data);
		memset((void *)buffer.data, 0x5a, 64);
		snprintf(address.sun_path, sizeof(address.sun_path), "%s/sink",
			 directory);
		fixture.listener = socket(AF_UNIX, SOCK_STREAM, 0);
		assert(fixture.listener >= 0 &&
		       !bind(fixture.listener, (struct sockaddr *)&address,
			     sizeof(address)) &&
		       !listen(fixture.listener, 1));
		assert(!pthread_create(&thread, NULL, receiver, &fixture));
		connection = bosc_video_socket_new(address.sun_path);
		assert(connection &&
		       !bosc_video_socket_submit(connection, &buffer));
		assert(bosc_video_socket_submit(connection, &buffer) ==
		       -EAGAIN);
		pthread_mutex_lock(&fixture.lock);
		while (!fixture.received) {
			pthread_cond_wait(&fixture.condition, &fixture.lock);
		}
		pthread_mutex_unlock(&fixture.lock);
		if (mode == 3) {
			bosc_video_socket_cancel(connection);
			assert(bosc_video_socket_event(connection, &token,
						       &status) == -EAGAIN);
		} else {
			for (wait = 0; wait < 4000 && ret == -EAGAIN; wait++) {
				ret = bosc_video_socket_event(connection,
							      &token, &status);
				usleep(1000);
			}
			assert(!ret && token == 77 &&
			       status == (mode == 0 ? -EPROTO :
					  mode == 1 ? -EPIPE :
						      -ETIMEDOUT));
		}
		free((void *)buffer.data);
		bosc_video_socket_free(connection);
		assert(!pthread_join(thread, NULL));
		close(fixture.listener);
		unlink(address.sun_path);
		pthread_mutex_destroy(&fixture.lock);
		pthread_cond_destroy(&fixture.condition);
	}
	assert(!rmdir(directory));
	puts("VIDEO_SOCKET_UNIT_PASS bad_ack=disconnect=timeout=pending_cancel=pass");
	return 0;
}
