/* Delay successful I/O in the test's own data directory. Linux, child processes only. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <limits.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

#define BYTES_PER_SECOND (20 * 1024 * 1024)
#define SYNC_DELAY_NS 8000000L

static const char *root;
static size_t root_length;
static int report;
static int slow;
static _Atomic uint64_t read_bytes;
static _Atomic uint64_t written_bytes;
static _Atomic uint64_t sync_calls;

__attribute__((constructor)) static void configure(void) {
    root = getenv("SLOW_HW_DISK_ROOT");
    root_length = root ? strlen(root) : 0;
    report = getenv("SLOW_HW_REPORT_IO") != NULL;
    slow = getenv("SLOW_HW_DELAY_IO") != NULL;
}

static int in_scope(int fd, int syncing) {
    if (!root_length) {
        return 0;
    }
    struct stat info;
    if (fstat(fd, &info) || !(S_ISREG(info.st_mode) || (syncing && S_ISDIR(info.st_mode)))) {
        return 0;
    }
    char descriptor[64], destination[PATH_MAX];
    snprintf(descriptor, sizeof(descriptor), "/proc/self/fd/%d", fd);
    ssize_t bytes = readlink(descriptor, destination, sizeof(destination));
    return bytes >= (ssize_t)root_length && memcmp(destination, root, root_length) == 0 &&
           (bytes == (ssize_t)root_length || destination[root_length] == '/');
}

static void delay(int64_t ns) {
    struct timespec remaining = { ns / 1000000000L, ns % 1000000000L };
    while (nanosleep(&remaining, &remaining) == -1 && errno == EINTR) {
    }
}

static ssize_t bytes_delivered(int fd, ssize_t bytes, int writing) {
    int original_errno = errno;
    if (slow && bytes > 0 && in_scope(fd, 0)) {
        if (writing) {
            written_bytes += (uint64_t)bytes;
        } else {
            read_bytes += (uint64_t)bytes;
        }
        delay((int64_t)bytes * 1000000000L / BYTES_PER_SECOND);
    }
    errno = original_errno;
    return bytes;
}

static int synced(int fd, int result) {
    int original_errno = errno;
    if (result == 0 && in_scope(fd, 1)) {
        sync_calls += 1;
        if (slow) {
            delay(SYNC_DELAY_NS);
        }
    }
    errno = original_errno;
    return result;
}

/* Resolve during initialization; the wrappers preserve each syscall's result and errno. */
static ssize_t (*next_read)(int, void *, size_t);
static ssize_t (*next_write)(int, const void *, size_t);
static ssize_t (*next_pread)(int, void *, size_t, off_t);
static ssize_t (*next_pwrite)(int, const void *, size_t, off_t);
static ssize_t (*next_pread64)(int, void *, size_t, off64_t);
static ssize_t (*next_pwrite64)(int, const void *, size_t, off64_t);
static ssize_t (*next_readv)(int, const struct iovec *, int);
static ssize_t (*next_writev)(int, const struct iovec *, int);
static int (*next_fsync)(int);
static int (*next_fdatasync)(int);

__attribute__((constructor)) static void resolve(void) {
    next_read = dlsym(RTLD_NEXT, "read");
    next_write = dlsym(RTLD_NEXT, "write");
    next_pread = dlsym(RTLD_NEXT, "pread");
    next_pwrite = dlsym(RTLD_NEXT, "pwrite");
    next_pread64 = dlsym(RTLD_NEXT, "pread64");
    next_pwrite64 = dlsym(RTLD_NEXT, "pwrite64");
    next_readv = dlsym(RTLD_NEXT, "readv");
    next_writev = dlsym(RTLD_NEXT, "writev");
    next_fsync = dlsym(RTLD_NEXT, "fsync");
    next_fdatasync = dlsym(RTLD_NEXT, "fdatasync");
}

ssize_t read(int fd, void *data, size_t size) {
    return bytes_delivered(fd, next_read(fd, data, size), 0);
}
ssize_t write(int fd, const void *data, size_t size) {
    return bytes_delivered(fd, next_write(fd, data, size), 1);
}
ssize_t pread(int fd, void *data, size_t size, off_t offset) {
    return bytes_delivered(fd, next_pread(fd, data, size, offset), 0);
}
ssize_t pwrite(int fd, const void *data, size_t size, off_t offset) {
    return bytes_delivered(fd, next_pwrite(fd, data, size, offset), 1);
}
ssize_t pread64(int fd, void *data, size_t size, off64_t offset) {
    return bytes_delivered(fd, next_pread64(fd, data, size, offset), 0);
}
ssize_t pwrite64(int fd, const void *data, size_t size, off64_t offset) {
    return bytes_delivered(fd, next_pwrite64(fd, data, size, offset), 1);
}
ssize_t readv(int fd, const struct iovec *iov, int count) {
    return bytes_delivered(fd, next_readv(fd, iov, count), 0);
}
ssize_t writev(int fd, const struct iovec *iov, int count) {
    return bytes_delivered(fd, next_writev(fd, iov, count), 1);
}
int fsync(int fd) {
    return synced(fd, next_fsync(fd));
}
int fdatasync(int fd) {
    return synced(fd, next_fdatasync(fd));
}

__attribute__((destructor)) static void totals(void) {
    if (report) {
        char line[120];
        int length = snprintf(line, sizeof(line), "slow-disk read=%llu write=%llu sync=%llu\n",
                              (unsigned long long)read_bytes, (unsigned long long)written_bytes,
                              (unsigned long long)sync_calls);
        syscall(SYS_write, STDERR_FILENO, line, length);
    }
}
