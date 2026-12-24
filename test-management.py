"""Run with python3 test-management.py on Linux with Perl and Node 24."""
import json
import os
import resource
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IP = "192.0.2.10"
ENV = {k: v for k, v in os.environ.items() if not k.startswith("UOS_")}
ENDPOINT = dict(UOS_MANAGEMENT_IP=IP, UOS_MANAGEMENT_PORT="10443")


def tlv(tag, value):
    return struct.pack("!BH", tag, len(value)) + value


def packet(header, ip="198.51.100.1", port=443, model=b"UOSSERVER", fields=True):
    pair = b"ABCDEF" + socket.inet_aton(ip)
    data = tlv(12, model) + tlv(6, b"test")
    if fields:
        data += tlv(2, pair) + tlv(47, pair)
    data += tlv(15, struct.pack("!HH", 1, port))
    return header + struct.pack("!H", len(data)) + data


class Discovery(unittest.TestCase):
    def udp(self, host="127.0.0.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.bind((host, 0))
        sock.settimeout(1)
        return sock

    def start(self, cidrs="127.0.0.1/32", args=False, gateway=None, **settings):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.window = base / "window"
        self.proxy_window = base / "proxy-window"
        self.usage = base / "proxy-window-usage"
        self.proxy_cli = base / "uos-discovery-proxy"
        self.routes = base / "route"
        # The usual client is the gateway only for proxy tests.
        if gateway is None:
            gateway = "0100007F" if settings.get("UOS_DISCOVERY_PROXY_WINDOW") == "true" else "FE00007F"
        self.routes.write_text(
            "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
            f"eth0 00000000 {gateway} 0003 0 0 0 00000000 0 0 0\n")
        self.client, self.core, listener = self.udp(), self.udp(), self.udp()
        self.client.settimeout(0.2)
        self.dest = listener.getsockname()
        listener.close()
        # Isolate both markers, routing, addresses and ports from real discovery.
        target = "127.0.0.1:" + str(self.core.getsockname()[1])
        src = (ROOT / "uos-discovery-forwarder.pl").read_text()
        src = src.replace("/run/uos-discovery-window", str(self.window))
        src = src.replace("/run/uos-discovery-proxy", str(self.proxy_window))
        src = src.replace("/proc/net/route", str(self.routes))
        # Our synthetic gateway is a loopback address rather than RFC 1918.
        src = src.replace("sub private_gateway {", "sub private_gateway { return 1;")
        src = src.replace("LocalAddr => '0.0.0.0'", "LocalAddr => '127.0.0.1'")
        cmd = ["perl", str(base / "forwarder.pl")]
        if args:
            cmd += [str(self.dest[1]), target]
        else:
            src = src.replace("// 10002", "// " + str(self.dest[1]))
            src = src.replace("127.255.255.255:10001", target)
        Path(cmd[1]).write_text(src)
        self.proxy_cli.symlink_to(cmd[1])
        self.env = {**ENV, **ENDPOINT, "UOS_DISCOVERY_CIDRS": cidrs, **settings}
        if not args and settings.get("UOS_DISCOVERY_PROXY_WINDOW") == "true":
            # Simulate a process restart during an open window.
            self.proxy_window.touch(mode=0o600)
            self.proxy_window.write_text(f"{time.clock_gettime(time.CLOCK_BOOTTIME)}\n")
        proc = subprocess.Popen(cmd, env=self.env, stdout=subprocess.PIPE)
        self.forwarder = proc
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, timeout=3)
        self.addCleanup(proc.terminate)
        self.assertIn(b"Forwarding discovery", proc.stdout.readline())
        self.assertFalse(self.proxy_window.exists())

    def proxy(self, action, *flags, fails=False, full=False):
        result = subprocess.run(["perl", self.proxy_cli, action, *flags], env=self.env,
                                capture_output=True, text=True, timeout=3)
        self.assertEqual(result.returncode != 0, fails, result.stdout + result.stderr)
        return result.stdout.strip() if full else result.stdout.strip().split(" ", 1)[0]

    def forward(self, query, client=None):
        (client or self.client).sendto(query, self.dest)
        data, peer = self.core.recvfrom(4096)
        self.assertEqual(data, query)
        return peer

    def quiet(self, query=b"\x01\0\0\0", client=None):
        self.core.sendto(packet(b"\x01\0"), self.forward(query, client))
        with self.assertRaises(socket.timeout):
            (client or self.client).recv(4096)

    def exchange(self, query=b"\x01\0\0\0", header=b"\x01\0", client=None):
        self.core.sendto(packet(header), self.forward(query, client))
        self.assertEqual((client or self.client).recvfrom(4096), (packet(header, IP, 10443), self.dest))

    def test_window(self):
        self.start()
        self.quiet()
        self.window.touch()
        for query, header in [(b"\x01\0\0\0", b"\x01\0"), (b"\x02\x08\0\0", b"\x02\x09")]:
            self.exchange(query, header)
        os.utime(self.window, (time.time() - 301,) * 2)
        self.quiet()

    def test_strict_never_allows_the_gateway(self):
        for enabled in ("false", "true"):
            with self.subTest(proxy=enabled):
                self.start(cidrs="127.0.0.0/8", gateway="0100007F",
                           UOS_DISCOVERY_PROXY_WINDOW=enabled)
                self.window.touch()
                self.quiet()
                self.exchange(client=self.udp("127.0.0.2"))
                self.proxy("open", fails=True)

    def test_strict_requires_the_original_gateway(self):
        self.start()
        self.window.touch()
        self.exchange()
        original = self.routes.read_text()
        for invalid in ("", original.replace("eth0", "eth1"),
                        original.replace("0003", "0001"),
                        original.replace("FE00007F", "0100007F"),
                        original.replace("FE00007F", "0200007F"),
                        original + original.splitlines(keepends=True)[1]):
            with self.subTest(route=invalid):
                peer = self.forward(b"\x01\0\0\0")
                self.routes.write_text(invalid)
                self.core.sendto(packet(b"\x01\0"), peer)
                with self.assertRaises(socket.timeout):
                    self.client.recv(4096)
                self.quiet()
                self.routes.write_text(original)
        self.exchange()

    def test_strict_no_gateway_on_startup(self):
        self.start(gateway="invalid")
        self.window.touch()
        self.quiet()
        self.routes.write_text(self.routes.read_text().replace("invalid", "FE00007F"))
        self.quiet()

    def test_strict_reopen_discards_pending_reply(self):
        self.start()
        self.window.touch()
        peer = self.forward(b"\x01\0\0\0")
        self.window.unlink()
        self.window.touch()
        self.core.sendto(packet(b"\x01\0"), peer)
        with self.assertRaises(socket.timeout):
            self.client.recv(4096)
        self.exchange()

    def test_proxy_and_direct_windows_are_independent(self):
        self.start(cidrs="127.0.0.2/32", UOS_DISCOVERY_PROXY_WINDOW="true")
        direct = self.udp("127.0.0.2")
        direct.settimeout(0.2)
        self.assertEqual(self.proxy("status"), "closed")
        self.window.touch()
        self.quiet()
        self.exchange(client=direct)
        self.window.unlink()
        self.assertEqual(self.proxy("open"), "open")
        opened = self.proxy_window.read_text()
        self.assertEqual(self.proxy("status"), "open")
        self.assertEqual(self.proxy("open"), "open")
        self.assertEqual(self.proxy_window.read_text(), opened)
        self.quiet(client=direct)
        self.exchange()
        self.exchange(b"\x02\x08\0\0", b"\x02\x09")
        self.assertEqual(self.proxy("close"), "closed")
        self.assertEqual(self.proxy("status"), "closed")
        self.quiet()

    def test_temporary_direct_fallback_is_explicit_and_bounded(self):
        self.start(cidrs="127.0.0.2/32", UOS_DISCOVERY_PROXY_WINDOW="true")
        direct, other = self.udp("127.0.0.2"), self.udp("127.0.0.3")
        for sock in direct, other:
            sock.settimeout(0.2)
        self.proxy("open")
        self.proxy("open", "--direct", fails=True)
        self.quiet(client=direct)
        self.proxy("close")
        self.assertEqual(self.proxy("open", "--direct"), "open")
        stamp = self.proxy_window.read_text()
        self.proxy("open", "--direct")
        self.proxy("open", fails=True)
        self.assertEqual(self.proxy_window.read_text(), stamp)
        self.assertFalse(self.window.exists())
        self.exchange(client=direct)
        self.exchange()
        self.quiet(client=other)
        delayed = self.forward(b"\x01\0\0\0", direct)
        self.proxy("close")
        self.proxy("open")
        self.core.sendto(packet(b"\x01\0"), delayed)
        with self.assertRaises(socket.timeout):
            direct.recv(4096)
        self.quiet(client=direct)
        self.proxy("close")
        self.proxy("open", "--direct")
        self.proxy_window.write_text(f"{time.clock_gettime(time.CLOCK_BOOTTIME)-61} direct\n")
        self.quiet(client=direct)
        self.quiet()

    def test_direct_fallback_requires_a_list(self):
        self.start(cidrs="", UOS_DISCOVERY_PROXY_WINDOW="true")
        self.proxy("open", "--direct", fails=True)
        self.proxy("close", "--direct", fails=True)
        self.assertFalse(self.proxy_window.exists())

    def test_temporary_direct_and_proxy_share_budget(self):
        self.start(cidrs="127.0.0.2/32", UOS_DISCOVERY_PROXY_WINDOW="true")
        self.proxy("open", "--direct")
        direct = self.udp("127.0.0.2")
        for _ in range(4):
            self.exchange()
            self.exchange(client=direct)
        self.core.settimeout(0.2)
        for client in (direct, self.client):
            client.sendto(b"\x01\0\0\0", self.dest)
            with self.assertRaises(socket.timeout):
                self.core.recv(4096)
        self.assertIn("8/32 probes used", self.proxy("status", full=True))

    def test_proxy_budget_status_is_per_window(self):
        self.start(cidrs="127.0.0.2/32", UOS_DISCOVERY_PROXY_WINDOW="true")
        direct = self.udp("127.0.0.2")
        self.proxy("open", "--direct")
        marker = self.proxy_window.read_text()
        self.assertNotIn("/32", self.proxy("status", full=True))
        self.window.touch()
        self.exchange(client=direct)  # The five-minute window is independent.
        self.assertNotIn("/32", self.proxy("status", full=True))
        self.window.unlink()
        self.exchange()
        self.forward(b"\x01\0\0\0", direct)  # Count admission even without a reply.
        for _ in range(2):
            status = self.proxy("status", full=True)
            self.assertTrue(status.startswith("open via "))
            self.assertIn("with trusted direct replies (2/32 probes used)", status)
        self.assertEqual(self.proxy_window.read_text(), marker)
        self.assertEqual(self.usage.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.usage.read_text(), marker.split()[0] + " 2\n")
        self.proxy("close")
        self.assertEqual(self.proxy("status", full=True), "closed")
        self.proxy("open")
        self.assertNotIn("/32", self.proxy("status", full=True))
        self.exchange()
        self.assertIn("(1/32 probes used)", self.proxy("status", full=True))
        self.forwarder.terminate()
        self.forwarder.wait(timeout=3)
        self.assertNotIn("/32", self.proxy("status", full=True))

    def test_proxy_counter_failure_does_not_affect_admission(self):
        self.start(cidrs="", UOS_DISCOVERY_PROXY_WINDOW="true")
        self.proxy("open")
        marker = self.proxy_window.read_text()
        self.exchange()
        self.assertIn("(1/32 probes used)", self.proxy("status", full=True))
        # Restrict only the disposable forwarder. The next write will be short.
        resource.prlimit(self.forwarder.pid, resource.RLIMIT_FSIZE, (1, 1))
        for _ in range(7):
            self.exchange()
        self.core.settimeout(0.2)
        self.client.sendto(b"\x01\0\0\0", self.dest)
        with self.assertRaises(socket.timeout):
            self.core.recv(4096)
        self.assertNotIn("/32", self.proxy("status", full=True))
        self.assertEqual(self.proxy_window.read_text(), marker)
        self.proxy("close")
        self.quiet()

    def test_proxy_counter_rejects_invalid_files(self):
        self.start(cidrs="", UOS_DISCOVERY_PROXY_WINDOW="true")
        self.proxy("open")
        self.exchange()
        stamp = self.proxy_window.read_text().strip()
        for record in ("", f"{stamp} 33\n", f"{stamp} 1\nextra\n"):
            self.usage.write_text(record)
            self.assertNotIn("/32", self.proxy("status", full=True))
        self.usage.unlink()
        self.usage.symlink_to(self.proxy_window)
        self.exchange()
        self.assertEqual(self.proxy_window.read_text(), stamp + "\n")
        self.assertNotIn("/32", self.proxy("status", full=True))
        self.usage.unlink()
        os.mkfifo(self.usage)
        self.assertNotIn("/32", self.proxy("status", full=True))

    def test_proxy_expiry_and_invalid_markers(self):
        self.start(cidrs="", UOS_DISCOVERY_PROXY_WINDOW="true")
        self.proxy("open")
        opened = float(self.proxy_window.read_text())
        for stamp in [f"{opened - 61}\n", f"{opened + 61}\n", "", f"{opened}\nextra\n"]:
            with self.subTest(stamp=stamp):
                self.proxy_window.write_text(stamp)
                self.proxy_window.touch()
                self.assertEqual(self.proxy("status"), "closed")
                self.quiet()
        self.proxy("open")
        self.exchange()
        self.proxy_window.chmod(0o644)
        self.quiet()

    def test_proxy_refuses_invalid_settings(self):
        enabled = dict(UOS_DISCOVERY_PROXY_WINDOW="true")
        for cidrs, settings in [("", {}), ("", dict(enabled, UOS_MANAGEMENT_PORT="65536")),
                                ("127.0.0.0/8", enabled), ("192.0.2.0/24,invalid", enabled)]:
            with self.subTest(cidrs=cidrs, settings=settings):
                self.start(cidrs=cidrs, **settings)
                self.proxy("open", fails=True)
                self.assertFalse(self.proxy_window.exists())
                self.proxy_window.touch(mode=0o600)
                self.proxy_window.write_text(f"{time.clock_gettime(time.CLOCK_BOOTTIME)}\n")
                self.quiet()

    def test_proxy_ambiguous_route(self):
        self.start(cidrs="", UOS_DISCOVERY_PROXY_WINDOW="true")
        self.proxy("open")
        self.exchange()
        with self.routes.open("a") as routes:
            routes.write("eth0 00000000 0200007F 0003 0 0 0 00000000 0 0 0\n")
        self.quiet()
        self.proxy("open", fails=True)
        self.proxy("close")

    def test_proxy_reopen_discards_pending_reply(self):
        self.start(cidrs="", UOS_DISCOVERY_PROXY_WINDOW="true")
        self.proxy("open")
        peer = self.forward(b"\x01\0\0\0")
        self.proxy("close")
        self.proxy("open")
        self.core.sendto(packet(b"\x01\0"), peer)
        with self.assertRaises(socket.timeout):
            self.client.recv(4096)
        self.exchange()

    def test_proxy_limits_cover_all_source_ports(self):
        self.start(cidrs="", UOS_DISCOVERY_PROXY_WINDOW="true")
        self.proxy("open")
        other = self.udp()
        self.core.settimeout(0.2)
        for batch in range(4):
            for _ in range(8):
                self.exchange()
            if batch == 0:
                other.sendto(b"\x01\0\0\0", self.dest)
                with self.assertRaises(socket.timeout):
                    self.core.recv(4096)
            time.sleep(1.05)  # Age out the rolling second, including after probe 32.
        self.proxy("open")  # No renewal or reset of the total budget.
        self.assertIn("(32/32 probes used)", self.proxy("status", full=True))
        other.sendto(b"\x01\0\0\0", self.dest)
        with self.assertRaises(socket.timeout):
            self.core.recv(4096)
        self.proxy("close")
        self.proxy("open")
        self.exchange(client=other)

    def test_device_announcements_stay_one_way(self):
        self.start(cidrs="127.0.0.2/32", UOS_DISCOVERY_PROXY_WINDOW="true")
        direct = self.udp("127.0.0.2")
        direct.settimeout(0.2)
        fields = tlv(1, b"\x02\0\0\0\0\x01") + tlv(11, b"lab") + tlv(20, b"test-switch")
        announcement = b"\x01\0" + struct.pack("!H", len(fields)) + fields
        # quiet() checks byte-for-byte delivery and absence of a return packet.
        self.quiet(announcement)
        self.window.touch()
        self.quiet(announcement, direct)
        self.window.unlink()
        self.proxy("open")
        self.quiet(announcement)
        self.quiet(b"\x01\0\0\0extra")
        self.quiet(b"\x01\0\0")
        self.exchange()

    def test_overlapping_queries_keep_their_own_replies(self):
        self.start()
        self.window.touch()
        second = self.udp()
        first_peer = self.forward(b"\x01\0\0\0")
        second_peer = self.forward(b"\x02\x08\0\0", second)
        self.assertNotEqual(first_peer, second_peer)
        # Return the second reply first, with a duplicate of each reply.
        for peer, header in [(second_peer, b"\x02\x09"), (first_peer, b"\x01\0")]:
            for _ in range(2):
                self.core.sendto(packet(header), peer)
        for client, header in [(self.client, b"\x01\0"), (second, b"\x02\x09")]:
            self.assertEqual(client.recvfrom(4096), (packet(header, IP, 10443), self.dest))
            client.settimeout(0.2)
            with self.assertRaises(socket.timeout):
                client.recv(4096)

    def test_reject_invalid_replies(self):
        self.start()
        self.window.touch()
        h = b"\x01\0"
        peer = self.forward(h + b"\0\0")
        self.udp().sendto(packet(h), peer)
        for bad in [packet(h)[:-1], packet(b"\x02\x09"), packet(h, fields=False),
                    packet(h, model=b"other"), packet(h, port=8443), h + b"\0\3\x02\0\xff"]:
            self.core.sendto(bad, peer)
        with self.assertRaises(socket.timeout):
            self.client.recv(4096)
        self.window.unlink()
        self.core.sendto(packet(h), peer)
        with self.assertRaises(socket.timeout):
            self.client.recv(4096)

    def test_default(self):
        self.start(cidrs="", UOS_MANAGEMENT_IP="")
        self.window.touch()
        self.quiet()

    def test_positional(self):
        self.start(args=True)
        self.window.touch()
        self.quiet()

    def test_other_network(self):
        self.start(cidrs="192.0.2.0/24")
        self.window.touch()
        self.quiet()

    def test_invalid_list(self):
        self.start(cidrs="127.0.0.1/32,invalid")
        self.window.touch()
        self.quiet()


