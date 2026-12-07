/* Copyright (C) 2026 Beijing Institute of Open Source Chip */
#include "virtio_backend_internal.h"

#include <libvdeplug.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <unistd.h>

#define VDE_RX_DEPTH 8192
#define VDE_BUDGET 64

struct net_vde {
	struct virtio_backend *backend;
	VDECONN *conn;
	struct virtio_backend_queue rxq;
	struct virtio_backend_queue txq;
	pthread_t thread;
	pthread_mutex_t lock;
	int lock_initialized;
	int thread_started;
	int stop;
	int error;
	int event_fd;
	uint64_t rx_dropped;
};

static int vde_status(struct net_vde *net)
{
	int ret;

	pthread_mutex_lock(&net->lock);
	ret = net->stop ? -ESHUTDOWN : net->error;
	pthread_mutex_unlock(&net->lock);
	return ret;
}

static void vde_wake(struct net_vde *net)
{
	uint64_t one = 1;

	if (net->event_fd >= 0)
		(void)write(net->event_fd, &one, sizeof(one));
}

static void vde_failed(struct net_vde *net, int error)
{
	pthread_mutex_lock(&net->lock);
	net->error = error ? error : -EIO;
	pthread_mutex_unlock(&net->lock);
	virtio_backend_log(net->backend, 0, "VDE connection failed: %s",
			   strerror(-net->error));
	virtio_backend_event(net->backend, VIRTIO_BACKEND_EVENT_ERROR);
}

static int vde_enqueue_rx(struct net_vde *net, const void *buf, size_t len)
{
	int ret = virtio_backend_queue_push(&net->rxq, buf, len, 0);

	if (!ret)
		virtio_backend_event(net->backend, VIRTIO_BACKEND_EVENT_READABLE);
	return ret;
}

static void *vde_worker(void *opaque)
{
	struct net_vde *net = opaque;
	struct virtio_backend_packet *tx = NULL;
	struct pollfd fds[] = {
		{ .fd = vde_datafd(net->conn), .events = POLLIN },
		{ .fd = vde_ctlfd(net->conn), .events = POLLIN },
		{ .fd = net->event_fd, .events = POLLIN },
	};
	uint8_t buf[65536];
	int error = 0;

	while (!vde_status(net)) {
		unsigned int sent;
		int ret;

		for (sent = 0; sent < VDE_BUDGET; sent++) {
			ssize_t n;

			if (!tx)
				tx = virtio_backend_queue_pop(&net->txq);
			if (!tx)
				break;
			n = vde_send(net->conn, tx->data, tx->len,
					  MSG_DONTWAIT | MSG_NOSIGNAL);
			if (n < 0 && errno == EINTR) {
				sent--;
				continue;
			}
			if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
				break;
			if (n != (ssize_t)tx->len) {
				error = n < 0 ? -errno : -EIO;
				goto done;
			}
			free(tx);
			tx = NULL;
		}
		fds[0].events = POLLIN | (tx ? POLLOUT : 0);
		ret = poll(fds, 3, sent == VDE_BUDGET ? 0 : -1);
		if (ret < 0) {
			if (errno == EINTR)
				continue;
			error = -errno;
			break;
		}
		if (fds[2].revents & POLLIN) {
			uint64_t value;

			(void)read(net->event_fd, &value, sizeof(value));
		}
		if (vde_status(net))
			break;
		/* The control socket is silent after the VDE handshake. EOF/HUP
		 * means the switch went away; never spin on its readable EOF.
		 */
		if ((fds[1].revents & (POLLIN | POLLHUP | POLLERR | POLLNVAL)) ||
		    (fds[0].revents & (POLLHUP | POLLERR | POLLNVAL))) {
			error = -ENOTCONN;
			break;
		}
		if (fds[0].revents & POLLIN) {
			unsigned int received;

			for (received = 0; received < VDE_BUDGET; received++) {
				ssize_t n = vde_recv(net->conn, buf, sizeof(buf),
							  MSG_DONTWAIT);

				if (n < 0 && errno == EINTR) {
					received--;
					continue;
				}
				if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
					break;
				if (n <= 0) {
					error = n < 0 ? -errno : -ENOTCONN;
					goto done;
				}
				ret = vde_enqueue_rx(net, buf, (size_t)n);
				if (ret == -ENOSPC) {
					net->rx_dropped++;
				} else if (ret < 0) {
					error = ret;
					goto done;
				}
			}
		}
	}
done:
	free(tx);
	if (error && !vde_status(net))
		vde_failed(net, error);
	return NULL;
}

static int vde_write(struct virtio_backend *backend,
		     const struct virtio_backend_io *io)
{
	struct net_vde *net = backend->dev;
	int ret = vde_status(net);

	if (ret)
		return ret;
	if (io->type != VIRTIO_BACKEND_IO_PACKET || !io->buf ||
	    io->len < 14 || io->len > 65535)
		return -EINVAL;
	ret = virtio_backend_queue_push(&net->txq, io->buf, io->len, 0);
	if (ret < 0)
		return ret;
	vde_wake(net);
	return (int)io->len;
}

