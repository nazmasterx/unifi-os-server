"""Run from a trusted UniFi OS Server checkout on Debian with Python 3.

Use the entrypoint's migration code and its systemd worker with disposable paths.
No container, systemd daemon, actual package installations or root access needed.
"""
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest


SOURCE = Path("uos-entrypoint.sh").read_text(encoding="utf-8")
MIGRATE = SOURCE.split("# Migration to Trixie", 1)[1].split("# Log v5 mounts", 1)[0]
GUARD = SOURCE[SOURCE.index("# Keep the bundled Network"):SOURCE.index("# Reinstall apps recorded")]
HELPER = Path("uos-network-version.sh").read_text()
UNIT = SOURCE.split("uos-reinstall-apps.service <<'EOF'\n", 1)[1].split("\nEOF", 1)[0]
# This unit uses line continuations and systemd's literal dollar escape.
COMMAND = UNIT.split("ExecStart=", 1)[1].split("\n\n[Install]", 1)[0]
SHELL, FLAGS, RETRY = shlex.split(COMMAND.replace("\\\n", " ").replace("$$", "$"))
assert SHELL == "/bin/bash" and FLAGS in ("-c", "-ec")

# Force an actual write error in a child process without filling a real volume.
LIMIT = "trap '' XFSZ; ulimit -f 0"
# Send only the second app name to the Linux test device that reports ENOSPC.
FULL = """
echo() {
    if [[ $* == two ]]; then builtin echo "$@" >/dev/full; else builtin echo "$@"; fi
}
"""
STUBS = """
chown() { :; }
dpkg-query() {
    if [[ "${!#}" == unifi ]]; then
        command dpkg-query "$@"
    elif [[ "${!#}" == bundled ]]; then
        if [[ "$*" == *Status* ]]; then echo 'install ok installed'; else echo 1.0; fi
    else return 1; fi
}
uos() {
    [[ $1 == runnable && $2 == install ]] || exit 91
    echo "install $3"
    if [[ $DRAIN == yes ]]; then cat >/dev/null; fi
    [[ $3 != "$FAIL" ]]
}
"""


def sandbox(script):
    script = script.replace("/usr/local/sbin/uos-network-version", "./version-check")
    script = script.replace("/run/systemd/", "./run/systemd/")
    script = script.replace("/persistent", "./state").replace("/var/lib/", "./lib/")
    script = script.replace("/var/log/", "./log/").replace("/data/", "./data/")
    paths = script.replace("/dev/null", "").replace("ExecCondition=/bin/bash ", "")
    paths = paths.replace("'/^unifi=/p'", "")
    if re.search(r"""(?:^|[\s"'=<>])/[a-zA-Z0-9_.-]""", paths, re.M):
        raise ValueError("Unrecognised absolute path in fixture")
    return script


