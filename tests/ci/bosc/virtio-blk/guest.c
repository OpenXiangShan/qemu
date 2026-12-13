/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Isolated test fixture: fixed operations, one workload disk, no shell RPC. */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <sys/utsname.h>
#include <unistd.h>

#define MOUNT "/mnt/workload"
static char target[256], block[256];
static int mounted, hold_fd = -1;
static const char *nonce;
static struct utsname kernel;

static int read_text(const char *path, char *buf, size_t cap)
{
    int fd = open(path, O_RDONLY);
    ssize_t n;
    if (fd < 0) {
        return -1;
    }
    n = read(fd, buf, cap - 1);
    close(fd);
    if (n < 0) {
        return -1;
    }
    buf[n] = 0;
    buf[strcspn(buf, "\r\n")] = 0;
    return 0;
}

static int find_target(void)
{
    DIR *d = opendir("/sys/bus/virtio/devices");
    struct dirent *e;
    int count = 0;
    if (!d) {
        return -1;
    }
    while ((e = readdir(d))) {
        char path[512], id[64];
        if (e->d_name[0] == '.') {
            continue;
        }
        snprintf(path, sizeof(path), "/sys/bus/virtio/devices/%s/device", e->d_name);
        if (!read_text(path, id, sizeof(id)) && strtoul(id, NULL, 0) == 2) {
            snprintf(target, sizeof(target), "%s", e->d_name);
            count++;
        }
    }
    closedir(d);
    return count == 1 ? 0 : -1;
}

static int bound(void)
{
    char path[512];
    struct stat st;
    snprintf(path, sizeof(path), "/sys/bus/virtio/devices/%s/driver", target);
    return !lstat(path, &st);
}

static int mount_disk(void)
{
    char path[512], dev[512];
    DIR *d = NULL;
    struct dirent *e;
    if (mounted) {
        return 0;
    }
    snprintf(path, sizeof(path), "/sys/bus/virtio/devices/%s/block", target);
    for (int i = 0; i < 100; i++) {
        d = opendir(path);
        if (d) {
            break;
        }
        usleep(100000);
    }
    if (!d) {
        errno = ENODEV;
        return -1;
    }
    block[0] = 0;
    while ((e = readdir(d))) {
        if (e->d_name[0] != '.') {
            snprintf(block, sizeof(block), "%s", e->d_name);
            break;
        }
    }
    closedir(d);
    if (!block[0]) {
        errno = ENODEV;
        return -1;
    }
    snprintf(dev, sizeof(dev), "/dev/%s", block);
    for (int i = 0; i < 100; i++) {
        if (!mount(dev, MOUNT, "ext4", 0, NULL)) {
            mounted = 1;
            return 0;
        }
        if (errno != ENOENT) {
            return -1;
        }
        usleep(100000);
    }
    return -1;
}

static int bind_driver(int attach)
{
    const char *path = attach ? "/sys/bus/virtio/drivers/virtio_blk/bind" :
                               "/sys/bus/virtio/drivers/virtio_blk/unbind";
    int fd, saved;
    ssize_t n;
    if (bound() == attach) {
        return attach ? mount_disk() : 0;
    }
    if (!attach && mounted) {
        if (umount(MOUNT)) {
            return -1;
        }
        mounted = 0;
    }
    fd = open(path, O_WRONLY);
    if (fd < 0) {
        return -1;
    }
    n = write(fd, target, strlen(target));
    saved = errno;
    close(fd);
    if (n != (ssize_t)strlen(target)) {
        errno = n < 0 ? saved : EIO;
        return -1;
    }
    return attach ? mount_disk() : 0;
}

static int check_workload(char *result, size_t cap)
{
    int pipefd[2], status;
    pid_t pid;
    size_t used = 0;
    ssize_t n;
    if (!mounted) {
        errno = ENODEV;
        return -1;
    }
    if (pipe(pipefd)) {
        return -1;
    }
    pid = fork();
    if (!pid) {
        close(pipefd[0]);
        dup2(pipefd[1], STDOUT_FILENO);
        close(pipefd[1]);
        if (chdir(MOUNT)) {
            _exit(125);
        }
        execl("/bin/sh", "sh", "-c",
              "sha256sum -c SHA256SUMS >/dev/null && sh ./run.sh", NULL);
        _exit(126);
    }
    close(pipefd[1]);
    if (pid < 0) {
        close(pipefd[0]);
        return -1;
    }
    while ((n = read(pipefd[0], result + used, cap - used - 1)) > 0) {
        used += n;
        if (used == cap - 1) {
            break;
        }
    }
    close(pipefd[0]);
    waitpid(pid, &status, 0);
    result[used] = 0;
    result[strcspn(result, "\r\n")] = 0;
    if (!WIFEXITED(status) || WEXITSTATUS(status) || !used) {
        errno = EIO;
        return -1;
    }
    int fd = open(MOUNT "/write-proof", O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) {
        return -1;
    }
    int ret = write(fd, result, strlen(result)) != (ssize_t)strlen(result) ||
              fsync(fd);
    int saved = errno;
    close(fd);
    if (ret) {
        errno = saved ? saved : EIO;
        return -1;
    }
    if (umount(MOUNT)) {
        return -1;
    }
    mounted = 0;
    if (mount_disk()) {
        return -1;
    }
    char proof[128];
    if (read_text(MOUNT "/write-proof", proof, sizeof(proof)) ||
        strcmp(proof, result)) {
        errno = EIO;
        return -1;
    }
    return 0;
}

