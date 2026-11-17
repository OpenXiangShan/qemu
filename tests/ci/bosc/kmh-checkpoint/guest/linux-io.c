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
#include <sched.h>
#include <stdint.h>
#include <sys/mman.h>
#include <sys/wait.h>
#ifndef CPT_HARTS
#define CPT_HARTS 1
#endif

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

#if CPT_HARTS == 2
struct handshake {
    uint64_t progress[2];
    unsigned finish, epoch, acknowledged;
};

static void affinity(unsigned hart)
{
    cpu_set_t cpus;
    CPU_ZERO(&cpus);
    CPU_SET(hart, &cpus);
    if (sched_setaffinity(0, sizeof(cpus), &cpus) || sched_getcpu() != (int)hart)
        fail("CPU affinity");
}

static void checkpoint_dual(void)
{
    struct handshake *shared = mmap(NULL, 4096, PROT_READ | PROT_WRITE,
                                   MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (shared == MAP_FAILED) fail("shared handshake");
    affinity(0);
    pid_t child = fork();
    if (child < 0) fail("fork");
    if (!child) {
        affinity(1);
        while (!__atomic_load_n(&shared->finish, __ATOMIC_ACQUIRE)) {
            __atomic_fetch_add(&shared->progress[1], 1, __ATOMIC_RELEASE);
            unsigned epoch = __atomic_load_n(&shared->epoch, __ATOMIC_ACQUIRE);
            __atomic_store_n(&shared->acknowledged, epoch, __ATOMIC_RELEASE);
        }
        _exit(0);
    }
    while (__atomic_load_n(&shared->progress[1], __ATOMIC_ACQUIRE) < 10000)
        __atomic_fetch_add(&shared->progress[0], 1, __ATOMIC_RELEASE);
    /* Both pinned processes have run before the marker. Keep hart1 in U-mode. */
    __atomic_fetch_add(&shared->progress[0], 1, __ATOMIC_RELEASE);
    puts("LINUX_SMP_CHECKPOINT_READY cpu0=running cpu1=running shared=ready");
    struct timespec delay = { .tv_nsec = 200000000 };
    if (nanosleep(&delay, NULL)) fail("SMP drain delay");
    uint64_t before = __atomic_load_n(&shared->progress[1], __ATOMIC_ACQUIRE);
    __asm__ volatile(".word 0x0000006b" ::: "memory");
    /* This epoch did not exist in the slice: ack=1 proves post-restore CPU1 execution. */
    __atomic_store_n(&shared->epoch, 1, __ATOMIC_RELEASE);
    while (__atomic_load_n(&shared->acknowledged, __ATOMIC_ACQUIRE) != 1)
        __atomic_fetch_add(&shared->progress[0], 1, __ATOMIC_RELEASE);
    uint64_t target = before + 10000;
    while (__atomic_load_n(&shared->progress[1], __ATOMIC_ACQUIRE) < target)
        __atomic_fetch_add(&shared->progress[0], 1, __ATOMIC_RELEASE);
    affinity(0);
    __atomic_store_n(&shared->finish, 1, __ATOMIC_RELEASE);
    int status;
    if (waitpid(child, &status, 0) != child || !WIFEXITED(status) || WEXITSTATUS(status))
        fail("hart1 worker exit");
    if (!shared->progress[0] || shared->progress[1] < target) {
        errno = EIO;
        fail("SMP progress");
    }
    printf("LINUX_SMP_PASS cpu0=%lu cpu1=%lu affinity=0,1 shared=continued\n",
           (unsigned long)shared->progress[0], (unsigned long)shared->progress[1]);
    if (munmap(shared, 4096)) fail("shared unmap");
}
#endif

int main(int argc, char **argv)
{
    setvbuf(stdout, NULL, _IONBF, 0);
    if (argc == 2 && !strcmp(argv[1], "checkpoint")) {
#if CPT_HARTS == 2
        puts("LINUX_EXT4_CHECKPOINT_READY mounted=/dev/vda");
        checkpoint_dual();
#else
        /* Allow block completions and console interrupts to drain. */
        struct timespec delay = { .tv_nsec = 200000000 };
        puts("LINUX_EXT4_CHECKPOINT_READY mounted=/dev/vda");
        if (nanosleep(&delay, NULL)) fail("drain delay");
        __asm__ volatile(".word 0x0000006b" ::: "memory");
#endif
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