class ReinstallTests(unittest.TestCase):
    def setUp(self):
        space = tempfile.TemporaryDirectory()
        self.addCleanup(space.cleanup)
        self.root = Path(space.name)
        self.state = self.root / "state"
        self.cache = self.state / "dpkg/bullseye"
        self.actions = self.cache / "actions"
        self.actions.mkdir(parents=True)
        (self.state / ".config").mkdir()
        (self.state / ".config/version").write_text("UOSSERVER.0000000.5.1.42.0000000\n")
        self.marker = self.state / ".migrated60"
        self.queue = self.state / ".migrated60-apps"
        (self.actions / "one").write_text("unpack\n")
        (self.actions / "two").write_text("unpack\n")

    def invoke(self, worker=False, hook="", code=MIGRATE, **extra):
        script = STUBS + hook + "\n" + sandbox(RETRY if worker else code)
        return subprocess.run([SHELL, FLAGS if worker else "-c", script],
                              text=True, capture_output=True, cwd=self.root,
                              stdin=subprocess.DEVNULL, timeout=10,
                              env=dict(PATH=str(self.root) + os.pathsep + os.defpath, LC_ALL="C", APP_MODEL="UOSSERVER", **extra))

    def check_migration_error(self, hook):
        self.queue.write_text("previous\n")
        failed = self.invoke(hook=hook)
        if hook == FULL:
            self.assertIn("No space left on device", failed.stderr)
        self.assertNotEqual(failed.returncode, 0, failed.stderr)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.queue.read_text(), "previous\n")
        self.assertEqual((self.actions / "two").read_text(), "unpack\n")
        self.assertNotIn("Migrated to Debian 13!", failed.stdout)
        self.assertEqual(list(self.state.glob(".migrated60-apps.*")), [])
        retry = self.invoke()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.queue.read_text(), "one\ntwo\n")
        self.assertTrue(self.marker.is_file())
        self.assertFalse(self.cache.exists())

    def test_write_limit_during_migration(self):
        self.check_migration_error(LIMIT)

    def test_no_space_after_first_app(self):
        self.check_migration_error(FULL)

    def test_failed_action_read(self):
        self.check_migration_error('cat() { if [[ $1 == */two ]]; then return 1; fi; command cat "$@"; }')

    def test_failed_staging(self):
        self.check_migration_error("mktemp() { return 1; }")

    def test_failed_sync(self):
        self.check_migration_error("sync() { return 1; }")

    def test_failed_rename(self):
        self.check_migration_error("mv() { return 1; }")

    def test_only_missing_unpacked_apps(self):
        (self.actions / "bundled").write_text("unpack\n")
        (self.actions / "ignored").write_text("remove\n")
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.queue.read_text(), "one\ntwo\n")
        self.assertTrue(self.marker.exists())

    def cache_package(self, version):
        (self.actions / "bundled").write_text("unpack\n")
        control = self.root / "build/DEBIAN/control"
        control.parent.mkdir(parents=True, exist_ok=True)
        control.write_text(f"Package: bundled\nVersion: {version}\nArchitecture: all\n"
                           "Maintainer: Test <test@example.invalid>\nDescription: test package\n")
        target = self.cache / "packages" / f"bundled_{version}_all.deb"
        target.parent.mkdir(exist_ok=True)
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", "build", str(target)],
                       cwd=self.root, check=True, stdout=subprocess.DEVNULL)
        return target

    def test_same_and_older_versions_skipped(self):
        self.cache_package("1.0")
        self.cache_package("1.0~rc1")
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.queue.read_text(), "one\ntwo\n")

    def test_newer_version_queued_once_even_after_unreadable_sibling(self):
        self.cache_package("0.9").write_bytes(b"truncated")
        self.cache_package("1.0-1")
        self.cache_package("1.1")
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.queue.read_text(), "bundled\none\ntwo\n")

    def check_version_retry(self, hook="", truncate=False):
        package = self.cache_package("1.0-1")
        original = package.read_bytes()
        if truncate:
            package.write_bytes(original[:48])
        previous = package.read_bytes()
        self.queue.write_text("previous\n")
        failed = self.invoke(hook=hook)
        self.assertNotEqual(failed.returncode, 0, failed.stderr)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.queue.read_text(), "previous\n")
        self.assertEqual(package.read_bytes(), previous)
        if truncate:
            package.write_bytes(original)
        retry = self.invoke()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.queue.read_text(), "bundled\none\ntwo\n")
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.cache.exists())

    def test_damaged_cache_retry_after_repair(self):
        self.cache_package("0.9")
        self.check_version_retry(truncate=True)

    def test_fatal_status_query_error(self):
        self.check_version_retry('dpkg-query() { return 2; }')

    def test_failed_installed_version_read(self):
        self.check_version_retry('dpkg-query() { [[ "$*" == *Status* ]] || return 2; echo "install ok installed"; }')

    def test_missing_cached_version_field(self):
        self.check_version_retry("dpkg-deb() { return 0; }")

    def test_comparison_error(self):
        self.check_version_retry('dpkg() { [[ $1 != --compare-versions ]] || return 2; command dpkg "$@"; }')

    def test_cannot_save_outdated_app(self):
        self.check_version_retry(FULL.replace("== two", "== bundled"))

    def test_empty_actions(self):
        for file in self.actions.iterdir():
            file.unlink()
        self.assertEqual(self.invoke().returncode, 0)
        self.assertFalse(self.queue.exists())
        self.assertTrue(self.marker.exists())

    def test_completed_migration_keeps_outstanding_work(self):
        self.marker.touch()
        self.queue.write_text("remaining\n")
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.queue.read_text(), "remaining\n")

    def check_worker_error(self, hook):
        self.queue.write_text("one\ntwo\n")
        result = self.invoke(worker=True, hook=hook, FAIL="two")
        if hook == FULL:
            self.assertIn("No space left on device", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.queue.read_text(), "one\ntwo\n")
        self.assertEqual(self.invoke(worker=True, FAIL="two").returncode, 1)
        self.assertEqual(self.queue.read_text(), "two\n")
        retry = self.invoke(worker=True)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(retry.stdout, "install two\n")
        self.assertFalse(self.queue.exists())

    def test_worker_cannot_save_failures(self):
        self.check_worker_error(LIMIT)

    def test_worker_no_space_during_retry(self):
        self.check_worker_error(FULL)

    def test_worker_cannot_sync_failures(self):
        self.check_worker_error("sync() { return 1; }")

    def test_worker_cannot_publish_failures(self):
        self.check_worker_error("mv() { return 1; }")

    def test_worker_stdin_does_not_consume_next_app(self):
        self.queue.write_text("one\ntwo\n")
        result = self.invoke(worker=True, DRAIN="yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "install one\ninstall two\n")
        self.assertFalse(self.queue.exists())

    def test_worker_retains_only_failed_apps(self):
        self.queue.write_text("one\ntwo\n")
        result = self.invoke(worker=True, FAIL="one")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "install one\ninstall two\n")
        self.assertEqual(self.queue.read_text(), "one\n")
        self.assertEqual(self.invoke(worker=True).returncode, 0)
        self.assertFalse(self.queue.exists())


