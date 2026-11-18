#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Assemble an offline H + STREAM workload from explicitly supplied fixed inputs.

This creates a new artifact, never modifies release inputs or publishes it.
Record the generated ext4 hash in images.lock.json before using a rebuilt input.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kmh_checkpoint_initrd import busybox_from_cpio


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("stream", "inner-qemu", "guest-kernel", "busybox-cpio", "task-runner", "memread", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    source = Path(__file__).resolve().parent / "guest"
    root = args.out / "root"
    (root / "bin").mkdir(parents=True)
    (root / "package/stream/bin").mkdir(parents=True)
    commands = []

    def run(command):
        commands.append(list(map(str, command)))
        subprocess.run(command, check=True)

    runner = args.out / "run-stream"
    run(["riscv64-linux-gnu-gcc", "-static", "-O2", "-Wall", "-Wextra", "-Werror",
         "-Wno-misleading-indentation", source / "h-stream-runner.c", "-o", runner])
    archive = bytearray()
    inode = 0

    def add(name, mode, payload=b""):
        nonlocal inode
        inode += 1
        fields = [inode, mode, 0, 0, 1, 0, len(payload), 0, 0, 0, 0, len(name) + 1, 0]
        archive.extend(b"070701" + b"".join(f"{value:08x}".encode() for value in fields))
        archive.extend(name.encode() + b"\0")
        archive.extend(b"\0" * (-len(archive) % 4))
        archive.extend(payload)
        archive.extend(b"\0" * (-len(archive) % 4))

    for name in ("bin", "dev", "proc", "sys", "tmp"):
        add(name, stat.S_IFDIR | 0o755)
    add("bin/busybox", stat.S_IFREG | 0o755, busybox_from_cpio(args.busybox_cpio.read_bytes()))
    for name in ("sh", "mount", "mkdir", "poweroff", "cat"):
        add("bin/" + name, stat.S_IFLNK | 0o777, b"busybox")
    for name, path in (("stream", args.stream), ("run-stream", runner), ("init", source / "h-stream-guest-init.sh")):
        add(name, stat.S_IFREG | 0o755, path.read_bytes())
    add("TRAILER!!!", 0)
    archive.extend(b"\0" * (-len(archive) % 512))
    (root / "guest.cpio").write_bytes(archive)
    for path, dest in ((args.inner_qemu, "bin/qemu-system-riscv64"), (args.guest_kernel, "guest.Image"),
                       (args.stream, "package/stream/bin/stream_c"), (args.task_runner, "task_runner.sh"),
                       (args.memread, "task_runner_memread"), (source / "h-stream-host.sh", "run-host.sh"),
                       (source / "h-stream-workload-run.sh", "run.sh")):
        shutil.copy2(path, root / dest)
        (root / dest).chmod(0o755)
    output = args.out / "workload.ext4"
    with output.open("wb") as stream:
        stream.truncate(96 * 1024**2)
    run(["mke2fs", "-q", "-F", "-t", "ext4", "-O", "^has_journal", "-E", "lazy_itable_init=0",
         "-d", root, output])
    run(["e2fsck", "-fn", output])
    inputs = {name: {"path": str(path.resolve()), "sha256": digest(path)}
              for name, path in vars(args).items() if name != "out"}
    metadata = dict(inputs=inputs, commands=commands, sources={p.name: digest(p) for p in source.glob("h-stream-*")},
                    output={"path": str(output.resolve()), "size": output.stat().st_size, "sha256": digest(output)})
    (args.out / "provenance.json").write_text(json.dumps(metadata, indent=2) + "\n")


if __name__ == "__main__":
    main()
