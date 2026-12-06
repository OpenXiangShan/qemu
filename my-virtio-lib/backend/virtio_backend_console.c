#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "virtio_backend_internal.h"
#include "virtio_backend_console_telnet.h"
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#define CONSOLE_CLIENTS 10
#define CONSOLE_ENDPOINTS (2 + CONSOLE_CLIENTS)
#define CONSOLE_TX_LIMIT (1024U * 1024U)
#define CONSOLE_RX_CHUNK 4096
#define CONSOLE_RX_PACKETS 256

struct console_endpoint {
	int input, output, owned, socket, failed;
	uint8_t *tx;
	size_t head, count;
	struct console_telnet telnet;
};

struct virtio_backend_console {
	struct virtio_backend_queue rxq;
	enum virtio_backend_console_backend backend_type;
	unsigned int outputs;
	int (*host_write)(void *, const uint8_t *, size_t);
	void *host_opaque;
	struct console_endpoint endpoints[CONSOLE_ENDPOINTS];
	pthread_mutex_t lock;
	pthread_t worker;
	int started, stopping, wake_fd, listener;
	int pty_slave, stdio_claimed, termios_saved;
	int legacy_input, legacy_output, legacy_close, legacy_flags;
	struct termios saved_termios;
	char *pty_path;
	char telnet_listen[64];
	size_t tx_limit;
	uint64_t stop_deadline;
};

static pthread_mutex_t stdio_lock = PTHREAD_MUTEX_INITIALIZER;
static int stdio_in_use;

int virtio_backend_console_parse(const char *text,
				 struct virtio_backend_config *config)
{
	const char *p;
	unsigned int mask = 0;
	if (!text || !config)
		return -EINVAL;
	if (!strcmp(text, "external")) {
		config->u.console.backend = VIRTIO_BACKEND_CONSOLE_EXTERNAL;
		config->u.console.outputs = 0;
		return 0;
	}
	if (!strcmp(text, "fd")) {
		config->u.console.backend = VIRTIO_BACKEND_CONSOLE_FD;
		config->u.console.outputs = 0;
		return 0;
	}
	if (!strcmp(text, "none"))
		goto parsed;
	for (p = text; *p;) {
		const char *end = strchr(p, '+');
		size_t len = end ? (size_t)(end - p) : strlen(p);
		unsigned int bit;
		if (len == 3 && !strncmp(p, "pty", len))
			bit = VIRTIO_BACKEND_CONSOLE_OUTPUT_PTY;
		else if (len == 6 && !strncmp(p, "telnet", len))
			bit = VIRTIO_BACKEND_CONSOLE_OUTPUT_TELNET;
		else if (len == 5 && !strncmp(p, "stdio", len))
			bit = VIRTIO_BACKEND_CONSOLE_OUTPUT_STDIO;
		else
			return -EINVAL;
		if (mask & bit)
			return -EINVAL;
		mask |= bit;
		if (!end)
			break;
		p = end + 1;
		if (!*p)
			return -EINVAL;
	}
	if (!mask)
		return -EINVAL;
parsed:
	config->u.console.backend = VIRTIO_BACKEND_CONSOLE_MULTI;
	config->u.console.outputs = mask;
	return 0;
}

static uint64_t monotonic_ms(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void wake_worker(struct virtio_backend_console *c)
{
	uint64_t one = 1;
	if (c->wake_fd >= 0) {
		ssize_t written = write(c->wake_fd, &one, sizeof(one));
		(void)written;
	}
}

static void report_error(struct virtio_backend *b, int endpoint,
			 const char *why)
{
	/* Never hold c->lock across a caller's event/log callback. */
	virtio_backend_log(b, 0, "console endpoint %d: %s", endpoint, why);
	virtio_backend_event(b, VIRTIO_BACKEND_EVENT_ERROR);
}

static int nonblock(int fd)
{
	int flags = fcntl(fd, F_GETFL);
	if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0)
		return -errno;
	return 0;
}

static int endpoint_open(struct virtio_backend_console *c, unsigned int i,
			 int input, int output, int owned, int socket)
{
	struct console_endpoint *e = &c->endpoints[i];
	e->tx = malloc(c->tx_limit);
	if (!e->tx)
		return -ENOMEM;
	e->input = input;
	e->output = output;
	e->owned = owned;
	e->socket = socket;
	e->head = e->count = e->failed = 0;
	memset(&e->telnet, 0, sizeof(e->telnet));
	return 0;
}

