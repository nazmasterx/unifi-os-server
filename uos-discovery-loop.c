/* Service-local compatibility for the UniFi discovery client. Keep its own
 * limited broadcasts off Docker's published port during shared discovery. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#ifndef UOS_WINDOW_PATH
#define UOS_WINDOW_PATH "/run/uos-discovery-proxy"
#endif

static bool window_open(void)
{
    int fd = open(UOS_WINDOW_PATH, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0)
        return false;

    struct stat st;
    char record[33];
    ssize_t n = -1;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == geteuid() &&
        !(st.st_mode & 0077) && st.st_size > 0 && st.st_size <= 32)
        n = read(fd, record, sizeof(record));
    close(fd);
    if (n < 2 || n != st.st_size || record[--n] != '\n')
        return false;
    if (n >= 7 && !memcmp(record + n - 7, " direct", 7))
        n -= 7;

    /* Match the forwarder's decimal CLOCK_BOOTTIME timestamp independently
     * of the service's locale. No signs, exponents or trailing fields. */
    double opened = 0, scale = 1;
    bool fraction = false;
    if (!n)
        return false;
    for (ssize_t i = 0; i < n; ++i) {
        if (record[i] == '.' && i && i + 1 < n && !fraction) {
            fraction = true;
            continue;
        }
        if (record[i] < '0' || record[i] > '9')
            return false;
        opened = opened * 10 + (record[i] - '0');
        if (fraction)
            scale *= 10;
    }
    opened /= scale;
    struct timespec ts;
    if (clock_gettime(CLOCK_BOOTTIME, &ts) != 0)
        return false;
    double now = ts.tv_sec + ts.tv_nsec / 1e9;
    return opened <= now && now < opened + 60;
}

static bool local_probe(int fd, const void *buf, size_t len, int flags,
                        const void *addr, socklen_t addrlen, struct sockaddr_in *dst)
{
    if (!addr || addrlen != sizeof(*dst) || !buf || len != 4 || (flags & MSG_MORE))
        return false;
    const char *opt = getenv("UOS_DISCOVERY_PROXY_WINDOW");
    if (!opt || strcmp(opt, "true"))
        return false;
    memcpy(dst, addr, sizeof(*dst));
    if (dst->sin_family != AF_INET || dst->sin_port != htons(10001) ||
        dst->sin_addr.s_addr != htonl(INADDR_BROADCAST) ||
        (memcmp(buf, "\x01\x00\x00\x00", 4) && memcmp(buf, "\x02\x08\x00\x00", 4)))
        return false;

    int type, protocol;
    socklen_t size = sizeof(type);
    if (getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &size) || type != SOCK_DGRAM ||
        getsockopt(fd, SOL_SOCKET, SO_PROTOCOL, &protocol, &size) ||
        protocol != IPPROTO_UDP || !window_open())
        return false;
    dst->sin_addr.s_addr = htonl(0x7fffffff); /* 127.255.255.255 */
    return true;
}

ssize_t sendto(int fd, const void *buf, size_t len, int flags,
               const struct sockaddr *addr, socklen_t addrlen)
{
    int saved = errno;
    __typeof__(sendto) *next = dlsym(RTLD_NEXT, "sendto");
    if (!next) {
        errno = ENOSYS;
        return -1;
    }
    struct sockaddr_in dst;
    if (local_probe(fd, buf, len, flags, addr, addrlen, &dst))
        addr = (const struct sockaddr *)&dst;
    errno = saved;
    return next(fd, buf, len, flags, addr, addrlen);
}

ssize_t sendmsg(int fd, const struct msghdr *msg, int flags)
{
    int saved = errno;
    __typeof__(sendmsg) *next = dlsym(RTLD_NEXT, "sendmsg");
    if (!next) {
        errno = ENOSYS;
        return -1;
    }
    struct msghdr copy;
    struct sockaddr_in dst;
    if (msg && msg->msg_iov && msg->msg_iovlen == 1 &&
        local_probe(fd, msg->msg_iov->iov_base, msg->msg_iov->iov_len, flags,
                    msg->msg_name, msg->msg_namelen, &dst)) {
        copy = *msg;
        copy.msg_name = &dst;
        msg = &copy;
    }
    errno = saved;
    return next(fd, msg, flags);
}