static int vde_read(struct virtio_backend *backend, struct virtio_backend_io *io)
{
	struct net_vde *net = backend->dev;
	int ret;

	if (io->type != VIRTIO_BACKEND_IO_PACKET)
		return -EINVAL;
	ret = virtio_backend_queue_peek(&net->rxq, io);
	if (ret == -EAGAIN && vde_status(net))
		return vde_status(net);
	return ret;
}

static int vde_read_done(struct virtio_backend *backend, uint64_t token,
			 int consumed)
{
	struct net_vde *net = backend->dev;

	return virtio_backend_queue_done(&net->rxq, token, consumed);
}

static int vde_push_readable(struct virtio_backend *backend,
			     const void *buf, size_t len)
{
	return vde_enqueue_rx(backend->dev, buf, len);
}

static void vde_destroy(struct virtio_backend *backend)
{
	struct net_vde *net = backend->dev;

	if (!net)
		return;
	if (net->lock_initialized) {
		pthread_mutex_lock(&net->lock);
		net->stop = 1;
		pthread_mutex_unlock(&net->lock);
	}
	vde_wake(net);
	if (net->thread_started)
		pthread_join(net->thread, NULL);
	if (net->conn)
		vde_close(net->conn);
	if (net->event_fd >= 0)
		close(net->event_fd);
	virtio_backend_queue_destroy(&net->rxq);
	virtio_backend_queue_destroy(&net->txq);
	if (net->lock_initialized)
		pthread_mutex_destroy(&net->lock);
	if (net->rx_dropped)
		virtio_backend_log(backend, 0, "VDE RX queue dropped %llu packets",
				   (unsigned long long)net->rx_dropped);
	free(net);
	backend->dev = NULL;
}

static const struct virtio_backend_ops vde_ops = {
	.write = vde_write,
	.read = vde_read,
	.read_done = vde_read_done,
	.push_readable = vde_push_readable,
	.destroy = vde_destroy,
};

int virtio_backend_net_vde_create(struct virtio_backend *backend,
				  const struct virtio_backend_config *config)
{
	struct net_vde *net;
	const char *path = config->u.net.vde_url;
	const uint8_t *mac = config->u.net.mac;
	char description[64] = "my-virtio-net";
	char *url;
	int ret;
	int fds[2];
	size_t i;

	if (!path || !*path ||
	    (config->u.net.hostfwd && *config->u.net.hostfwd)) {
		virtio_backend_log(backend, 0,
			"VDE requires vde_url; configure hostfwd on the external gateway");
		return -EINVAL;
	}
	if (!strncmp(path, "vde://", 6))
		path += 6;
	if (!*path || strstr(path, "://")) {
		virtio_backend_log(backend, 0,
			"VDE requires a local switch path or vde:// path");
		return -EINVAL;
	}
	net = calloc(1, sizeof(*net));
	if (!net)
		return -ENOMEM;
	net->backend = backend;
	net->event_fd = -1;
	backend->dev = net;
	backend->ops = &vde_ops;
	ret = pthread_mutex_init(&net->lock, NULL);
	if (ret)
		return -ret;
	net->lock_initialized = 1;
	ret = virtio_backend_queue_init(&net->rxq, VDE_RX_DEPTH);
	if (ret < 0)
		return ret;
	ret = virtio_backend_queue_init(&net->txq, 0);
	if (ret < 0)
		return ret;
	url = virtio_backend_strdup(path);
	if (!url)
		return -ENOMEM;
	if (mac)
		snprintf(description, sizeof(description),
			 "my-virtio-net mac=%02x:%02x:%02x:%02x:%02x:%02x",
			 mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
	/* NULL open_args lets the switch allocate an unused port. */
	net->conn = vde_open(url, description, NULL);
	free(url);
	if (!net->conn) {
		ret = errno ? -errno : -EIO;
		virtio_backend_log(backend, 0, "VDE open %s failed: %s",
			config->u.net.vde_url, strerror(-ret));
		return ret;
	}
	fds[0] = vde_datafd(net->conn);
	fds[1] = vde_ctlfd(net->conn);
	for (i = 0; i < sizeof(fds) / sizeof(fds[0]); i++) {
		int flags = fcntl(fds[i], F_GETFL);

		if (flags < 0 || fcntl(fds[i], F_SETFL, flags | O_NONBLOCK) < 0 ||
		    fcntl(fds[i], F_SETFD, FD_CLOEXEC) < 0)
			return -errno;
	}
	net->event_fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
	if (net->event_fd < 0)
		return -errno;
	ret = pthread_create(&net->thread, NULL, vde_worker, net);
	if (ret)
		return -ret;
	net->thread_started = 1;
	virtio_backend_log(backend, 1, "VDE connected to %s",
			   config->u.net.vde_url);
	return 0;
}