class Report(unittest.TestCase):
    fixture = "// stock Core, no dependency on report syntax"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.stock = self.base / "service.js"
        self.stock.write_text(self.fixture)
        self.unit = self.base / "vendor/unifi-core.service"
        self.unit.parent.mkdir()
        self.command = "/usr/bin/node24 --expose-gc $UNIFI_CORE_HEAP_OPTS"
        self.unit.write_text(f"[Service]\nType=notify\nExecStart={self.command} {self.stock}\n")
        self.helper = self.base / "report.sh"
        self.dropin = self.base / "unifi-core.service.d/99-uos-lan-report.conf"
        node = shutil.which("node24") or shutil.which("node")
        src = (ROOT / "uos-lan-report.sh").read_text()
        # Stub only network readiness. The HTTP tests exercise the real
        # adapter on ephemeral loopback ports.
        adapter = self.base / "endpoint.cjs"
        source = (ROOT / "uos-endpoint.cjs").read_text()
        source = source.replace("await ready(ip);", 'if (process.env.UOS_TEST_FAIL_CLOUD) throw Error();')
        source = source.replace("await readyLocal();", 'if (process.env.UOS_TEST_FAIL_LOCAL) throw Error();')
        adapter.write_text(source)
        src = src.replace("/usr/local/sbin/uos-endpoint.cjs", str(adapter))
        for path in ["/usr/share/unifi-core/app", "/usr/lib/systemd/system",
                     "/etc/systemd/system", "/run/systemd/system", "/run"]:
            src = src.replace(path, str(self.unit.parent if path.startswith("/usr/lib/") else self.base))
        self.helper.write_text(src.replace("/usr/bin/node24", node))
        self.unit.write_text(self.unit.read_text().replace("/usr/bin/node24", node))

    def invoke(self, *args, **settings):
        return subprocess.run(["sh", self.helper, *args], capture_output=True, text=True,
                              env={**ENV, **ENDPOINT, "NODE_CONFIG": self.config, **settings})

    config = '{"discovery":{"discoveryClientUrl":"http://host.docker.internal:11002"},"keep":true}'

    def launch(self, mode="--launch", **settings):
        result = self.invoke(mode, "printenv", "NODE_CONFIG", **settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_local_discovery_uses_stock_core_without_cloud_adapter(self):
        result = self.invoke("--configure-discovery")
        self.assertEqual(result.returncode, 0, result.stderr)
        unit = self.dropin.read_text()
        self.assertIn("--launch-discovery ", unit)
        self.assertIn("--expose-gc $UNIFI_CORE_HEAP_OPTS " + str(self.stock), unit)
        self.assertIn("ExecStartPost=-/bin/rm -f " + str(self.base / "uos-lan-report/pending"), unit)
        self.assertNotIn("uos-endpoint", unit)
        self.assertFalse((self.base / "uos-endpoint.service").exists())
        # The URL is the entire change, even with a non-default published HTTPS port.
        for url, ports in [
            ("http://host.docker.internal:11002", {}),
            ("http://host.containers.internal:11002/", {"ports": {"https": 443, "other": 9443}}),
        ]:
            with self.subTest(url=url):
                data = {"discovery": {"discoveryClientUrl": url, "active": True},
                        "keep": {"items": ["a", "b"]}, **ports}
                actual = self.launch("--launch-discovery", NODE_CONFIG=json.dumps(data), UOS_TEST_FAIL_CLOUD="1")
                data["discovery"]["discoveryClientUrl"] = "http://127.0.0.1:11002"
                self.assertEqual(json.loads(actual), data)
                # Simulate the post-start cleanup after Core reports readiness.
                (self.base / "uos-lan-report/pending").unlink()
        self.assertEqual(self.stock.read_text(), self.fixture)

    def test_local_discovery_failed_start_reverts_for_this_boot(self):
        run = self.base / "uos-lan-report"
        self.assertNotEqual(self.launch("--launch-discovery"), self.config)
        self.assertTrue((run / "pending").exists())
        self.assertEqual(self.launch("--launch-discovery"), self.config)
        self.assertTrue((run / "stock").exists())
        (run / "pending").unlink(missing_ok=True)
        self.assertEqual(self.launch("--launch-discovery"), self.config)

    def test_local_discovery_unavailable_keeps_original_settings(self):
        self.assertEqual(self.launch("--launch-discovery", UOS_TEST_FAIL_LOCAL="1"), self.config)
        self.assertFalse((self.base / "uos-lan-report/pending").exists())
        self.assertTrue((self.base / "uos-lan-report/stock").exists())

    def test_local_discovery_preserves_unrecognised_config(self):
        urls = ["http://custom.test:11002", "http://localhost:11002", "http://127.0.0.1:11002",
                "https://host.docker.internal:11002", "http://host.docker.internal:11012",
                "http://host.docker.internal:11002/path", "http://host.docker.internal:11002?q=x",
                "http://host.docker.internal:11002#fragment", "http://user@host.docker.internal:11002",
                "http://host.docker.internal.example:11002", None, ["http://host.docker.internal:11002"]]
        configs = ["{broken", "{}", "null", '{"discovery":{}}']
        configs.extend(json.dumps({"discovery": {"discoveryClientUrl": url}, "keep": "private-fixture"})
                       for url in urls)
        for config in configs:
            with self.subTest(config=config):
                result = self.invoke("--launch-discovery", "printenv", "NODE_CONFIG", NODE_CONFIG=config)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, config + "\n")
                self.assertNotIn("private-fixture", result.stderr)
                self.assertFalse((self.base / "uos-lan-report/pending").exists())
                (self.base / "uos-lan-report/stock").unlink(missing_ok=True)

    def test_override_and_failed_start(self):
        self.assertEqual(self.invoke("--configure").returncode, 0)
        self.assertIn("User=uos-endpoint", (self.base / "uos-endpoint.service").read_text())
        self.assertIn("--expose-gc $UNIFI_CORE_HEAP_OPTS " + str(self.stock), self.dropin.read_text())
        config = json.loads(self.launch(UOS_TEST_FAIL_LOCAL="1"))
        self.assertEqual(config["ports"]["https"], 10443)
        self.assertEqual(config["discovery"]["discoveryClientUrl"], "http://127.0.0.1:11012")
        self.assertTrue(config["keep"])
        self.assertEqual(self.stock.read_text(), self.fixture)
        (self.base / "uos-lan-report/pending").unlink()
        self.assertEqual(json.loads(self.launch()), config)
        self.assertEqual(self.launch(), self.config)

    def test_custom_unit(self):
        self.unit.write_text("[Service]\nType=simple\nExecStart=/custom\n")
        for mode in ("--configure", "--configure-discovery"):
            self.assertNotEqual(self.invoke(mode).returncode, 0)
            self.assertFalse(self.dropin.exists())

    def test_existing_launch_override_is_respected(self):
        custom = self.dropin.with_name("50-local.conf")
        custom.parent.mkdir()
        contents = "[Service]\nExecStart=\nExecStart=/opt/local/start-core\n"
        custom.write_text(contents)
        for mode in ("--configure", "--configure-discovery"):
            self.assertNotEqual(self.invoke(mode).returncode, 0)
            self.assertFalse(self.dropin.exists())
            self.assertEqual(custom.read_text(), contents)

    def test_changed_layout_and_reconfiguration(self):
        self.stock.write_text("// different Core implementation")
        self.assertEqual(json.loads(self.launch())["ports"]["https"], 10443)
        (self.base / "uos-lan-report/pending").unlink()
        self.assertEqual(json.loads(self.launch(UOS_MANAGEMENT_PORT="11443"))["ports"]["https"], 11443)
        self.assertEqual(self.stock.read_text(), "// different Core implementation")
        self.assertFalse(list(self.base.glob("*.generated.js")))

    def test_stock_fallback(self):
        for settings in [{"NODE_CONFIG": "broken"}, {"NODE_CONFIG": "{}"},
                         {"UOS_MANAGEMENT_IP": "invalid"}, {"UOS_MANAGEMENT_PORT": "65536"}]:
            self.assertEqual(self.launch(**settings), settings.get("NODE_CONFIG", self.config))
            self.assertEqual(self.stock.read_text(), self.fixture)
            (self.base / "uos-lan-report/stock").unlink()


if __name__ == "__main__":
    unittest.main()
