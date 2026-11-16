"""Fresh-process Kunminghu native CPU/virtio-blk checkpoint round trips.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import json
from pathlib import Path
import shutil
import socket
import struct
import tempfile
import time

from build import bundle_dir
from checkpoint_runner import CheckpointRun
from common import SOURCE, sha256, write_json
from kmh_checkpoint_checks import BLK_MARKERS, LINUX_MARKERS, evidence_assertions, ordered, validate_log
from kmh_checkpoint_initrd import create as create_initrd

RAM = 512 * 1024**2
DIRECTORY = 0x12000000
SEED = bytes((i * 17 + 3) & 255 for i in range(4096))
WRITTEN = bytes((i * 13 + 47) & 255 for i in range(4096))


def cleanup(work, case, directory):
    """Safe both in the worker and in the parent after timeout/cancellation."""
    scratch = work / "scratch" / case["id"]
    if scratch.exists():
        shutil.rmtree(scratch)
    write_json(directory / "scratch-cleanup.json", {"cleaned": True, "path": str(scratch)})


class KunminghuRun(CheckpointRun):
    def __init__(self, work, case, paths, directory):
        super().__init__(work, case, paths, directory)
        self.bundle = bundle_dir(work, case)
        self.binary = self.bundle / "qemu-system-riscv64"
        self.fixtures = self.bundle / "kmh-checkpoint"

    def command(self, props="", mode="single", ram="512M", extra=()):
        return [str(self.binary), "-M", "xiangshan-kunminghu,dw-pcie=off,iommu-sys=off" + props,
                "-accel", "tcg", "-cpu", "xiangshan-kunminghu", "-smp", "1", "-m", ram,
                "-display", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot",
                "-semihosting-config", "enable=on,target=native",
                "-L", str(self.bundle / "share/qemu"), *map(str, extra)]

    def run(self, name, argv, success=True):
        return validate_log(super().run(name, argv, success))

    def restore(self, name, image, props="", extra=()):
        text = self.run(name, self.command(props + ",generated-dtb=off", extra=["-bios", image, *extra]))
        validate_log(text, ["KMH_NATIVE_PLATFORM_RESTORED", "no host CSR/device fixups"],
                     ["OpenSBI", "Linux version", "CPT_READY", "CHECKPOINT_QMP_READY", "LINUX_EXT4_CHECKPOINT_READY"])
        return text

    def cpu_create(self, name, fixture, props=""):
        image = self.scratch / (name + ".zst")
        text = self.run(name + "-create", self.command(",generated-dtb=off,checkpoint-path=" + str(image) + props,
                        extra=["-bios", "none", "-kernel", self.fixtures / (fixture + ".elf")]))
        validate_log(text, ["portable checkpoint committed"], ["KMH_CPU_PASS"])
        if not image.is_file():
            raise AssertionError("checkpoint output missing")
        return image

    @staticmethod
    def blk_props(disk):
        return ",my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=" + str(disk)

    def blk_create(self):
        disk = self.scratch / "disk.frozen"
        disk.write_bytes(SEED[:512] + bytes(1024**2 - 512))
        image = self.scratch / "blk.zst"
        text = self.run("blk-create", self.command(self.blk_props(disk) + ",generated-dtb=off,checkpoint-path=" + str(image),
                        extra=["-bios", self.fixtures / "blk.bin"]))
        validate_log(text, ["CPT_READY", "doorbells blocked; my-virtio inflight = 0", "portable checkpoint committed"],
                     ["CPT_BLK_PASS"])
        return image, disk

    def unpack(self, image, name="raw.bin"):
        raw = self.scratch / name
        self.tool(name + "-unpack", [self.fixtures / "kmh-zstd-unpack", image, raw])
        if raw.stat().st_size != RAM:
            raise AssertionError("raw DDR logical length mismatch")
        return raw

    def inspect(self, raw, disk):
        with raw.open("rb") as stream:
            stream.seek(DIRECTORY)
            header = stream.read(192)
            magic, version, size, platform, harts, count, total = struct.unpack_from("<Q6I", header)
            if (magic, version, size, platform, harts, count) != (0x31545043484d4b58, 3, 192, 0x33564d4b, 1, 3):
                raise AssertionError("wrong portable native-v3 directory")
            if not 192 + count * 32 <= total <= 4 * 1024**2:
                raise AssertionError("invalid portable directory bounds")
            stream.seek(DIRECTORY + 192)
            entries = [struct.unpack("<IIQQII", stream.read(32)) for _ in range(count)]
            if [e[0] for e in entries] != [5, 2, 3]:
                raise AssertionError("unexpected portable sections")
            _, _, offset, length, _, _ = entries[2]
            if length != 48 or offset + length > total:
                raise AssertionError("invalid backing identity section")
            stream.seek(DIRECTORY + offset)
            identity = stream.read(length)
            if (struct.unpack_from("<IIQ", identity) != (0x31474d49, 1, disk.stat().st_size)
                    or identity[16:] != bytes.fromhex(sha256(disk))):
                raise AssertionError("portable backing identity mismatch")
        self.data["portable_sections"] = [5, 2, 3]
        # Record explicit protocol sections; no QEMU object serializer is involved.
        write_json(self.directory / "native-directory.json", {"platform": platform, "version": version,
                   "header_bytes": size, "sections": [list(e) for e in entries], "backing_sha256": identity[16:].hex()})

    def qmp_save(self, paused=False):
        image = self.scratch / "qmp.zst"
        with tempfile.TemporaryDirectory(prefix=".kmh-cpt-", dir=SOURCE.parent) as tmp:
            address = Path(tmp) / "qmp.sock"
            extra = ["-qmp", f"unix:{address},server=on,wait=off", "-bios", "none"]
            extra += ["-S"] if paused else ["-kernel", self.fixtures / "qmp.elf"]
            with self.running("qmp-create", self.command(",generated-dtb=off,checkpoint-marker=off,checkpoint-path=" + str(image),
                                                       extra=extra)) as (proc, text):
                while not address.exists() or (not paused and "CHECKPOINT_QMP_READY" not in text()):
                    if proc.poll() is not None:
                        raise AssertionError("QMP guest exited before ready")
                    self.remaining()
                    time.sleep(.02)
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(min(30, self.remaining()))
                    sock.connect(str(address))
                    with sock.makefile("rwb", buffering=0) as stream:
                        json.loads(stream.readline())
                        replies = []
                        commands = [{"execute": "qmp_capabilities"}, {"execute": "x-xiangshan-checkpoint-save",
                                    "arguments": {"path": str(image)}}]
                        if paused:
                            commands.append({"execute": "quit"})
                        for index, command in enumerate(commands):
                            stream.write(json.dumps(dict(command, id=index)).encode() + b"\n")
                            while True:
                                line = stream.readline()
                                if not line:
                                    raise AssertionError("QMP closed before response")
                                response = json.loads(line)
                                if response.get("id") == index:
                                    replies.append(response)
                                    break
                        write_json(self.directory / "qmp-replies.json", replies)
                        if paused:
                            if "nonvirtualized U/S mode" not in str(replies[1].get("error")) or image.exists():
                                raise AssertionError("M-mode save must be rejected")
                        elif any("error" in response for response in replies):
                            raise AssertionError("QMP checkpoint request failed")
                if proc.wait(timeout=min(30, self.remaining())) != 0:
                    raise AssertionError("QMP guest failed")
        return image

    def cpu(self):
        text = self.run("cpu-baseline", self.command(",generated-dtb=off", extra=["-bios", "none",
                         "-kernel", self.fixtures / "cpu-baseline.elf"]))
        validate_log(text, ["KMH_CPU_PASS"])
        self.check("baseline")
        for priv in ("s", "u"):
            image = self.cpu_create("cpu-" + priv, "cpu-" + priv)
            validate_log(self.restore("cpu-" + priv + "-restore", image), ["KMH_CPU_PASS"])
            self.check(priv + "-mode")
        text = self.run("cpu-continue", self.command(",generated-dtb=off,checkpoint-exit=off,checkpoint-path=" +
                        str(self.scratch / "continue.zst"), extra=["-bios", "none", "-kernel", self.fixtures / "cpu-s.elf"]))
        validate_log(text, ["portable checkpoint committed", "KMH_CPU_PASS"])
        self.check("continue")
        first = self.cpu_create("reslice-first", "reslice")
        second = self.scratch / "reslice-second.zst"
        validate_log(self.run("reslice-second", self.command(",checkpoint-path=" + str(second), extra=["-bios", first])),
                     ["portable checkpoint committed"], ["KMH_CPU_PASS"])
        validate_log(self.restore("reslice-finish", second), ["KMH_CPU_PASS"])
        self.check("reslice")
        first = self.cpu_create("interval-first", "interval", ",checkpoint-marker=off,checkpoint-interval=1000000")
        second = self.scratch / "interval-second.zst"
        text = self.run("interval-second", self.command(",checkpoint-path=" + str(second) + ",checkpoint-interval=10",
                        extra=["-bios", first]))
        validate_log(text, ["portable checkpoint committed"], ["KMH_CPU_PASS"])
        validate_log(self.restore("interval-finish", second), ["KMH_CPU_PASS"])
        self.check("interval")
        image = self.qmp_save()
        validate_log(self.restore("qmp-restore", image), ["KMH_CPU_PASS"])
        self.check("qmp")

    def blk(self):
        baseline = self.scratch / "baseline.raw"
        baseline.write_bytes(SEED[:512] + bytes(1024**2 - 512))
        ordered(self.run("blk-baseline", self.command(self.blk_props(baseline), extra=["-bios", self.fixtures / "blk-baseline.bin"])), BLK_MARKERS)
        self.check("baseline")
        image, frozen = self.blk_create()
        digest = sha256(frozen)
        self.check("create")
        raw = self.unpack(image)
        self.inspect(raw, frozen)
        self.check("native-directory")
        replay = self.scratch / "disk.replay.raw"
        shutil.copyfile(frozen, replay)
        ordered(self.restore("blk-zstd-restore", image, self.blk_props(replay)), BLK_MARKERS)
        self.check("zstd-restore")
        with replay.open("rb") as stream:
            stream.seek(8192)
            if stream.read(512) != WRITTEN[:512]:
                raise AssertionError("restored queue did not persist expected data")
        self.data["persisted_bytes"] = 512
        self.check("disk-data")
        shutil.copyfile(frozen, replay)
        text = self.run("blk-raw-restore", self.command(self.blk_props(replay) + ",checkpoint-load=" + str(raw), extra=["-bios", "none"]))
        ordered(text, ["KMH_NATIVE_PLATFORM_RESTORED", *BLK_MARKERS])
        self.check("raw-restore")
        shutil.copyfile(frozen, replay)
        ordered(self.run("blk-property-restore", self.command(self.blk_props(replay) + ",checkpoint-load=" + str(image),
                         extra=["-bios", "none"])), ["KMH_NATIVE_PLATFORM_RESTORED", *BLK_MARKERS])
        self.check("load-property")
        self.data["frozen_unchanged"] = sha256(frozen) == digest
        if not self.data["frozen_unchanged"]:
            raise AssertionError("frozen disk was modified")
        self.check("frozen-unchanged")

    def invalid(self):
        image, frozen = self.blk_create()
        blob = image.read_bytes()
        for name, data, message in (("truncated", blob[:24], "truncated portable checkpoint"),
                                    ("corrupt", blob[:-1] + bytes([blob[-1] ^ 1]), "portable checkpoint"),
                                    ("trailing", blob + b"unexpected", "trailing frames")):
            bad = self.scratch / (name + ".zst")
            bad.write_bytes(data)
            text = self.run(name, self.command(self.blk_props(frozen), extra=["-bios", bad]), False)
            validate_log(text, [message], ["KMH_NATIVE_PLATFORM_RESTORED", "CPT_BLK_PASS"])
            self.check(name)
        text = self.run("wrong-ram", self.command(self.blk_props(frozen), ram="1G", extra=["-bios", image]), False)
        validate_log(text, ["DRAM size mismatch"])
        self.check("wrong-ram")
        raw = self.unpack(image)
        for name, offset in (("bad-entry", 0), ("bad-firmware", 0x300000)):
            with raw.open("r+b") as stream:
                stream.seek(offset); original = stream.read(1)
                stream.seek(offset); stream.write(bytes([original[0] ^ 1]))
            text = self.run(name, self.command(self.blk_props(frozen) + ",checkpoint-load=" + str(raw), extra=["-bios", "none"]), False)
            validate_log(text, ["invalid native checkpoint"], ["KMH_NATIVE_PLATFORM_RESTORED"])
            with raw.open("r+b") as stream:
                stream.seek(offset); stream.write(original)
            self.check(name)
        wrong = self.scratch / "wrong.raw"
        for name in ("disk-size", "disk-sha256"):
            shutil.copyfile(frozen, wrong)
            with wrong.open("r+b") as stream:
                if name == "disk-size":
                    stream.truncate(wrong.stat().st_size + 512)
                else:
                    stream.write(b"bad-disk")
            text = self.run(name, self.command(self.blk_props(wrong), extra=["-bios", image]), False)
            validate_log(text, ["backing image mismatch"], ["KMH_NATIVE_PLATFORM_RESTORED"])
            self.check(name)
        cmd = self.command(",checkpoint-load=" + str(image), extra=["-bios", "none"])
        cmd[cmd.index("-smp") + 1] = "2"
        validate_log(self.run("multi-hart", cmd, False), ["requires TCG and -smp 1"])
        self.check("multi-hart")
        validate_log(self.run("external-stub", self.command(",checkpoint-stub=/not-needed.bin", extra=["-bios", "none"]), False),
                     ["self-contained; remove checkpoint-stub"])
        self.check("external-stub")
        self.qmp_save(paused=True)
        self.check("unsupported-m")

    def linux(self):
        # Wrap the locked Image at 0x80400000, outside native firmware work RAM.
        kernel = self.scratch / "kernel.elf"
        obj = self.scratch / "kernel.o"
        linker = self.scratch / "kernel.ld"
        self.tool("kernel-wrap", ["riscv64-linux-gnu-objcopy", "-I", "binary", "-O", "elf64-littleriscv", "-B", "riscv",
                   "--rename-section", ".data=.text,alloc,load,readonly,code,contents", self.paths["video_kernel"], obj])
        linker.write_text('ENTRY(_kernel)\nPHDRS { image PT_LOAD FLAGS(5); }\n'
                          'SECTIONS { . = 0x80400000; _kernel = .; .text : { *(.text) } :image }\n')
        self.tool("kernel-link", ["riscv64-linux-gnu-ld", "-T", linker, obj, "-o", kernel])
        initrd = self.scratch / "initramfs.cpio"
        create_initrd(Path(self.paths["kmh_checkpoint_initrd"]), self.fixtures / "init", self.fixtures / "cpt-io", initrd)
        root = self.scratch / "disk-root"
        root.mkdir()
        (root / "checkpoint-visible.txt").write_text("virtio-blk ext4 file retained across native checkpoint\n")
        (root / "direct-read.bin").write_bytes(SEED)
        (root / "restore-write.bin").write_bytes(b"\x55" * 4096)
        frozen = self.scratch / "disk.frozen"
        with frozen.open("wb") as stream:
            stream.truncate(16 * 1024**2)
        self.tool("mkfs", ["mke2fs", "-F", "-t", "ext4", "-b", "4096", "-O", "^has_journal",
                          "-E", "lazy_itable_init=0", "-d", root, frozen])
        image = self.scratch / "linux-ext4.zst"
        text = self.run("linux-create", self.command(self.blk_props(frozen) + ",generated-dtb=on,checkpoint-path=" + str(image),
                        extra=["-bios", self.paths["video_socket_firmware"], "-kernel", kernel, "-initrd", initrd, "-append",
                               "console=ttyS0,115200 earlycon=sbi loglevel=5 rdinit=/init nokaslr random.trust_cpu=on"]))
        validate_log(text, ["OpenSBI", "Linux version", "LINUX_EXT4_CHECKPOINT_READY mounted=/dev/vda",
                           "portable checkpoint committed"], ["LINUX_EXT4_RESUMED", "LINUX_EXT4_PASS"])
        self.check("create-mounted")
        self.inspect(self.unpack(image), frozen)
        self.check("native-directory")
        digest = sha256(frozen)
        replay = self.scratch / "disk.replay.raw"
        shutil.copyfile(frozen, replay)
        text = self.restore("linux-restore", image, self.blk_props(replay))
        ordered(text, LINUX_MARKERS)
        for check in ("restore-shell", "direct-read", "direct-write-read", "umount"):
            self.check(check)
        self.tool("e2fsck", ["e2fsck", "-fn", replay])
        self.check("fsck")
        output = self.scratch / "persisted.bin"
        self.tool("debugfs", ["debugfs", "-R", "dump /restore-write.bin " + str(output), replay])
        if output.read_bytes() != WRITTEN:
            raise AssertionError("Linux direct write not persisted")
        created = self.scratch / "created-after.txt"
        self.tool("debugfs-created", ["debugfs", "-R", "dump /created-after.txt " + str(created), replay])
        if created.read_text() != "created after checkpoint restore\n":
            raise AssertionError("restored shell did not persist new file")
        self.check("persisted-data")
        self.data.update(persisted_bytes=4096, direct_io=True, unmounted=True, fsck_exit=0,
                         frozen_unchanged=sha256(frozen) == digest)
        if not self.data["frozen_unchanged"]:
            raise AssertionError("frozen disk modified")
        self.check("frozen-unchanged")


def execute(work, case, paths, directory):
    run = KunminghuRun(work, case, paths, directory)
    try:
        {"cpu": run.cpu, "blk": run.blk, "invalid": run.invalid, "linux-ext4": run.linux}[case["scenario"]]()
    finally:
        cleanup(work, case, directory)
    run.data.update(check_count=len(run.checks), commands=len(run.commands), scratch_cleaned=True, guest_exit=0,
                    qemu_sha256=sha256(run.binary), input_sha256={name: sha256(path) for name, path in paths.items()},
                    logs={p.name: sha256(p) for p in directory.glob("*.log")})
    evidence_assertions(case, run.data, run.checks)
    return run.data, run.checks
