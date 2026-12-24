"""Exercise the Synology entrypoint section with a fake broker, offline."""
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

section = Path(__file__).with_name("uos-entrypoint.sh").read_text()
section = section.split("# Apply Synology patches\n", 1)[1].split("# Set UOS_SYSTEM_IP", 1)[0]
for path in ("/sys/class/dmi/id/sys_vendor", "/usr/local/libexec", "/etc/systemd/system"):
    section = section.replace(path, "." + path)
section = section.replace("/usr/sbin/rabbitmqctl", "./broker")

for platform, vendor, model, expected in (
    ("synology", "", "UOSSERVER", True),
    ("", "Synology", "UOSSERVER", True),
    ("", "Other", "UOSSERVER", False),
    ("synology", "", "PROTECT_SERVER", False),
):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        dmi = root / "sys/class/dmi/id/sys_vendor"
        dmi.parent.mkdir(parents=True)
        dmi.write_text(vendor)
        env = dict(os.environ, APP_MODEL=model, HARDWARE_PLATFORM=platform)
        for _ in range(2):  # Repeat to catch accidental append on restart.
            subprocess.run(["bash", "-ec", section], check=True, cwd=root, env=env)
        helper = root / "usr/local/libexec/uos-rabbitmq-ready"
        units = root / "etc/systemd/system/rabbitmq-server.service.d"
        conf = units / "00-uos-ready.conf"
        assert helper.exists() == conf.exists() == expected
        if not expected:
            continue
        assert conf.read_text() == "[Service]\nExecStartPost=/bin/sh ./usr/local/libexec/uos-rabbitmq-ready\n"
        assert (units / "override.conf").read_text() == "[Service]\nType=simple\n"
        for name, script in (
            ("broker", 'echo "$*" >> attempts\ntest "$(wc -l < attempts)" -ge "$READY"'),
            ("sleep", "exit 0"),
        ):
            exe = root / name
            exe.write_text("#!/bin/sh\n" + script + "\n")
            exe.chmod(0o755)
        env["PATH"] = tmp + os.pathsep + env["PATH"]
        for ready in (1, 3, 12, 13):
            (root / "attempts").write_text("")
            result = subprocess.run(["sh", str(helper)], cwd=root,
                                    env=dict(env, READY=str(ready)), capture_output=True)
            assert result.returncode == int(ready > 12)
            assert (root / "attempts").read_text() == "-q await_startup\n" * min(ready, 12)
            assert bool(result.stderr) == (ready > 12)
print("Synology detection, model gating, restart, short and bounded waits passed.")
