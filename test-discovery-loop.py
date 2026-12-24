"""Build and exercise the discovery redirect offline on Linux with a C compiler."""

import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


SOURCE = Path(__file__).resolve().with_name("uos-discovery-loop.c")

# Compile the production source into a test executable with renamed entry points.
# The artificial descriptor is invalid, and both downstream sends are recorders.
# No sockets, preload, network changes or real discovery traffic are needed.
FIXTURE = r"""
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <assert.h>
#include <dlfcn.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

enum { test_fd = -47 };
static int type = SOCK_DGRAM, protocol = IPPROTO_UDP;
static struct sockaddr_in expected;
static struct iovec parts[2];
static size_t nbytes, nparts;
static int calls, options;

int __wrap_getsockopt(int fd, int level, int name, void *value, socklen_t *len) {
    assert(fd == test_fd && level == SOL_SOCKET && *len == sizeof(int));
    assert(name == SO_TYPE || name == SO_PROTOCOL);
    int result = name == SO_TYPE ? type : protocol;
    memcpy(value, &result, sizeof(result));
    return 0;
}

static void check(int fd, int flags, const void *addr, socklen_t length) {
    assert(fd == test_fd && flags == options);
    assert(length == sizeof(expected) && memcmp(addr, &expected, length) == 0);
    ++calls;
}

static ssize_t record_to(int fd, const void *buf, size_t len, int flags,
                         const struct sockaddr *addr, socklen_t size) {
    assert(nparts == 0 && len == nbytes && buf == parts[0].iov_base);
    check(fd, flags, addr, size);
    return (ssize_t)len;
}

static ssize_t record_msg(int fd, const struct msghdr *msg, int flags) {
    assert(nparts && msg->msg_iovlen == nparts && msg->msg_iov == parts);
    check(fd, flags, msg->msg_name, msg->msg_namelen);
    errno = EAGAIN;
    return -1;
}

void *__wrap_dlsym(void *handle, const char *name) {
    assert(handle == RTLD_NEXT);
    if (!strcmp(name, "sendto")) return record_to;
    assert(!strcmp(name, "sendmsg"));
    return record_msg;
}

static void probe(const char *ip, int port, const char *data, size_t len, int redirect) {
    struct sockaddr_in dst = { .sin_family = AF_INET, .sin_port = htons(port) };
    assert(inet_pton(AF_INET, ip, &dst.sin_addr) == 1);
    const struct sockaddr_in original = dst;
    expected = dst;
    if (redirect) assert(inet_pton(AF_INET, "127.255.255.255", &expected.sin_addr) == 1);
    nbytes = len;
    calls = 0;
    nparts = 0;
    parts[0] = (struct iovec){ .iov_base = (void *)data, .iov_len = len };
    assert(sendto(test_fd, data, len, options, (void *)&dst, sizeof(dst)) == (ssize_t)len);
    assert(calls == 1 && !memcmp(&original, &dst, sizeof(dst)));

    nparts = 1;
    struct msghdr msg = { .msg_name = &dst, .msg_namelen = sizeof(dst),
                          .msg_iov = parts, .msg_iovlen = 1 };
    assert(sendmsg(test_fd, &msg, options) == -1 && errno == EAGAIN);
    assert(calls == 2 && msg.msg_name == &dst && !memcmp(&original, &dst, sizeof(dst)));
    if (len != 4) return;

    /* A segmented message is outside the single-buffer redirect contract. */
    expected = original;
    nparts = msg.msg_iovlen = 2;
    parts[0].iov_len = 2;
    parts[1] = (struct iovec){ .iov_base = (void *)(data + 2), .iov_len = 2 };
    assert(sendmsg(test_fd, &msg, options) == -1 && errno == EAGAIN);
    assert(calls == 3);
}

static void exercise(int active) {
    const char *broadcast = "255.255.255.255";
    const char v1[] = {1, 0, 0, 0, 42};
    const char v2[] = {2, 8, 0, 0};
    options = MSG_DONTWAIT;
    probe(broadcast, 10001, v1, 4, active);
    probe(broadcast, 10001, v2, 4, active);
    probe(broadcast, 10001, v1, 0, 0);
    probe(broadcast, 10001, v1, 3, 0);
    probe(broadcast, 10001, v1, 5, 0);
    probe(broadcast, 10001, "\x01\x00\x00\x01", 4, 0);
    probe(broadcast, 10001, "\x02\x09\x00\x00", 4, 0);
    probe(broadcast, 10002, v1, 4, 0);
    probe("127.255.255.255", 10001, v1, 4, 0);
    probe("192.0.2.10", 10001, v1, 4, 0);
    probe("192.0.2.255", 10001, v1, 4, 0);
    probe("233.89.188.1", 10001, v2, 4, 0);
    type = SOCK_STREAM;
    probe(broadcast, 10001, v1, 4, 0);
    type = SOCK_DGRAM;
    protocol = IPPROTO_UDPLITE;
    probe(broadcast, 10001, v1, 4, 0);
    protocol = IPPROTO_UDP;
    options |= MSG_MORE;
    probe(broadcast, 10001, v1, 4, 0);
}

int main(int argc, char **argv) {
    exercise(!strcmp(argv[1], "active"));
    if (argc == 3) {
        assert(unlink(UOS_WINDOW_PATH) == 0);
        exercise(0);
        assert(rename(argv[2], UOS_WINDOW_PATH) == 0);
        exercise(1);
    }
    return 0;
}
"""