class NetworkTests(unittest.TestCase):
    # Reuse the disposable filesystem and the entrypoint and worker runners.
    setUp = ReinstallTests.setUp
    invoke = ReinstallTests.invoke
    old = "10.6.109-36013-1"
    target = "10.6.111-36015-1"

    def network(self):
        for file in self.actions.iterdir():
            file.unlink()
        (self.root / "version-check").write_text(sandbox(HELPER))
        query = self.root / "dpkg-query"
        query.write_text("""#!/bin/bash
[[ ${!#} == unifi ]] || exit 1
if [[ "$*" == *Status* ]]; then cat status; else cat version; fi
""")
        query.chmod(0o755)
        self.dropin = self.root / "run/systemd/system/unifi.service.d/70-uos-migration.conf"
        self.installed(self.old)
        self.record = f"unifi={self.target}\n"
        return self.archive(self.target)

    def installed(self, version, state="installed"):
        (self.root / "version").write_text(version)
        (self.root / "status").write_text(f"install ok {state}")

    def archive(self, version, distro="bullseye", name="unifi", arch="all"):
        folder = self.state / "dpkg" / distro
        for path in ("actions", "packages"):
            (folder / path).mkdir(exist_ok=True, parents=True)
        (folder / "actions/unifi").write_text("unpack\n")
        control = self.root / "pkg/DEBIAN/control"
        control.parent.mkdir(parents=True, exist_ok=True)
        control.write_text(f"Package: {name}\nVersion: {version}\nArchitecture: {arch}\n"
                           "Maintainer: Test <test@example.invalid>\nDescription: test package\n")
        deb = folder / "packages" / f"unifi_{version}_{arch}.deb"
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", "pkg", str(deb)],
                       cwd=self.root, check=True, stdout=subprocess.DEVNULL)
        return deb

    def migrate(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.queue.read_text(), self.record)
        self.assertFalse(self.cache.exists())
        self.assertTrue(self.marker.exists())

    def start(self):
        guard = self.invoke(code=GUARD)
        self.assertEqual(guard.returncode, 0, guard.stderr)
        command = self.dropin.read_text().split("ExecCondition=", 1)[1]
        return subprocess.run(shlex.split(command), cwd=self.root, text=True, capture_output=True,
                              env=dict(PATH=str(self.root) + os.pathsep + os.defpath))

    def test_offline_retry_then_installed_and_cached(self):
        self.network()
        self.migrate()
        self.assertEqual(self.start().returncode, 1)
        worker = self.invoke(worker=True, FAIL="unifi")
        self.assertEqual(worker.returncode, 1)
        self.assertEqual(worker.stdout, "install unifi\n")
        self.assertEqual(self.queue.read_text(), self.record)
        self.dropin.unlink()
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.start().returncode, 1)
        self.installed(self.target, "half-configured")
        self.assertEqual(self.start().returncode, 0)
        self.archive(self.target, "trixie")
        self.assertEqual(self.invoke(worker=True).returncode, 1)
        self.assertEqual(self.queue.read_text(), self.record)
        self.installed(self.target)
        worker = self.invoke(worker=True)
        self.assertEqual(worker.returncode, 0, worker.stderr)
        self.assertEqual(worker.stdout, "")
        self.assertFalse(self.queue.exists())
        self.assertEqual(self.invoke(code=GUARD).returncode, 0)
        self.assertFalse(self.dropin.exists())

    def test_zero_exit_without_complete_upgrade_still_retries(self):
        self.network()
        self.migrate()
        self.queue.write_text("one\n" + self.record + "two\n")
        worker = self.invoke(worker=True)
        self.assertEqual(worker.stdout, "install one\ninstall unifi\ninstall two\n")
        self.assertEqual(worker.returncode, 1)
        self.assertEqual(self.queue.read_text(), self.record)
        self.installed(self.target)
        self.assertEqual(self.invoke(worker=True).returncode, 1)
        self.archive(self.old, "trixie")
        self.assertEqual(self.invoke(worker=True).returncode, 1)
        self.assertEqual(self.queue.read_text(), self.record)

    def test_newer_installer_result_satisfies_minimum(self):
        self.network()
        self.migrate()
        version = "10.6.112-1"
        self.archive(version, "trixie")
        result = self.invoke(worker=True, hook=f'uos() {{ echo {version} > version; }}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.queue.exists())

    def test_ambiguous_cache_requires_repair(self):
        self.network()
        other = self.archive("10.6.112-1")
        self.queue.write_text("previous\n")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.queue.read_text(), "previous\n")
        self.assertFalse(self.marker.exists())
        other.unlink()
        self.migrate()

    def test_bad_archive_never_discards_cache(self):
        deb = self.network()
        deb.unlink()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.archive(self.target, name="unrelated")
        self.assertNotEqual(self.invoke().returncode, 0)
        deb.unlink()
        foreign = self.archive(self.target, arch="s390x" if os.uname().machine != "s390x" else "amd64")
        self.assertNotEqual(self.invoke().returncode, 0)
        foreign.unlink()
        self.archive(self.target).write_bytes(b"damaged")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertEqual(deb.read_bytes(), b"damaged")
        self.archive(self.target).rename(deb.with_name("unifi_1.0_all.deb"))
        self.migrate()

    def test_current_or_newer_image_needs_no_guard(self):
        self.network()
        self.installed(self.target)
        self.assertEqual(self.invoke().returncode, 0)
        self.assertFalse(self.queue.exists())
        self.assertEqual(self.invoke(code=GUARD).returncode, 0)
        self.assertFalse(self.dropin.exists())

    def test_failed_query_prevents_start(self):
        self.network()
        self.migrate()
        (self.root / "version").unlink()
        self.assertNotEqual(self.start().returncode, 0)

    def test_duplicate_or_invalid_version_record_stops_setup(self):
        self.network()
        for bad in ("unifi=\n", "unifi=10.6;false\n", self.record * 2):
            self.queue.write_text(bad)
            self.assertNotEqual(self.invoke(code=GUARD).returncode, 0)
            self.assertFalse(self.dropin.exists())

    def test_interrupted_cleanup_keeps_versioned_retry(self):
        self.network()
        hook = """
rm() {
    if [[ $1 == -rf && $2 == ./state/dpkg/bullseye ]]; then
        command rm -f "$2/actions/unifi"
        exit 88
    fi
    command rm "$@"
}
"""
        self.assertEqual(self.invoke(hook=hook).returncode, 88)
        self.assertTrue(self.actions.exists())
        self.assertFalse((self.actions / "unifi").exists())
        self.assertEqual(self.queue.read_text(), self.record)
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.queue.read_text(), self.record)
        self.assertEqual(self.start().returncode, 1)

    def test_marker_failure_keeps_cache_and_retry(self):
        self.network()
        result = self.invoke(hook="touch() { return 1; }")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.actions / "unifi").exists())
        self.assertEqual(self.queue.read_text(), self.record)
        self.migrate()

    def test_truncated_payload_cannot_complete_retry(self):
        self.network()
        self.migrate()
        self.installed(self.target)
        archive = self.archive(self.target, "trixie")
        data = archive.read_bytes()
        archive.write_bytes(data[:data.index(b"data.tar")])
        metadata = subprocess.check_output(["dpkg-deb", "-f", str(archive), "Version"], text=True)
        self.assertEqual(metadata.strip(), self.target)
        self.assertEqual(self.invoke(worker=True).returncode, 1)
        self.assertEqual(self.queue.read_text(), self.record)
        archive.write_bytes(data)
        self.assertEqual(self.invoke(worker=True).returncode, 0)
        self.assertFalse(self.queue.exists())

    def test_missing_image_package_still_queues_network(self):
        self.network()
        self.assertEqual(self.invoke(hook="dpkg-query() { return 1; }").returncode, 0)
        self.assertEqual(self.queue.read_text(), self.record)

    def test_unconfigured_same_version_still_queues_network(self):
        self.network()
        self.installed(self.target, "unpacked")
        self.migrate()

    def test_no_newline_does_not_lose_retry(self):
        self.network()
        self.queue.write_text(self.record.rstrip())
        self.assertEqual(self.start().returncode, 1)
        self.assertEqual(self.invoke(worker=True, FAIL="unifi").returncode, 1)
        self.assertEqual(self.queue.read_text(), self.record)

    def test_plain_pending_queue_stays_compatible(self):
        self.network()
        self.queue.write_text("unifi\n")
        self.assertEqual(self.invoke(code=GUARD).returncode, 0)
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.invoke(worker=True).stdout, "install unifi\n")
        self.assertFalse(self.queue.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
