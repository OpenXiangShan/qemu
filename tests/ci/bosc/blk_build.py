"""Current-source blk fixtures over locked RV64 userland. GPL-2.0-or-later."""
from pathlib import Path

from common import HERE, SOURCE, run_logged, sha256
from vde_initrd import pack, userland


def build_fixtures(work, bundle, cases):
    dest = bundle / "virtio-blk"
    dest.mkdir()
    if any(c["scenario"] == "backend" for c in cases):
        build = work / "blk-backend-build"
        run_logged(["make", "-C", SOURCE / "my-virtio-lib", "-j8",
                    "BUILD_DIR=" + str(build), "OUTPUT_DIR=" + str(build / "output"),
                    build / "tests/virtio_blk_replace_test"],
                   work / "blk-backend-build.log", timeout=120)
        (dest / "backend-test").write_bytes((build / "tests/virtio_blk_replace_test").read_bytes())
        (dest / "backend-test").chmod(0o755)
    if any(c["scenario"] == "linux" for c in cases):
        run_logged(["riscv64-linux-gnu-gcc", "-static", "-O2", "-Wall", "-Wextra", "-Werror",
                    "-Wl,--build-id=none", HERE / "virtio-blk/guest.c", "-o", dest / "agent"],
                   work / "blk-guest-build.log", timeout=120)
    return {str(p.relative_to(bundle)): sha256(p) for p in dest.iterdir()}


def linux_inputs(paths, agent, scratch, nonce):
    obj, kernel = scratch / "kernel.o", scratch / "kernel.elf"
    run_logged(["riscv64-linux-gnu-objcopy", "-I", "binary", "-O", "elf64-littleriscv", "-B", "riscv",
                "--rename-section", ".data=.text,alloc,load,readonly,code,contents",
                paths["iommu_kernel"], obj], scratch / "kernel-wrap.log", timeout=30)
    linker = scratch / "kernel.ld"
    linker.write_text('ENTRY(_kernel)\nPHDRS { image PT_LOAD FLAGS(5); }\n'
                      'SECTIONS { . = 0x80400000; _kernel = .; .text : { *(.text) } :image }\n')
    run_logged(["riscv64-linux-gnu-ld", "-T", linker, obj, "-o", kernel],
               scratch / "kernel-link.log", timeout=30)
    init = f'''#!/bin/sh
export PATH=/bin
/bin/busybox --install -s /bin
set -eu
mkdir -p /proc /sys /dev /run /mnt/workload
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
ifconfig lo up
ifconfig eth0 10.0.2.15 netmask 255.255.255.0 up
route add default gw 10.0.2.2
exec /blk-agent {nonce}
'''
    files = [(name, 0o040755, b"", 0, 0) for name in ("dev", "proc", "sys", "run", "mnt")]
    files += [("bin/sh", 0o120777, b"busybox", 0, 0),
              ("init", 0o100755, init.encode(), 0, 0),
              ("blk-agent", 0o100755, agent.read_bytes(), 0, 0),
              ("dev/console", 0o020600, b"", 5, 1)]
    initrd = scratch / "initramfs.cpio"
    initrd.write_bytes(userland(Path(paths["vde_guest_initrd"])) + pack(files))
    return kernel, initrd
