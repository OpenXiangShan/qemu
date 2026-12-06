#define _GNU_SOURCE
#include "virtio_backend.h"
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <termios.h>
#include <unistd.h>

#define CHECK(x)                                                               \
	do {                                                                   \
		if (!(x)) {                                                    \
			fprintf(stderr, "FAIL %s:%d: %s errno=%d\n", __FILE__, \
				__LINE__, #x, errno);                          \
			exit(1);                                               \
		}                                                              \
	} while (0)
static int errors;
static void event(void *opaque, virtio_backend_handle_t b, unsigned int events)
{
	(void)opaque;
	(void)b;
	if (events & VIRTIO_BACKEND_EVENT_ERROR)
		__atomic_add_fetch(&errors, 1, __ATOMIC_RELAXED);
}

static void log_cb(void *opaque, int level, const char *fmt, va_list ap)
{
	(void)opaque;
	(void)level;
	vfprintf(stderr, fmt, ap);
	fputc('\n', stderr);
}

static const struct virtio_backend_callbacks callbacks = { .event = event,
							   .log = log_cb };
static void read_exact(int fd, void *buf, size_t len)
{
	size_t done = 0;
	while (done < len) {
		struct pollfd p = { .fd = fd, .events = POLLIN };
		CHECK(poll(&p, 1, 3000) > 0);
		ssize_t n = read(fd, (char *)buf + done, len - done);
		CHECK(n > 0);
		done += n;
	}
}

static int client(const char *address)
{
	struct sockaddr_in addr = { .sin_family = AF_INET,
				    .sin_addr.s_addr = htonl(INADDR_LOOPBACK) };
	uint8_t greeting[6];
	int fd = socket(AF_INET, SOCK_STREAM, 0);
	addr.sin_port = htons(atoi(strrchr(address, ':') + 1));
	CHECK(connect(fd, (void *)&addr, sizeof(addr)) == 0);
	read_exact(fd, greeting, sizeof(greeting));
	CHECK(greeting[0] == 255 && greeting[1] == 251);
	return fd;
}

static void expect_rx(virtio_backend_handle_t b, const uint8_t *want,
		      size_t len)
{
	uint8_t data[4096];
	size_t done = 0;
	for (int retry = 0; done < len && retry < 3000; retry++) {
		struct virtio_backend_io io = { .type =
						    VIRTIO_BACKEND_IO_STREAM,
						.buf = data,
						.cap = sizeof(data) };
		int ret = virtio_backend_read(b, &io);
		if (ret == -EAGAIN) {
			usleep(1000);
			continue;
		}
		CHECK(ret > 0 && done + io.len <= len);
		CHECK(!memcmp(data, want + done, io.len));
		/* A non-consuming peek must retain the complete packet. */
		CHECK(virtio_backend_read_done(b, io.token, 0) == 0);
		CHECK(virtio_backend_read(b, &io) == ret);
		CHECK(virtio_backend_read_done(b, io.token, 1) == 0);
		done += io.len;
	}
	CHECK(done == len);
}

static void test_combo(unsigned int mask)
{
	struct virtio_backend_config cfg = { .type = VIRTIO_BACKEND_CONSOLE,
					     .callbacks = &callbacks,
					     .u.console.backend =
						 VIRTIO_BACKEND_CONSOLE_MULTI,
					     .u.console.outputs = mask,
					     .u.console.telnet_listen =
						 "127.0.0.1:0" };
	struct virtio_backend_info info;
	const uint8_t payload[] = { 'A', 0, '\n', '\r', 255, 'Z' };
	uint8_t got[32];
	int input[2], output[2], saved_in = dup(0), saved_out = dup(1),
				 pty = -1, tcp = -1;
	CHECK(pipe(input) == 0 && pipe(output) == 0);
	CHECK(dup2(input[0], 0) == 0 && dup2(output[1], 1) == 1);
	virtio_backend_handle_t b = virtio_backend_create(&cfg);
	CHECK(b && virtio_backend_get_info(b, &info) == 0);
	CHECK(info.u.console.outputs == mask);
	if (mask & VIRTIO_BACKEND_CONSOLE_OUTPUT_STDIO) {
		CHECK(!virtio_backend_create(&cfg));
		CHECK(!(fcntl(1, F_GETFL) & O_NONBLOCK));
	}
	if (mask & VIRTIO_BACKEND_CONSOLE_OUTPUT_PTY) {
		pty = open(info.u.console.pty_path, O_RDWR | O_NOCTTY);
		CHECK(pty >= 0);
	}
	if (mask & VIRTIO_BACKEND_CONSOLE_OUTPUT_TELNET)
		tcp = client(info.u.console.telnet_listen);
	struct virtio_backend_io io = { .type = VIRTIO_BACKEND_IO_STREAM,
					.buf = (void *)payload,
					.len = sizeof(payload) };
	CHECK(virtio_backend_write(b, &io) == sizeof(payload));
	if (pty >= 0) {
		read_exact(pty, got, sizeof(payload));
		CHECK(!memcmp(got, payload, sizeof(payload)));
	}
	if (mask & VIRTIO_BACKEND_CONSOLE_OUTPUT_STDIO) {
		read_exact(output[0], got, sizeof(payload));
		CHECK(!memcmp(got, payload, sizeof(payload)));
	}
	if (tcp >= 0) {
		const uint8_t wire[] = { 'A', 0, '\n', '\r', 255, 255, 'Z' };
		read_exact(tcp, got, sizeof(wire));
		CHECK(!memcmp(got, wire, sizeof(wire)));
	}
	if (pty >= 0) {
		CHECK(write(pty, payload, sizeof(payload)) == sizeof(payload));
		expect_rx(b, payload, sizeof(payload));
	}
	if (mask & VIRTIO_BACKEND_CONSOLE_OUTPUT_STDIO) {
		CHECK(write(input[1], payload, sizeof(payload)) ==
		      sizeof(payload));
		expect_rx(b, payload, sizeof(payload));
	}
	if (tcp >= 0) {
		/* Commands split across reads must never leak into guest input.
		 */
		uint8_t first[] = { 255, 251 },
			rest[] = { 0, 'B', 255, 255, 'C' },
			want[] = { 'B', 255, 'C' };
		uint8_t reject[] = { 255, 251, 1 },
			reject_reply[] = { 255, 254, 1 };
		uint8_t negotiation[sizeof(reject_reply)];
		CHECK(write(tcp, first, sizeof(first)) == sizeof(first));
		usleep(1000);
		CHECK(write(tcp, rest, sizeof(rest)) == sizeof(rest));
		expect_rx(b, want, sizeof(want));
		CHECK(write(tcp, reject, sizeof(reject)) == sizeof(reject));
		read_exact(tcp, negotiation, sizeof(negotiation));
		CHECK(!memcmp(negotiation, reject_reply, sizeof(reject_reply)));
		close(tcp);
		usleep(10000);
		tcp = client(info.u.console.telnet_listen);
		CHECK(virtio_backend_write(b, &io) == sizeof(payload));
		read_exact(tcp, got, sizeof(payload) + 1);
	}
	virtio_backend_destroy(b);
	if (pty >= 0)
		close(pty);
	if (tcp >= 0)
		close(tcp);
	CHECK(dup2(saved_in, 0) == 0 && dup2(saved_out, 1) == 1);
	close(saved_in);
	close(saved_out);
	close(input[0]);
	close(input[1]);
	close(output[0]);
	close(output[1]);
}

struct drain {
	int fd;
	size_t len;
};

static void *drain_thread(void *opaque)
{
	struct drain *d = opaque;
	uint8_t buf[1024];
	for (size_t done = 0; done < d->len;) {
		size_t len = d->len - done;
		if (len > sizeof(buf))
			len = sizeof(buf);
		read_exact(d->fd, buf, len);
		for (size_t j = 0; j < len; j++)
			CHECK(buf[j] == 0x42);
		done += len;
	}
	return NULL;
}

static void test_slow_client(void)
{
	struct virtio_backend_config cfg = {
		.type = VIRTIO_BACKEND_CONSOLE,
		.callbacks = &callbacks,
		.u.console.backend = VIRTIO_BACKEND_CONSOLE_TELNET,
		.u.console.telnet_listen = "127.0.0.1:0",
		.u.console.tx_buffer_size = 65536
	};
	struct virtio_backend_info info;
	virtio_backend_handle_t b = virtio_backend_create(&cfg);
	CHECK(b && !virtio_backend_get_info(b, &info));
	int slow = client(info.u.console.telnet_listen),
	    fast = client(info.u.console.telnet_listen);
	int small = 1024;
	setsockopt(slow, SOL_SOCKET, SO_RCVBUF, &small, sizeof(small));
	uint8_t data[1024];
	memset(data, 0x42, sizeof(data));
	struct virtio_backend_io io = { .type = VIRTIO_BACKEND_IO_STREAM,
					.buf = data,
					.len = sizeof(data) };
	struct drain d = { .fd = fast, .len = 4 * 1024 * 1024 };
	pthread_t thread;
	CHECK(!pthread_create(&thread, NULL, drain_thread, &d));
	int before = __atomic_load_n(&errors, __ATOMIC_RELAXED);
	for (size_t i = 0; i < d.len / sizeof(data); i++) {
		CHECK(virtio_backend_write(b, &io) == sizeof(data));
		usleep(300);
	}
	CHECK(!pthread_join(thread, NULL));
	CHECK(__atomic_load_n(&errors, __ATOMIC_RELAXED) > before);
	close(slow);
	close(fast);
	virtio_backend_destroy(b);
}

static void test_stdio_file_offsets(void)
{
	char input_name[] = "/tmp/console-input-XXXXXX";
	char output_name[] = "/tmp/console-output-XXXXXX";
	const uint8_t payload[] = "backend";
	char got[32] = { 0 };
	int input = mkstemp(input_name), output = mkstemp(output_name);
	int saved_in = dup(0), saved_out = dup(1);
	struct virtio_backend_config cfg = { .type = VIRTIO_BACKEND_CONSOLE,
					     .u.console.backend =
						 VIRTIO_BACKEND_CONSOLE_STDIO };
	struct virtio_backend_io io = { .type = VIRTIO_BACKEND_IO_STREAM,
					.buf = (void *)payload,
					.len = sizeof(payload) - 1 };
	CHECK(input >= 0 && output >= 0);
	unlink(input_name);
	unlink(output_name);
	CHECK(write(input, "skip-input", 10) == 10 &&
	      lseek(input, 5, SEEK_SET) == 5);
	CHECK(write(output, "prefix-", 7) == 7);
	CHECK(dup2(input, 0) == 0 && dup2(output, 1) == 1);
	virtio_backend_handle_t b = virtio_backend_create(&cfg);
	CHECK(b);
	expect_rx(b, (const uint8_t *)"input", 5);
	CHECK(virtio_backend_write(b, &io) == 7);
	virtio_backend_destroy(b);
	CHECK(write(1, "-suffix", 7) == 7);
	CHECK(lseek(output, 0, SEEK_SET) == 0 &&
	      read(output, got, sizeof(got)) == 21);
	CHECK(!memcmp(got, "prefix-backend-suffix", 21));
	CHECK(dup2(saved_in, 0) == 0 && dup2(saved_out, 1) == 1);
	close(saved_in);
	close(saved_out);
	close(input);
	close(output);
}

static void test_rx_backpressure(void)
{
	struct virtio_backend_config cfg = { .type = VIRTIO_BACKEND_CONSOLE,
					     .u.console.backend =
						 VIRTIO_BACKEND_CONSOLE_PTY };
	struct virtio_backend_info info;
	virtio_backend_handle_t b = virtio_backend_create(&cfg);
	uint8_t large[4097] = { 0 }, data[512], want[256];
	CHECK(b && !virtio_backend_get_info(b, &info));
	CHECK(virtio_backend_push_readable(b, large, sizeof(large)) ==
	      -EMSGSIZE);
	for (unsigned int i = 0; i < sizeof(want); i++) {
		want[i] = i;
		CHECK(!virtio_backend_push_readable(b, want + i, 1));
	}
	CHECK(virtio_backend_push_readable(b, "x", 1) == -ENOSPC);
	int pty = open(info.u.console.pty_path, O_RDWR | O_NOCTTY);
	CHECK(pty >= 0 && write(pty, "pending", 7) == 7);
	usleep(10000);
	for (unsigned int i = 0; i < sizeof(want); i++) {
		struct virtio_backend_io io = { .type =
						    VIRTIO_BACKEND_IO_STREAM,
						.buf = data,
						.cap = sizeof(data) };
		CHECK(virtio_backend_read(b, &io) == 1 && data[0] == want[i]);
		CHECK(!virtio_backend_read_done(b, io.token, 1));
	}
	expect_rx(b, (const uint8_t *)"pending", 7);
	close(pty);
	virtio_backend_destroy(b);
}

int main(void)
{
	struct virtio_backend_config cfg = { 0 };
	CHECK(!virtio_backend_console_parse("pty+telnet+stdio", &cfg));
	CHECK(cfg.u.console.outputs == 7);
	CHECK(virtio_backend_console_parse("pty+pty", &cfg) == -EINVAL);
	CHECK(virtio_backend_console_parse("pty+", &cfg) == -EINVAL);
	CHECK(virtio_backend_console_parse("", &cfg) == -EINVAL);
	for (unsigned int mask = 0; mask < 8; mask++)
		test_combo(mask);
	test_slow_client();
	test_stdio_file_offsets();
	test_rx_backpressure();
	puts("CONSOLE_BACKEND_SMOKE_PASS combinations=8 binary=1 rx=1 "
	     "reconnect=1 slow_client=1 file_offsets=1 backpressure=1");
	return 0;
}