class DiscoveryLoop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.marker = cls.root / "window"
        cls.fixture = cls.root / "fixture"
        cc = [os.environ.get("CC", "cc"), "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
              f'-DUOS_WINDOW_PATH="{cls.marker}"']
        subprocess.run([*cc, "-shared", SOURCE, "-ldl", "-o", cls.root / "loop.so"], check=True)
        subprocess.run([*cc, "-Dsendto=test_sendto", "-Dsendmsg=test_sendmsg", SOURCE,
                        "-x", "c", "-", "-Wl,--wrap=dlsym,--wrap=getsockopt",
                        "-ldl", "-o", cls.fixture], input=FIXTURE, text=True, check=True)

    def setUp(self):
        self.addCleanup(self.marker.unlink, missing_ok=True)
        self.now = time.clock_gettime(time.CLOCK_BOOTTIME)

    def write_marker(self, text):
        self.marker.touch(mode=0o600)
        self.marker.write_text(text)

    def check(self, active, flag="true", reopen=False):
        env = {k: v for k, v in os.environ.items() if k not in ("UOS_DISCOVERY_PROXY_WINDOW", "LD_PRELOAD")}
        if flag is not None:
            env["UOS_DISCOVERY_PROXY_WINDOW"] = flag
        args = [self.fixture, "active" if active else "inactive"]
        if reopen:
            new = self.root / "reopened"
            new.touch(mode=0o600)
            new.write_text(f"{self.now} direct\n")
            args.append(new)
        subprocess.run(args, cwd=self.root, env=env, check=True, timeout=3)

    def test_only_exact_udp_probes_during_current_window(self):
        self.write_marker(f"{self.now - 1}\n")
        self.check(True, reopen=True)

    def test_disabled(self):
        self.write_marker(f"{self.now}\n")
        for flag in (None, "", "false", "TRUE", "1"):
            with self.subTest(flag=flag):
                self.check(False, flag)

    def test_missing_expired_future_and_malformed(self):
        self.check(False)
        for record in ("", f"{self.now - 61}\n", f"{self.now + 60}\n", f"{self.now} extra\n",
                       f"{self.now}\nextra\n", "nan\n", "0" * 40 + f"{self.now}\n"):
            with self.subTest(record=record):
                self.write_marker(record)
                self.check(False)

    def test_unsafe_markers(self):
        self.write_marker(f"{self.now}\n")
        self.marker.chmod(0o644)
        self.check(False)
        self.marker.chmod(0o600)
        target = self.marker.rename(self.root / "target")
        self.marker.symlink_to(target)
        self.check(False)
        self.marker.unlink()
        os.mkfifo(self.marker, 0o600)
        self.check(False)


if __name__ == "__main__":
    unittest.main()
