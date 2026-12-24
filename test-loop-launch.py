"""Exercise only the discovery launch section in a disposable filesystem."""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ENTRYPOINT = Path(__file__).with_name("uos-entrypoint.sh")
UNIT = "uos-discovery-client.service"
LOADERS = {"amd64": "lib64/ld-linux-x86-64.so.2", "arm64": "lib/ld-linux-aarch64.so.1"}


class LoopLaunch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = ENTRYPOINT.read_text()
        match = re.search(r"^configure_discovery_loop\(\) \{.*?^\}\n+if .*?^fi$", source, re.M | re.S)
        if not match:
            raise AssertionError("Cannot isolate the discovery launch section")
        cls.section = match.group()

    def stub(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
        path.chmod(0o700)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        self.script = re.sub(r"(?<![\w/])/(?=(?:etc|run|usr|lib|lib64)/)", f"{root}/", self.section)
        self.bin = root / "bin"
        self.bin.mkdir()
        for tool in ("grep", "cat", "mkdir", "mv"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.stub(self.bin / "dpkg-query", 'echo "$PACKAGE"')
        self.stub(root / "usr/local/sbin/uos-discovery-proxy", '[[ "$*" == status && "$PROXY" == ok ]]')
        self.core_request = root / "core-request"
        report = root / "usr/local/sbin/uos-lan-report"
        report.write_text('printf "%s" "$*" > core-request\n')
        self.client = root / "usr/bin/uos-discovery-client"
        self.stub(self.client, "exit 99")
        self.lib = root / "usr/local/lib/uos-discovery-loop.so"
        self.lib.parent.mkdir(parents=True)
        self.lib.touch()
        for loader in LOADERS.values():
            self.stub(root / loader, """
if [[ $1 == --verify ]]; then
    [[ $2 == "$CLIENT" && "$LOADER" != verify ]]
else
    [[ $1 == --preload && $2 == "$LIB" && $3 == --list && $4 == "$CLIENT" ]]
    [[ "$LOADER" == ok ]] && echo "$LIB"
fi""")
        self.vendor = root / "usr/lib/systemd/system" / UNIT
        self.vendor.parent.mkdir(parents=True)
        self.stock = f"[Service]\nType=simple\nUser=root\nExecStart={self.client}\n"
        self.vendor.write_text(self.stock)
        self.dropin = root / "run/systemd/system" / (UNIT + ".d") / "90-uos-discovery-loop.conf"

    def launch(self, **settings):
        env = dict(PATH=str(self.bin), APP_MODEL="UOSSERVER", APP_VERSION="6.0.24", ARCH="amd64",
                   UOS_DISCOVERY_PROXY_WINDOW="true",
                   CLIENT=str(self.client), LIB=str(self.lib), LOADER="ok", PROXY="ok", PACKAGE="6.0.9")
        env.update(settings)
        before = self.vendor.read_text()
        result = subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", self.script],
                                env={k: v for k, v in env.items() if v is not None},
                                cwd=self.root, capture_output=True, text=True, timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.vendor.read_text(), before)
        self.assertFalse(self.dropin.with_name(".uos-loop-new").exists())

    def test_shared_discovery_alone_configures_only_the_discovery_client(self):
        # No cmp is installed in this fixture. The vendor unit is its own inode.
        for arch, loader in LOADERS.items():
            with self.subTest(arch=arch):
                self.launch(ARCH=arch)
                self.assertEqual(self.dropin.read_text(),
                                 "[Service]\nPassEnvironment=UOS_DISCOVERY_PROXY_WINDOW\nExecStart=\n"
                                 f"ExecStart={self.root / loader} --preload {self.lib} {self.client}\n")
                self.assertEqual(list(self.root.rglob("*.conf")), [self.dropin])
                self.assertEqual(self.core_request.read_text(), "--configure-discovery")
                self.core_request.unlink()
                self.dropin.unlink()

    def test_explicit_cloud_settings_keep_the_separate_cloud_path(self):
        self.launch(UOS_CLOUD_REPORT_OVERRIDE="true")
        self.assertTrue(self.dropin.exists())
        self.assertFalse(self.core_request.exists())

    def test_disabled_or_unsupported(self):
        for settings in (dict(UOS_DISCOVERY_PROXY_WINDOW=None), dict(UOS_DISCOVERY_PROXY_WINDOW=""),
                         dict(UOS_DISCOVERY_PROXY_WINDOW="false"), dict(UOS_DISCOVERY_PROXY_WINDOW="1"),
                         dict(UOS_DISCOVERY_PROXY_WINDOW="TRUE"),
                         dict(APP_MODEL="OTHER"), dict(APP_VERSION="6.1"), dict(ARCH="other"),
                         dict(PACKAGE="6.0.10"), dict(PROXY="failed"), dict(LOADER="verify"),
                         dict(LOADER="list")):
            with self.subTest(settings=settings):
                self.launch(**settings)
                self.assertFalse(self.dropin.exists())
                self.assertFalse(self.core_request.exists())
        self.lib.unlink()
        self.launch()
        self.assertFalse(self.dropin.exists())

    def test_recreate_without_shared_discovery_uses_the_vendor_unit(self):
        self.launch()
        self.assertTrue(self.dropin.exists())
        # Compose gives each boot a new /run tmpfs. Keep the same vendor files.
        shutil.rmtree(self.root / "run")
        self.launch(UOS_DISCOVERY_PROXY_WINDOW=None)
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.vendor.read_text(), self.stock)

    def test_modified_service_keeps_its_launch(self):
        for old, new in (("Type=simple", "Type=forking"), ("User=root", "User=unifi"),
                         (str(self.client), "/custom"), ("[Service]", "[Service]\nExecStart=")):
            with self.subTest(change=new):
                self.vendor.write_text(self.stock.replace(old, new))
                self.launch()
                self.assertFalse(self.dropin.exists())

    def test_custom_units_and_dropins_are_preserved(self):
        (self.bin / "cmp").symlink_to(shutil.which("cmp"))
        for folder in ("etc/systemd/system", "run/systemd/system", "usr/lib/systemd/system"):
            override = self.root / folder / (UNIT + ".d") / "50-local.conf"
            override.parent.mkdir(parents=True)
            override.write_text("[Service]\nExecStart=/custom\n")
            self.launch()
            self.assertFalse(self.dropin.exists())
            self.assertEqual(override.read_text(), "[Service]\nExecStart=/custom\n")
            override.unlink()
        local = self.root / "etc/systemd/system" / UNIT
        local.write_text("[Service]\nExecStart=/custom\n")
        self.launch()
        self.assertFalse(self.dropin.exists())
        self.assertEqual(local.read_text(), "[Service]\nExecStart=/custom\n")
        local.write_text(self.stock)
        self.launch()
        self.assertTrue(self.dropin.exists())


if __name__ == "__main__":
    unittest.main()