static void endpoint_close(struct console_endpoint *e)
{
	if (e->owned) {
		if (e->input >= 0)
			close(e->input);
		if (e->output >= 0 && e->output != e->input)
			close(e->output);
	}
	e->input = e->output = -1;
	free(e->tx);
	e->tx = NULL;
	e->head = e->count = e->failed = 0;
}

static int console_rx_has_room(struct virtio_backend_console *c)
{
	int has_room;

	pthread_mutex_lock(&c->rxq.lock);
	has_room = c->rxq.count < CONSOLE_RX_PACKETS;
	pthread_mutex_unlock(&c->rxq.lock);
	return has_room;
}

static int enqueue(struct virtio_backend_console *c, struct console_endpoint *e,
		   const uint8_t *buf, size_t len, int encode)
{
	size_t i, needed = len, tail;
	if (encode)
		for (i = 0; i < len; i++)
			needed += buf[i] == 255;
	if (needed > c->tx_limit - e->count) {
		e->failed = 1;
		return -ENOSPC;
	}
	tail = (e->head + e->count) % c->tx_limit;
	for (i = 0; i < len; i++) {
		e->tx[tail] = buf[i];
		tail = (tail + 1) % c->tx_limit;
		if (encode && buf[i] == 255) {
			e->tx[tail] = 255;
			tail = (tail + 1) % c->tx_limit;
		}
	}
	e->count += needed;
	return 0;
}

