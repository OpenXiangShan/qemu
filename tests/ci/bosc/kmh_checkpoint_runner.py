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
        self.separate_stderr = True
        self.harts = case.get("harts", 1)
        self.suffix = "-dual" if self.harts == 2 else ""

    def command(self, props="", mode="single", ram="512M", extra=(), semihosting=True):
        return [str(self.binary), "-M", "xiangshan-kunminghu,dw-pcie=off,iommu-sys=off" + props,
                "-accel", "tcg", "-cpu", "xiangshan-kunminghu", "-smp", str(self.harts), "-m", ram,
                "-display", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot",
                *(["-semihosting-config", "enable=on,target=native"] if semihosting else []),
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
                        extra=["-bios", "none", "-kernel", self.fixtures / (fixture + self.suffix + ".elf")]))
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
                        extra=["-bios", self.fixtures / ("blk" + self.suffix + ".bin")]))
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
            if (magic, version, size, platform, harts, count) != (0x31545043484d4b58, 3, 192, 0x33564d4b, self.harts, 3):
                raise AssertionError("wrong portable native-v3 directory")
            if not 192 + count * 32 <= total <= 4 * 1024**2:
                raise AssertionError("invalid portable directory bounds")
            if (struct.unpack_from("<IIQ", header, 64) != (self.harts, 0, (1 << self.harts) - 1)
                    or struct.unpack_from("<QQQ", header, 96) != (0x80000000 + RAM - 64 * 1024**2,
                                                                 1024**2, 64 * 1024**2)):
                raise AssertionError("wrong CPU record topology/layout")
            for hart in range(self.harts):
                stream.seek(RAM - 64 * 1024**2 + hart * 1024**2 + 0xECDE0)
                abi, vlen, _, _, _, _, saved_hart = struct.unpack("<IIQQQQQ", stream.read(48))
                if (abi, vlen, saved_hart) != (3, 16, hart):
                    raise AssertionError("wrong per-hart CPU record")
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
        self.data["harts"] = self.harts
        self.data["portable_sections"] = [5, 2, 3]
        # Record explicit protocol sections; no QEMU object serializer is involved.
        write_json(self.directory / "native-directory.json", {"platform": platform, "version": version,
                   "header_bytes": size, "sections": [list(e) for e in entries], "backing_sha256": identity[16:].hex()})

    def qmp_save(self, paused=False, fixture="qmp", expected_error=None):
        label = "qmp-" + ("reset" if paused else fixture)
        image = self.scratch / (label + ".zst")
        with tempfile.TemporaryDirectory(prefix=".kmh-cpt-", dir=SOURCE.parent) as tmp:
            address = Path(tmp) / "qmp.sock"
            extra = ["-qmp", f"unix:{address},server=on,wait=off", "-bios", "none"]
            extra += ["-S"] if paused else ["-kernel", self.fixtures / (fixture + self.suffix + ".elf")]
            with self.running(label + "-create", self.command(",generated-dtb=off,checkpoint-marker=off,checkpoint-path=" + str(image),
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
                        if paused or expected_error:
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
                        write_json(self.directory / (label + "-replies.json"), replies)
                        if paused or expected_error:
                            if (expected_error or "requires U/S mode") not in str(replies[1].get("error")) or image.exists():
                                raise AssertionError("M-mode save must be rejected")
                        elif any("error" in response for response in replies):
                            raise AssertionError("QMP checkpoint request failed")
                if proc.wait(timeout=min(30, self.remaining())) != 0:
                    raise AssertionError("QMP guest failed")
        return image

    def cpu(self):
        text = self.run("cpu-baseline", self.command(",generated-dtb=off", extra=["-bios", "none",
                         "-kernel", self.fixtures / ("cpu-baseline" + self.suffix + ".elf")]))
        validate_log(text, ["KMH_CPU_PASS"])
        self.check("baseline")
        for priv in ("s", "u"):
            image = self.cpu_create("cpu-" + priv, "cpu-" + priv)
            validate_log(self.restore("cpu-" + priv + "-restore", image), ["KMH_CPU_PASS"])
            self.check(priv + "-mode")
        text = self.run("cpu-continue", self.command(",generated-dtb=off,checkpoint-exit=off,checkpoint-path=" +
                        str(self.scratch / "continue.zst"), extra=["-bios", "none", "-kernel", self.fixtures / ("cpu-s" + self.suffix + ".elf")]))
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

    def cpu_smoke(self):
        image = self.cpu_create("cpu-16", "cpu-16")
        self.check("create")
        validate_log(self.restore("cpu-16-restore", image), ["KMH_CPU_PASS", "all 16 harts"])
        self.check("restore")

    def blk(self):
        baseline = self.scratch / "baseline.raw"
        baseline.write_bytes(SEED[:512] + bytes(1024**2 - 512))
        ordered(self.run("blk-baseline", self.command(self.blk_props(baseline), extra=["-bios", self.fixtures / ("blk-baseline" + self.suffix + ".bin")])), BLK_MARKERS)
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
        if self.harts == 2:
            validate_log((self.directory / "blk-zstd-restore.log").read_text(), ["CPT_DUAL_PASS hart0-shared hart1-irq-io"])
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
        cmd = self.command(self.blk_props(frozen), extra=["-bios", image])
        cmd[cmd.index("-smp") + 1] = str(2 if self.harts == 1 else 1)
        validate_log(self.run("topology-mismatch", cmd, False), ["topology/RAM mismatch"])
        self.check("topology-mismatch")
        # Mutations retain valid directory CRCs to reach topology/record validation.
        def crc(data):
            value = 0
            for byte in data:
                value ^= byte
                for _ in range(8):
                    value = (value >> 1) ^ (0x82f63b78 if value & 1 else 0)
            return value ^ 0xffffffff

        record = RAM - 64 * 1024**2 + (self.harts - 1) * 1024**2
        mutations = [("bad-cpu-record", record + 0xECDB0, struct.pack("<Q", 0)),
                     ("bad-vlen", record + 0xECDE4, struct.pack("<I", 32)),
                     ("bad-mode", record + 0xECDC0, struct.pack("<Q", 3)),
                     ("bad-virtual", record + 0xECE10, struct.pack("<I", 2)),
                     ("bad-abi3", record + 0xECDE0, struct.pack("<I", 4)),
                     ("bad-files", record + 0xECE14, struct.pack("<I", 99)),
                     ("bad-return", record + 0xEDFF0 + 0x300 * 8, struct.pack("<Q", 0)),
                     ("bad-vgein", record + 0xEDFF0 + 0x600 * 8, struct.pack("<Q", 6 << 12)),
                     ("bad-hartid", record + 0xECE08, struct.pack("<Q", 99)),
                     ("bad-bitmap", DIRECTORY + 72, struct.pack("<Q", 0)),
                     ("bad-leader", DIRECTORY + 68, struct.pack("<I", 1)),
                     ("bad-layout", DIRECTORY + 104, struct.pack("<Q", 2 * 1024**2))]
        with raw.open("rb") as stream:
            stream.seek(DIRECTORY + 192)
            entry = struct.unpack("<IIQQII", stream.read(32))
            stream.seek(DIRECTORY + entry[2]); native = stream.read(entry[3])
        op = next(i for i in range(struct.unpack_from("<I", native, 4)[0])
                  if struct.unpack_from("<H", native, 128 + i * 24 + 20)[0] == 5)
        op_offset = DIRECTORY + entry[2] + 128 + op * 24
        mutations += [("bad-vs-file", op_offset, struct.pack("<Q", (6 << 32) | 0x70)),
                      ("bad-op-kind", op_offset + 20, struct.pack("<H", 99)),
                      ("bad-op-address", op_offset, struct.pack("<Q", (1 << 32) | 0x73))]
        for name, offset, data in mutations:
            with raw.open("r+b") as stream:
                stream.seek(offset); original = stream.read(len(data))
                stream.seek(offset); stream.write(data)
                stream.seek(DIRECTORY); header = bytearray(stream.read(192))
                total = struct.unpack_from("<I", header, 28)[0]
                stream.seek(DIRECTORY); directory = bytearray(stream.read(total))
                saved_crc = directory[48:52]
                native_crc = directory[192 + 24:192 + 28]
                if name in ("bad-vs-file", "bad-op-kind", "bad-op-address"):
                    native_crc_new = struct.pack("<I", crc(directory[entry[2]:entry[2] + entry[3]]))
                    directory[192 + 24:192 + 28] = native_crc_new
                    stream.seek(DIRECTORY + 192 + 24); stream.write(native_crc_new)
                directory[48:52] = bytes(4)
                stream.seek(DIRECTORY + 48); stream.write(struct.pack("<I", crc(directory)))
            text = self.run(name, self.command(self.blk_props(frozen) + ",checkpoint-load=" + str(raw),
                            extra=["-bios", "none"]), False)
            validate_log(text, ["invalid native checkpoint"], ["KMH_NATIVE_PLATFORM_RESTORED"])
            with raw.open("r+b") as stream:
                stream.seek(offset); stream.write(original)
                stream.seek(DIRECTORY + 48); stream.write(saved_crc)
                stream.seek(DIRECTORY + 192 + 24); stream.write(native_crc)
            self.check(name)
        validate_log(self.run("external-stub", self.command(",checkpoint-stub=/not-needed.bin", extra=["-bios", "none"]), False),
                     ["self-contained; remove checkpoint-stub"])
        self.check("external-stub")
        self.qmp_save(paused=True)
        self.check("unsupported-m")
        self.qmp_save(fixture="bad-m", expected_error="requires U/S mode")
        self.check("unsupported-bad-m")
        for fixture, name in (("bad-virt", "supported-virt"), ("bad-vs-file", "supported-vs-file")):
            image = self.qmp_save(fixture=fixture)
            validate_log(self.restore(name, image), ["KMH_CPU_PASS"])
            self.check(name)

    def inspect_cpu(self, image, mask):
        raw = self.unpack(image)
        records = []
        with raw.open("rb") as stream:
            for hart in range(self.harts):
                stream.seek(RAM - 64 * 1024**2 + hart * 1024**2)
                record = stream.read(1024**2)
                abi, vlen = struct.unpack_from("<II", record, 0xecde0)
                virt, files = struct.unpack_from("<II", record, 0xece10)
                mstatus = struct.unpack_from("<Q", record, 0xedff0 + 0x300 * 8)[0]
                mode = struct.unpack_from("<Q", record, 0xecdc0)[0]
                if (abi, vlen, virt, files) != (3, 16, (mask >> hart) & 1, 5) or (mstatus >> 39) & 1 != virt or (mstatus >> 11) & 3 != mode:
                    raise AssertionError("wrong ABI3 return context")
                records.append(dict(hart=hart, saved_virt=virt, mode=mode, guest_files=files))
        write_json(self.directory / (image.stem + "-cpu-records.json"), records)
        raw.unlink()

    def cpu_v1(self):
        validate_log(self.run("v1-baseline", self.command(",generated-dtb=off", extra=["-bios", "none",
                     "-kernel", self.fixtures / "v1-baseline-dual.elf"])), ["KMH_CPU_PASS"])
        self.check("baseline")
        for name, fixture, harts, mask in (("vs", "v1-vs", 1, 1), ("vu", "v1-vu", 1, 1),
                 ("mixed", "v1-mixed", 2, 2), ("dual-v1", "v1-vs", 2, 3), ("sixteen-v1", "v1-16", 16, 65535)):
            self.harts = harts
            self.suffix = "-dual" if harts == 2 else ""
            image = self.cpu_create(name, fixture)
            self.inspect_cpu(image, mask)
            validate_log(self.restore(name + "-restore", image), ["KMH_CPU_PASS"])
            self.check(name)
        self.harts, self.suffix = 2, "-dual"
        text = self.run("v1-continue", self.command(",generated-dtb=off,checkpoint-exit=off,checkpoint-path=" +
                        str(self.scratch / "continue.zst"), extra=["-bios", "none", "-kernel", self.fixtures / "v1-vs-dual.elf"]))
        validate_log(text, ["portable checkpoint committed", "KMH_CPU_PASS"])
        self.check("continue")
        for name in ("reslice", "interval"):
            props = ",checkpoint-marker=off,checkpoint-interval=1000000" if name == "interval" else ""
            first = self.cpu_create("v1-" + name, "v1-" + name, props)
            second = self.scratch / (name + "-second.zst")
            props = ",checkpoint-interval=10" if name == "interval" else ""
            validate_log(self.run(name + "-second", self.command(",checkpoint-path=" + str(second) + props,
                         extra=["-bios", first])), ["portable checkpoint committed"], ["KMH_CPU_PASS"])
            validate_log(self.restore(name + "-finish", second), ["KMH_CPU_PASS"])
            self.check(name)
        image = self.qmp_save(fixture="v1-qmp")
        self.inspect_cpu(image, 3)
        validate_log(self.restore("v1-qmp-restore", image), ["KMH_CPU_PASS"])
        self.check("qmp")

        from kmh_h_stream import QMP
        failed = self.scratch / "failed-output"
        failed.mkdir()
        with tempfile.TemporaryDirectory(prefix=".kmh-fail-save-", dir=SOURCE.parent) as tmp:
            address = Path(tmp) / "qmp"
            with self.running("v1-failed-save", self.command(",generated-dtb=off,checkpoint-marker=off,checkpoint-exit=off",
                    extra=["-bios", "none", "-kernel", self.fixtures / "v1-qmp-dual.elf",
                           "-qmp", f"unix:{address},server=on,wait=off"])) as (proc, text):
                while not address.exists() or "CHECKPOINT_QMP_READY" not in text():
                    if proc.poll() is not None:
                        raise AssertionError("guest exited before failed-save test")
                    self.remaining()
                    time.sleep(.02)
                qmp = QMP(address)
                try:
                    try:
                        qmp.call("x-xiangshan-checkpoint-save", path=str(failed))
                    except RuntimeError as exc:
                        if "failed to commit portable checkpoint" not in str(exc):
                            raise
                    else:
                        raise AssertionError("rename over a directory must fail")
                    if proc.wait(timeout=min(30, self.remaining())) != 0:
                        raise AssertionError("failed save damaged live VS CPU state")
                    validate_log(text(), ["KMH_CPU_PASS"], ["portable checkpoint committed"])
                    if failed.is_file() or Path(str(failed) + ".tmp").exists():
                        raise AssertionError("failed save left a valid output")
                finally:
                    write_json(self.directory / "v1-failed-save-qmp.json", qmp.trace)
                    qmp.close()
        self.check("failed-save-continue")
        image = self.cpu_create("v1-zero-ram", "v1-vs")
        validate_log(self.restore("v1-zero-ram-restore", image, extra=["-device",
                     "loader,addr=0x80800000,data=1,data-len=8"]), ["KMH_CPU_PASS"])
        self.check("zero-ram-restore")

    def h_stream(self):
        from kmh_h_stream import execute
        execute(self)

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
        create_initrd(Path(self.paths["kmh_checkpoint_initrd"]), self.fixtures / "init", self.fixtures / ("cpt-io" + self.suffix), initrd)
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
        if self.harts == 2:
            validate_log(text, ["LINUX_SMP_CHECKPOINT_READY cpu0=running cpu1=running shared=ready"])
        self.check("create-mounted")
        self.inspect(self.unpack(image), frozen)
        self.check("native-directory")
        digest = sha256(frozen)
        replay = self.scratch / "disk.replay.raw"
        shutil.copyfile(frozen, replay)
        text = self.restore("linux-restore", image, self.blk_props(replay))
        ordered(text, LINUX_MARKERS)
        if self.harts == 2:
            validate_log(text, ["LINUX_SMP_PASS", "affinity=0,1 shared=continued"])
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
        {"cpu": run.cpu, "cpu-v1": run.cpu_v1, "h-stream": run.h_stream, "cpu-smoke": run.cpu_smoke, "blk": run.blk, "invalid": run.invalid, "linux-ext4": run.linux}[case["scenario"]]()
    finally:
        cleanup(work, case, directory)
    run.data.update(check_count=len(run.checks), commands=len(run.commands), scratch_cleaned=True, guest_exit=0,
                    qemu_sha256=sha256(run.binary), input_sha256={name: sha256(path) for name, path in paths.items()},
                    logs={p.name: sha256(p) for p in directory.glob("*.log")})
    evidence_assertions(case, run.data, run.checks)
    return run.data, run.checks