static int send_all(int fd, const char *buf)
{
    size_t left = strlen(buf);
    while (left) {
        ssize_t n = send(fd, buf, left, MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            return -1;
        }
        buf += n;
        left -= n;
    }
    return 0;
}

int main(int argc, char **argv)
{
    if (argc != 2 || strlen(argv[1]) != 32 ||
        strspn(argv[1], "0123456789abcdef") != 32 || uname(&kernel)) {
        return 1;
    }
    nonce = argv[1];
    int server, one = 1;
    struct sockaddr_in addr = {
        .sin_family = AF_INET, .sin_port = htons(19090),
        .sin_addr.s_addr = htonl(INADDR_ANY),
    };
    signal(SIGPIPE, SIG_IGN);
    if (find_target() || mount_disk()) {
        perror("hotplug fixture disk");
        return 1;
    }
    server = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    setsockopt(server, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    if (server < 0 || bind(server, (void *)&addr, sizeof(addr)) ||
        listen(server, 4)) {
        perror("hotplug fixture server");
        return 1;
    }
    printf("HOTPLUG_AGENT_READY target=%s block=%s\n", target, block);
    fflush(stdout);
    for (;;) {
        int fd = accept4(server, NULL, NULL, SOCK_CLOEXEC);
        char req[1024], method[16], action[64], result[128] = "";
        char path[512], sectors[64] = "0", workload[64] = "";
        char features[257] = "", online[64] = "";
        char body[1024], header[256];
        int ret = 0, err = 0;
        if (fd < 0) {
            continue;
        }
        struct timeval timeout = { .tv_sec = 10 };
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        FILE *stream = fdopen(fd, "r");
        if (!stream) {
            close(fd);
            continue;
        }
        if (!fgets(req, sizeof(req), stream) ||
            sscanf(req, "%15s %63s", method, action) != 2) {
            fclose(stream);
            continue;
        }
        while (fgets(req, sizeof(req), stream) && strcmp(req, "\r\n") &&
               strcmp(req, "\n")) {
        }
        if (!strcmp(method, "POST") && !strcmp(action, "/unbind")) {
            ret = bind_driver(0);
        } else if (!strcmp(method, "POST") && !strcmp(action, "/bind")) {
            ret = bind_driver(1);
        } else if (!strcmp(method, "POST") && !strcmp(action, "/check")) {
            ret = check_workload(result, sizeof(result));
        } else if (!strcmp(method, "POST") && !strcmp(action, "/hold")) {
            if (!mounted || hold_fd >= 0) {
                errno = EBUSY;
                ret = -1;
            } else {
                hold_fd = open(MOUNT "/input.txt", O_RDONLY);
                ret = hold_fd < 0 ? -1 : 0;
            }
        } else if (!strcmp(method, "POST") && !strcmp(action, "/release")) {
            if (hold_fd >= 0) {
                close(hold_fd);
                hold_fd = -1;
            }
        } else if (strcmp(method, "GET") || strcmp(action, "/status")) {
            errno = EINVAL;
            ret = -1;
        }
        if (ret) {
            err = errno ? errno : EIO;
        }
        if (mounted) {
            read_text(MOUNT "/workload-id", workload, sizeof(workload));
        }
        if (bound()) {
            snprintf(path, sizeof(path), "/sys/block/%s/size", block);
            read_text(path, sectors, sizeof(sectors));
            snprintf(path, sizeof(path),
                     "/sys/bus/virtio/devices/%s/features", target);
            read_text(path, features, sizeof(features));
        }
        read_text("/sys/devices/system/cpu/online", online, sizeof(online));
        snprintf(body, sizeof(body),
                 "{\"nonce\":\"%s\",\"kernel\":\"%s\",\"online\":\"%s\","
                 "\"ok\":%s,\"errno\":%d,\"bound\":%s,\"mounted\":%s,"
                 "\"device\":\"%s\",\"block\":\"%s\",\"sectors\":%llu,"
                 "\"packed\":%s,\"workload\":\"%s\",\"result\":\"%s\"}\n",
                 nonce, kernel.release, online, ret ? "false" : "true", err,
                 bound() ? "true" : "false",
                 mounted ? "true" : "false", target, block,
                 strtoull(sectors, NULL, 10),
                 strlen(features) > 34 && features[34] == '1' ? "true" : "false",
                 workload, result);
        snprintf(header, sizeof(header),
                 "HTTP/1.0 %s\r\nContent-Type: application/json\r\n"
                 "Content-Length: %zu\r\nConnection: close\r\n\r\n",
                 ret ? "409 Conflict" : "200 OK", strlen(body));
        if (!send_all(fd, header)) {
            send_all(fd, body);
        }
        fclose(stream);
        printf("HOTPLUG_AGENT action=%s errno=%d\n", action, err);
        fflush(stdout);
    }
}