static int open_pty(struct virtio_backend_console *c)
{
	char path[128];
	struct termios tio;
	int fd = posix_openpt(O_RDWR | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
	if (fd < 0)
		return -errno;
	if (grantpt(fd) || unlockpt(fd) || ptsname_r(fd, path, sizeof(path))) {
		close(fd);
		return -EIO;
	}
	c->pty_slave = open(path, O_RDWR | O_NOCTTY | O_CLOEXEC);
	if (c->pty_slave < 0) {
		close(fd);
		return -errno;
	}
	if (tcgetattr(c->pty_slave, &tio)) {
		close(fd);
		return -errno;
	}
	cfmakeraw(&tio);
	if (tcsetattr(c->pty_slave, TCSANOW, &tio)) {
		close(fd);
		return -errno;
	}
	c->pty_path = strdup(path);
	if (!c->pty_path) {
		close(fd);
		return -ENOMEM;
	}
	if (endpoint_open(c, 0, fd, fd, 1, 0)) {
		close(fd);
		return -ENOMEM;
	}
	return 0;
}

static int open_stdio(struct virtio_backend_console *c)
{
	int in, out;
	struct stat input_stat, output_stat;
	struct termios raw;
	pthread_mutex_lock(&stdio_lock);
	if (stdio_in_use) {
		pthread_mutex_unlock(&stdio_lock);
		return -EBUSY;
	}
	stdio_in_use = c->stdio_claimed = 1;
	pthread_mutex_unlock(&stdio_lock);
	/* Regular files must share the original offset. Other descriptions are
	 * reopened so O_NONBLOCK does not alter the simulator's own
	 * descriptors. */
	if (fstat(STDIN_FILENO, &input_stat) ||
	    fstat(STDOUT_FILENO, &output_stat))
		return -errno;
	in = S_ISREG(input_stat.st_mode)
		 ? fcntl(STDIN_FILENO, F_DUPFD_CLOEXEC, 3)
		 : open("/proc/self/fd/0",
			O_RDONLY | O_NONBLOCK | O_NOCTTY | O_CLOEXEC);
	out = S_ISREG(output_stat.st_mode)
		  ? fcntl(STDOUT_FILENO, F_DUPFD_CLOEXEC, 3)
		  : open("/proc/self/fd/1",
			 O_WRONLY | O_NONBLOCK | O_NOCTTY | O_CLOEXEC);
	if (in < 0 || out < 0) {
		if (in >= 0)
			close(in);
		if (out >= 0)
			close(out);
		return -errno;
	}
	if (isatty(in)) {
		if (tcgetattr(in, &c->saved_termios)) {
			close(in);
			close(out);
			return -errno;
		}
		c->termios_saved = 1;
		raw = c->saved_termios;
		cfmakeraw(&raw);
		if (tcsetattr(in, TCSANOW, &raw)) {
			close(in);
			close(out);
			return -errno;
		}
	}
	if (endpoint_open(c, 1, in, out, 1, 0)) {
		close(in);
		close(out);
		return -ENOMEM;
	}
	return 0;
}

static int open_listener(struct virtio_backend_console *c, const char *address)
{
	struct sockaddr_in addr = { .sin_family = AF_INET };
	char ip[INET_ADDRSTRLEN], *end;
	const char *colon;
	socklen_t len = sizeof(addr);
	long port;
	int fd, one = 1;
	if (!address)
		address = "0.0.0.0:0";
	colon = strrchr(address, ':');
	if (!colon || colon == address ||
	    (size_t)(colon - address) >= sizeof(ip))
		return -EINVAL;
	memcpy(ip, address, colon - address);
	ip[colon - address] = 0;
	errno = 0;
	port = strtol(colon + 1, &end, 10);
	if (errno || end == colon + 1 || *end || port < 0 || port > 65535 ||
	    inet_pton(AF_INET, ip, &addr.sin_addr) != 1)
		return -EINVAL;
	addr.sin_port = htons(port);
	fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
	if (fd < 0)
		return -errno;
	setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
	if (bind(fd, (void *)&addr, sizeof(addr)) ||
	    listen(fd, CONSOLE_CLIENTS) ||
	    getsockname(fd, (void *)&addr, &len)) {
		int ret = -errno;
		close(fd);
		return ret;
	}
	c->listener = fd;
	snprintf(c->telnet_listen, sizeof(c->telnet_listen), "%s:%u", ip,
		 ntohs(addr.sin_port));
	return 0;
}

static void accept_client(struct virtio_backend *b)
{
	struct virtio_backend_console *c = b->dev;
	int fd, i;
	/* Bound each turn so a connecting client cannot starve other endpoints.
	 */
	for (int budget = 0; budget < CONSOLE_CLIENTS; budget++) {
		fd = accept4(c->listener, NULL, NULL,
			     SOCK_NONBLOCK | SOCK_CLOEXEC);
		if (fd < 0)
			return;
		pthread_mutex_lock(&c->lock);
		for (i = 2; i < CONSOLE_ENDPOINTS; i++)
			if (c->endpoints[i].output < 0)
				break;
		if (i == CONSOLE_ENDPOINTS || endpoint_open(c, i, fd, fd, 1, 1))
			close(fd);
		else
			enqueue(c, &c->endpoints[i], console_telnet_greeting,
				sizeof(console_telnet_greeting), 0);
		pthread_mutex_unlock(&c->lock);
	}
}

static void endpoint_read(struct virtio_backend *b, int index)
{
	struct virtio_backend_console *c = b->dev;
	struct console_endpoint *e = &c->endpoints[index];
	uint8_t buf[CONSOLE_RX_CHUNK], decoded[CONSOLE_RX_CHUNK],
	    reply[CONSOLE_RX_CHUNK * 3];
	ssize_t n;
	size_t replies = 0, len;
	int ret = 0;
	/* Serialize capacity checks with explicit host injection. Never read a
	 * byte from an endpoint unless there is space to retain the whole read.
	 */
	pthread_mutex_lock(&c->lock);
	if (!console_rx_has_room(c)) {
		pthread_mutex_unlock(&c->lock);
		return;
	}
	n = read(e->input, buf, sizeof(buf));
	if (n < 0 &&
	    (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) {
		pthread_mutex_unlock(&c->lock);
		return;
	}
	if (n <= 0) {
		if (e->socket)
			endpoint_close(e);
		else if (index == 1) {
			close(e->input);
			e->input = -1;
		} else
			e->failed = 1;
		pthread_mutex_unlock(&c->lock);
		return;
	}
	len = n;
	if (e->socket) {
		len = console_telnet_decode(&e->telnet, decoded, buf, n, reply,
					    &replies);
		if (replies)
			enqueue(c, e, reply, replies, 0);
	}
	if (len)
		ret = virtio_backend_queue_push(
		    &c->rxq, e->socket ? decoded : buf, len, 0);
	pthread_mutex_unlock(&c->lock);
	if (ret)
		report_error(b, index, "cannot queue console input");
	else if (len)
		virtio_backend_event(b, VIRTIO_BACKEND_EVENT_READABLE);
}

static void endpoint_write(struct virtio_backend_console *c,
			   struct console_endpoint *e)
{
	size_t len;
	ssize_t n;
	if (!e->count || e->failed || e->output < 0)
		return;
	len = c->tx_limit - e->head;
	if (len > e->count)
		len = e->count;
	if (len > 16384)
		len = 16384;
	n = e->socket ? send(e->output, e->tx + e->head, len, MSG_NOSIGNAL)
		      : write(e->output, e->tx + e->head, len);
	if (n > 0) {
		e->head = (e->head + n) % c->tx_limit;
		e->count -= n;
	} else if (!n ||
		   (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK))
		e->failed = 1;
}

static void *console_worker(void *opaque)
{
	struct virtio_backend *b = opaque;
	struct virtio_backend_console *c = b->dev;
	struct pollfd fds[2 + CONSOLE_ENDPOINTS * 2];
	int map[2 + CONSOLE_ENDPOINTS * 2], writing[2 + CONSOLE_ENDPOINTS * 2];
	sigset_t signals;
	sigemptyset(&signals);
	sigaddset(&signals, SIGPIPE);
	pthread_sigmask(SIG_BLOCK, &signals, NULL);
	for (;;) {
		int nfds = 1, stopping, pending = 0,
		    errors[CONSOLE_ENDPOINTS] = { 0 };
		int rx_room;
		fds[0] = (struct pollfd){ .fd = c->wake_fd, .events = POLLIN };
		map[0] = -1;
		pthread_mutex_lock(&c->lock);
		stopping = c->stopping;
		if (!stopping && c->listener >= 0) {
			fds[nfds] = (struct pollfd){ .fd = c->listener,
						     .events = POLLIN };
			map[nfds++] = -2;
		}
		rx_room = !stopping && console_rx_has_room(c);
		for (int i = 0; i < CONSOLE_ENDPOINTS; i++) {
			struct console_endpoint *e = &c->endpoints[i];
			if (e->failed) {
				endpoint_close(e);
				errors[i] = 1;
			}
			if (rx_room && e->input >= 0) {
				fds[nfds] = (struct pollfd){ .fd = e->input,
							     .events = POLLIN };
				map[nfds] = i;
				writing[nfds++] = 0;
			}
			if (e->count) {
				pending = 1;
				fds[nfds] =
				    (struct pollfd){ .fd = e->output,
						     .events = POLLOUT };
				map[nfds] = i;
				writing[nfds++] = 1;
			}
		}
		int finish = stopping &&
			     (!pending || monotonic_ms() >= c->stop_deadline);
		pthread_mutex_unlock(&c->lock);
		for (int i = 0; i < CONSOLE_ENDPOINTS; i++)
			if (errors[i])
				report_error(b, i,
					     "disabled after I/O failure or TX "
					     "queue overflow");
		if (finish) {
			if (pending)
				report_error(b, -1,
					     "shutdown timed out draining "
					     "console output");
			break;
		}
		if (poll(fds, nfds, stopping ? 20 : -1) < 0) {
			if (errno == EINTR)
				continue;
			report_error(b, -1, "poll failed");
			break;
		}
		for (int j = 0; j < nfds; j++) {
			if (!fds[j].revents)
				continue;
			if (map[j] == -1) {
				uint64_t v;
				while (read(c->wake_fd, &v, sizeof(v)) > 0) {
				}
				continue;
			}
			if (map[j] == -2) {
				accept_client(b);
				continue;
			}
			int i = map[j];
			if (writing[j]) {
				pthread_mutex_lock(&c->lock);
				endpoint_write(c, &c->endpoints[i]);
				pthread_mutex_unlock(&c->lock);
			} else
				endpoint_read(b, i);
		}
	}
	return NULL;
}

static int console_write(struct virtio_backend *b,
			 const struct virtio_backend_io *io)
{
	struct virtio_backend_console *c = b->dev;
	if (io->type != VIRTIO_BACKEND_IO_STREAM || (!io->buf && io->len) ||
	    io->len > INT_MAX)
		return -EINVAL;
	if (c->backend_type == VIRTIO_BACKEND_CONSOLE_EXTERNAL)
		return c->host_write
			   ? c->host_write(c->host_opaque, io->buf, io->len)
			   : (int)io->len;
	if (c->backend_type == VIRTIO_BACKEND_CONSOLE_FD) {
		size_t done = 0;
		while (done < io->len) {
			ssize_t n =
			    write(c->legacy_output, (uint8_t *)io->buf + done,
				  io->len - done);
			if (n < 0 && errno == EINTR)
				continue;
			if (n <= 0)
				return n ? -errno : -EIO;
			done += n;
		}
		return done;
	}
	pthread_mutex_lock(&c->lock);
	if (c->stopping) {
		pthread_mutex_unlock(&c->lock);
		return -ESHUTDOWN;
	}
	for (int i = 0; i < CONSOLE_ENDPOINTS; i++) {
		struct console_endpoint *e = &c->endpoints[i];
		if (e->output >= 0 && !e->failed)
			enqueue(c, e, io->buf, io->len, e->socket);
	}
	pthread_mutex_unlock(&c->lock);
	wake_worker(c);
	return io->len;
}

static int console_read(struct virtio_backend *b, struct virtio_backend_io *io)
{
	struct virtio_backend_console *c = b->dev;
	int ret;
	if (io->type != VIRTIO_BACKEND_IO_STREAM)
		return -EINVAL;
	ret = virtio_backend_queue_peek(&c->rxq, io);
	return ret ? ret : (int)io->len;
}

static int console_read_done(struct virtio_backend *b, uint64_t token,
			     int consumed)
{
	struct virtio_backend_console *c = b->dev;
	int ret = virtio_backend_queue_done(&c->rxq, token, consumed);
	if (!ret && consumed)
		wake_worker(c);
	return ret;
}

static int console_push(struct virtio_backend *b, const void *buf, size_t len)
{
	struct virtio_backend_console *c = b->dev;
	int ret;
	if (!len)
		return 0;
	if (len > CONSOLE_RX_CHUNK)
		return -EMSGSIZE;
	pthread_mutex_lock(&c->lock);
	ret = virtio_backend_queue_push(&c->rxq, buf, len, 0);
	pthread_mutex_unlock(&c->lock);
	if (!ret)
		virtio_backend_event(b, VIRTIO_BACKEND_EVENT_READABLE);
	return ret;
}

static int console_info(struct virtio_backend *b,
			struct virtio_backend_info *info)
{
	struct virtio_backend_console *c = b->dev;
	info->u.console.backend = c->backend_type;
	info->u.console.outputs = c->outputs;
	info->u.console.pty_path = c->pty_path;
	info->u.console.telnet_listen =
	    c->listener >= 0 ? c->telnet_listen : NULL;
	return 0;
}

static void console_destroy(struct virtio_backend *b)
{
	struct virtio_backend_console *c = b->dev;
	if (!c)
		return;
	pthread_mutex_lock(&c->lock);
	c->stopping = 1;
	c->stop_deadline = monotonic_ms() + 2000;
	pthread_mutex_unlock(&c->lock);
	virtio_backend_queue_stop(&c->rxq);
	wake_worker(c);
	if (c->started)
		pthread_join(c->worker, NULL);
	if (c->termios_saved)
		tcsetattr(STDIN_FILENO, TCSANOW, &c->saved_termios);
	for (int i = 0; i < CONSOLE_ENDPOINTS; i++)
		endpoint_close(&c->endpoints[i]);
	if (c->legacy_input >= 0 && c->legacy_flags >= 0)
		fcntl(c->legacy_input, F_SETFL, c->legacy_flags);
	if (c->legacy_close) {
		if (c->legacy_input >= 0)
			close(c->legacy_input);
		if (c->legacy_output >= 0 &&
		    c->legacy_output != c->legacy_input)
			close(c->legacy_output);
	}
	if (c->stdio_claimed) {
		pthread_mutex_lock(&stdio_lock);
		stdio_in_use = 0;
		pthread_mutex_unlock(&stdio_lock);
	}
	if (c->wake_fd >= 0)
		close(c->wake_fd);
	if (c->listener >= 0)
		close(c->listener);
	if (c->pty_slave >= 0)
		close(c->pty_slave);
	free(c->pty_path);
	virtio_backend_queue_destroy(&c->rxq);
	pthread_mutex_destroy(&c->lock);
	free(c);
	b->dev = NULL;
}

static const struct virtio_backend_ops console_ops = {
	.write = console_write,
	.read = console_read,
	.read_done = console_read_done,
	.push_readable = console_push,
	.get_info = console_info,
	.destroy = console_destroy,
};

int virtio_backend_console_create(struct virtio_backend *b,
				  const struct virtio_backend_config *cfg)
{
	struct virtio_backend_console *c = calloc(1, sizeof(*c));
	unsigned int valid = VIRTIO_BACKEND_CONSOLE_OUTPUT_PTY |
			     VIRTIO_BACKEND_CONSOLE_OUTPUT_TELNET |
			     VIRTIO_BACKEND_CONSOLE_OUTPUT_STDIO;
	int ret;
	if (!c)
		return -ENOMEM;
	c->wake_fd = c->listener = c->pty_slave = -1;
	c->legacy_input = c->legacy_output = c->legacy_flags = -1;
	for (int i = 0; i < CONSOLE_ENDPOINTS; i++)
		c->endpoints[i].input = c->endpoints[i].output = -1;
	ret = pthread_mutex_init(&c->lock, NULL);
	if (ret) {
		free(c);
		return -ret;
	}
	ret = virtio_backend_queue_init(&c->rxq, CONSOLE_RX_PACKETS);
	if (ret) {
		pthread_mutex_destroy(&c->lock);
		free(c);
		return -ENOMEM;
	}
	b->dev = c;
	b->ops = &console_ops;
	c->backend_type = cfg->u.console.backend;
	c->tx_limit = cfg->u.console.tx_buffer_size
			  ? cfg->u.console.tx_buffer_size
			  : CONSOLE_TX_LIMIT;
	if (c->tx_limit < sizeof(console_telnet_greeting) ||
	    c->tx_limit > INT_MAX) {
		ret = -EINVAL;
		goto fail;
	}
	switch (c->backend_type) {
	case VIRTIO_BACKEND_CONSOLE_EXTERNAL:
		c->host_write = cfg->u.console.host_write;
		c->host_opaque = cfg->u.console.host_opaque;
		return 0;
	case VIRTIO_BACKEND_CONSOLE_FD:
		c->legacy_input = cfg->u.console.input_fd;
		c->legacy_output = cfg->u.console.output_fd;
		c->legacy_close = cfg->u.console.close_fds;
		if (c->legacy_output < 0) {
			ret = -EINVAL;
			goto fail;
		}
		if (c->legacy_input >= 0) {
			c->legacy_flags = fcntl(c->legacy_input, F_GETFL);
			if ((ret = nonblock(c->legacy_input)))
				goto fail;
			c->endpoints[0].input = c->legacy_input;
		}
		break;
	case VIRTIO_BACKEND_CONSOLE_PTY:
		c->outputs = VIRTIO_BACKEND_CONSOLE_OUTPUT_PTY;
		break;
	case VIRTIO_BACKEND_CONSOLE_STDIO:
		c->outputs = VIRTIO_BACKEND_CONSOLE_OUTPUT_STDIO;
		break;
	case VIRTIO_BACKEND_CONSOLE_TELNET:
		c->outputs = VIRTIO_BACKEND_CONSOLE_OUTPUT_TELNET;
		break;
	case VIRTIO_BACKEND_CONSOLE_MULTI:
		c->outputs = cfg->u.console.outputs;
		break;
	default:
		ret = -EINVAL;
		goto fail;
	}
	if (c->outputs & ~valid) {
		ret = -EINVAL;
		goto fail;
	}
	if ((c->outputs & VIRTIO_BACKEND_CONSOLE_OUTPUT_PTY) &&
	    (ret = open_pty(c)))
		goto fail;
	if ((c->outputs & VIRTIO_BACKEND_CONSOLE_OUTPUT_STDIO) &&
	    (ret = open_stdio(c)))
		goto fail;
	if ((c->outputs & VIRTIO_BACKEND_CONSOLE_OUTPUT_TELNET) &&
	    (ret = open_listener(c, cfg->u.console.telnet_listen)))
		goto fail;
	c->wake_fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
	if (c->wake_fd < 0) {
		ret = -errno;
		goto fail;
	}
	ret = pthread_create(&c->worker, NULL, console_worker, b);
	if (ret) {
		ret = -ret;
		goto fail;
	}
	c->started = 1;
	return 0;
fail:
	console_destroy(b);
	return ret;
}
