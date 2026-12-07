/* SPDX-License-Identifier: GPL-2.0-or-later */
#define _DEFAULT_SOURCE
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <termios.h>
#include <unistd.h>

static int write_all(const void *data, size_t length)
{
    const unsigned char *p = data;

    while (length) {
        ssize_t n = write(STDOUT_FILENO, p, length);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            return -1;
        }
        p += n;
        length -= n;
    }
    return 0;
}

int main(int argc, char **argv)
{
    struct termios saved, raw;
    unsigned char bytes[768];
    size_t count, used = 0;
    char *end;
    int status = 1;

    if (argc != 3 || strlen(argv[1]) > 64) {
        return 2;
    }
    count = strtoul(argv[2], &end, 10);
    if (*end || !count || count > sizeof(bytes) || tcgetattr(0, &saved)) {
        return 2;
    }
    raw = saved;
    cfmakeraw(&raw);
    if (tcsetattr(0, TCSANOW, &raw)) {
        return 2;
    }
    printf("%s:RAW_READY\n", argv[1]);
    fflush(stdout);
    while (used < count) {
        ssize_t n = read(0, bytes + used, count - used);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            goto out;
        }
        used += n;
    }
    printf("%s:RAW_ECHO\n", argv[1]);
    fflush(stdout);
    if (write_all(bytes, count) || write_all("\n", 1)) {
        goto out;
    }
    printf("%s:RAW_DONE\n", argv[1]);
    fflush(stdout);
    status = 0;
out:
    if (tcsetattr(0, TCSANOW, &saved)) {
        status = 1;
    }
    return status;
}
