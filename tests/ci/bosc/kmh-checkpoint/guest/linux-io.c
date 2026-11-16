/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Linux userspace: retain a mounted ext4 and a live queue across the slice. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static void fail(const char *what)
{
    fprintf(stderr, "LINUX_EXT4_FAIL %s: %s\n", what, strerror(errno));
    exit(1);
}

static void direct_io(void)
{
    unsigned char *buf;
    int fd;
    if (posix_memalign((void **)&buf, 4096, 4096))
        fail("aligned buffer");
    fd = open("/mnt/blk/direct-read.bin", O_RDONLY | O_DIRECT);
    if (fd < 0 || read(fd, buf, 4096) != 4096)
        fail("direct read");
    for (unsigned i = 0; i < 4096; i++)
        if (buf[i] != (unsigned char)(i * 17 + 3)) {
            errno = EIO;
            fail("direct read data");
        }
    if (close(fd)) fail("close read");
    puts("LINUX_EXT4_DIRECT_READ_PASS bytes=4096");
    for (unsigned i = 0; i < 4096; i++) buf[i] = i * 13 + 47;
    fd = open("/mnt/blk/restore-write.bin", O_RDWR | O_DIRECT);
    if (fd < 0 || pwrite(fd, buf, 4096, 0) != 4096 || fsync(fd))
        fail("direct write/fsync");
    memset(buf, 0, 4096);
    if (pread(fd, buf, 4096, 0) != 4096)
        fail("direct readback");
    for (unsigned i = 0; i < 4096; i++)
        if (buf[i] != (unsigned char)(i * 13 + 47)) {
            errno = EIO;
            fail("direct readback data");
        }
    if (close(fd)) fail("close write");
    free(buf);
    puts("LINUX_EXT4_DIRECT_WRITE_READ_PASS bytes=4096");
}

int main(int argc, char **argv)
{
    setvbuf(stdout, NULL, _IONBF, 0);
    if (argc == 2 && !strcmp(argv[1], "checkpoint")) {
        /* Allow block completions and console interrupts to drain. */
        struct timespec delay = { .tv_nsec = 200000000 };
        puts("LINUX_EXT4_CHECKPOINT_READY mounted=/dev/vda");
        if (nanosleep(&delay, NULL)) fail("drain delay");
        __asm__ volatile(".word 0x0000006b" ::: "memory");
        printf("LINUX_EXT4_RESUMED pid=%ld\n", (long)getpid());
        return 0;
    }
    if (argc == 2 && !strcmp(argv[1], "sync")) {
        sync();
        return 0;
    }
    if (argc == 2 && !strcmp(argv[1], "verify")) {
        direct_io();
        return 0;
    }
    if (argc == 3 && !strcmp(argv[1], "finish")) {
        register unsigned long result __asm__("a0") = strtoul(argv[2], NULL, 0);
        __asm__ volatile(".word 0x0005006b" :: "r"(result) : "memory");
        for (;;) {}
    }
    return 2;
}
