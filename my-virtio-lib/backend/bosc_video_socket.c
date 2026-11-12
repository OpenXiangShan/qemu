#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include "bosc_video_socket.h"

struct BoscVideoSocket {
	void (*notify)(void *opaque);
	void *notify_opaque;
	pthread_mutex_t lock;
	pthread_cond_t condition;
	pthread_t worker;
	struct sockaddr_un address;
	BoscVideoSocketBuffer buffer;
	bool quit, cancelled, queued, processing, complete;
	int fd, status;
};

static uint64_t milliseconds(void)
{
	struct timespec now;

	clock_gettime(CLOCK_MONOTONIC, &now);
	return (uint64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static void put32(uint8_t *bytes, uint32_t value)
{
	unsigned index;

	for (index = 0; index < 4; index++) {
		bytes[index] = value >> (index * 8);
	}
}

static void put64(uint8_t *bytes, uint64_t value)
{
	put32(bytes, value);
	put32(bytes + 4, value >> 32);
}

static int transfer(BoscVideoSocket *connection, uint8_t *bytes, size_t length,
		    bool output, uint64_t deadline)
{
	size_t offset = 0;

	while (offset < length) {
		struct pollfd pollfd = { .fd = connection->fd,
					 .events = output ? POLLOUT : POLLIN };
		ssize_t count;
		bool cancelled;
		int ret;

		pthread_mutex_lock(&connection->lock);
		cancelled = connection->cancelled;
		pthread_mutex_unlock(&connection->lock);
		if (cancelled) {
			return -ECANCELED;
		}
		if (milliseconds() >= deadline) {
			return -ETIMEDOUT;
		}
		ret = poll(&pollfd, 1, 20);
		if (ret < 0 && errno == EINTR) {
			continue;
		}
		if (ret < 0) {
			return -errno;
		}
		if (!ret) {
			continue;
		}
		count = output ? send(connection->fd, bytes + offset,
				      length - offset, MSG_NOSIGNAL) :
				 recv(connection->fd, bytes + offset,
				      length - offset, 0);
		if (count < 0 && (errno == EINTR || errno == EAGAIN)) {
			continue;
		}
		if (count <= 0) {
			return count ? -errno : -EPIPE;
		}
		offset += count;
	}
	return 0;
}

static int deliver(BoscVideoSocket *connection)
{
	uint8_t header[32] = { 0 }, reply[16], expected[16] = { 0 };
	BoscVideoSocketBuffer *buffer = &connection->buffer;
	uint64_t sequence = buffer->timestamp / 33333000;
	uint64_t deadline = milliseconds() + 1500;
	int fd, ret;

	fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
	if (fd < 0) {
		return -errno;
	}
	pthread_mutex_lock(&connection->lock);
	connection->fd = fd;
	ret = connection->cancelled ? -ECANCELED : 0;
	pthread_mutex_unlock(&connection->lock);
	if (!ret &&
	    connect(fd, (struct sockaddr *)&connection->address,
		    sizeof(connection->address)) &&
	    errno != EINPROGRESS) {
		ret = -errno;
	}
	put32(header, 0x5854564d);
	put32(header + 4, 1);
	put64(header + 8, sequence);
	put32(header + 16, buffer->width);
	put32(header + 20, buffer->height);
	put32(header + 24, buffer->fourcc);
	put32(header + 28, buffer->size);
	if (!ret) {
		ret = transfer(connection, header, sizeof(header), true,
			       deadline);
	}
	if (!ret) {
		ret = transfer(connection, (uint8_t *)buffer->data,
			       buffer->size, true, deadline);
	}
	if (!ret) {
		ret = transfer(connection, reply, sizeof(reply), false,
			       deadline);
	}
	put32(expected, 0x4b41564d);
	put64(expected + 8, sequence);
	if (!ret && memcmp(expected, reply, sizeof(reply))) {
		ret = -EPROTO;
	}
	pthread_mutex_lock(&connection->lock);
	connection->fd = -1;
	close(fd);
	pthread_mutex_unlock(&connection->lock);
	return ret;
}

static void *worker(void *opaque)
{
	BoscVideoSocket *connection = opaque;

	pthread_mutex_lock(&connection->lock);
	while (!connection->quit) {
		int status;

		while (!connection->quit && !connection->queued) {
			pthread_cond_wait(&connection->condition,
					  &connection->lock);
		}
		if (connection->quit) {
			break;
		}
		connection->queued = false;
		connection->processing = true;
		pthread_mutex_unlock(&connection->lock);
		status = deliver(connection);
		pthread_mutex_lock(&connection->lock);
		connection->processing = false;
		connection->status = status;
		connection->complete = true;
		if (connection->notify) {
			connection->notify(connection->notify_opaque);
		}
		pthread_cond_broadcast(&connection->condition);
	}
	pthread_mutex_unlock(&connection->lock);
	return NULL;
}

BoscVideoSocket *bosc_video_socket_new(const char *path)
{
	BoscVideoSocket *connection;

	if (!path || strlen(path) >= sizeof(connection->address.sun_path)) {
		return NULL;
	}
	connection = calloc(1, sizeof(*connection));
	if (!connection) {
		return NULL;
	}
	connection->fd = -1;
	connection->address.sun_family = AF_UNIX;
	strcpy(connection->address.sun_path, path);
	if (pthread_mutex_init(&connection->lock, NULL)) {
		free(connection);
		return NULL;
	}
	if (pthread_cond_init(&connection->condition, NULL)) {
		pthread_mutex_destroy(&connection->lock);
		free(connection);
		return NULL;
	}
	if (pthread_create(&connection->worker, NULL, worker, connection)) {
		pthread_cond_destroy(&connection->condition);
		pthread_mutex_destroy(&connection->lock);
		free(connection);
		return NULL;
	}
	return connection;
}

int bosc_video_socket_submit(BoscVideoSocket *connection,
			     const BoscVideoSocketBuffer *buffer)
{
	int ret = 0;

	if (!connection || !buffer || !buffer->data || !buffer->size ||
	    buffer->size > 2 * 1024 * 1024) {
		return -EINVAL;
	}
	pthread_mutex_lock(&connection->lock);
	if (connection->queued || connection->processing ||
	    connection->complete) {
		ret = -EAGAIN;
	} else {
		connection->buffer = *buffer;
		connection->cancelled = false;
		connection->queued = true;
		pthread_cond_broadcast(&connection->condition);
	}
	pthread_mutex_unlock(&connection->lock);
	return ret;
}

int bosc_video_socket_event(BoscVideoSocket *connection, uint64_t *token,
			    int *status)
{
	int ret = -EAGAIN;

	pthread_mutex_lock(&connection->lock);
	if (connection->complete) {
		*token = connection->buffer.token;
		*status = connection->status;
		connection->complete = false;
		ret = 0;
	}
	pthread_mutex_unlock(&connection->lock);
	return ret;
}

void bosc_video_socket_cancel(BoscVideoSocket *connection)
{
	pthread_mutex_lock(&connection->lock);
	connection->cancelled = true;
	connection->queued = false;
	if (connection->fd >= 0) {
		shutdown(connection->fd, SHUT_RDWR);
	}
	while (connection->processing) {
		pthread_cond_wait(&connection->condition, &connection->lock);
	}
	connection->complete = false;
	pthread_mutex_unlock(&connection->lock);
}

void bosc_video_socket_free(BoscVideoSocket *connection)
{
	if (!connection) {
		return;
	}
	bosc_video_socket_cancel(connection);
	pthread_mutex_lock(&connection->lock);
	connection->quit = true;
	pthread_cond_broadcast(&connection->condition);
	pthread_mutex_unlock(&connection->lock);
	pthread_join(connection->worker, NULL);
	pthread_cond_destroy(&connection->condition);
	pthread_mutex_destroy(&connection->lock);
	free(connection);
}

void bosc_video_socket_set_notify(BoscVideoSocket *connection,
				  void (*notify)(void *opaque), void *opaque)
{
	pthread_mutex_lock(&connection->lock);
	connection->notify = notify;
	connection->notify_opaque = opaque;
	pthread_mutex_unlock(&connection->lock);
}
