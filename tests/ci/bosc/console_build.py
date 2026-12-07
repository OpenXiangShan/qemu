"""Current-source console fixtures; locked guest inputs. GPL-2.0-or-later."""
from common import HERE, SOURCE, run_logged, sha256
from kmh_checkpoint_initrd import busybox_from_cpio


def build_fixtures(work, bundle, cases):
    if not cases:
        return {}
    dest = bundle / "virtio-console"
    dest.mkdir()
    if any(c["scenario"] == "backend" for c in cases):
        build_dir = work / "console-backend-build"
        run_logged(["make", "-C", SOURCE / "my-virtio-lib", "BUILD_DIR=" + str(build_dir),
                    "test-console"], work / "console-backend-build.log", timeout=60)
        (dest / "backend-smoke").write_bytes((build_dir / "tests/console_backend_smoke").read_bytes())
        (dest / "backend-smoke").chmod(0o755)
    if any(c["scenario"] == "linux" for c in cases):
        run_logged(["riscv64-linux-gnu-gcc", "-static", "-O2", "-Wall", "-Wextra", "-Werror",
                    "-Wl,--build-id=none", HERE / "virtio-console/guest.c", "-o", dest / "probe"],
                   work / "console-guest-build.log", timeout=120)
    return {str(p.relative_to(bundle)): sha256(p) for p in dest.iterdir()}


def create_initrd(archive, probe, output):
    data = bytearray()
    inode = 0

    def add(name, mode, payload=b"", major=0, minor=0):
        nonlocal inode
        inode += 1
        fields = [inode, mode, 0, 0, 1, 0, len(payload), 0, 0, major, minor, len(name) + 1, 0]
        data.extend(b"070701" + b"".join(f"{v:08x}".encode() for v in fields))
        data.extend(name.encode() + b"\0")
        data.extend(b"\0" * (-len(data) % 4))
        data.extend(payload)
        data.extend(b"\0" * (-len(data) % 4))

    for name in ("bin", "dev", "proc", "sys"):
        add(name, 0o040755)
    add("bin/busybox", 0o100755, busybox_from_cpio(archive.read_bytes()))
    for name in ("sh", "mount", "cat", "uname"):
        add("bin/" + name, 0o120777, b"busybox")
    add("init", 0o100755, (HERE / "virtio-console/init.sh").read_bytes())
    add("console-probe", 0o100755, probe.read_bytes())
    add("dev/console", 0o020600, major=5, minor=1)
    add("TRAILER!!!", 0)
    data.extend(b"\0" * (-len(data) % 512))
    output.write_bytes(data)
