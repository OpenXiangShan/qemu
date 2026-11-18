"""Five-stage outer SMP KVM / inner UP STREAM, sampled inside a compute loop.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import json
from pathlib import Path
import re
import socket
import struct
import tempfile
import time

from common import HERE, SOURCE, read_json, write_json
from kmh_checkpoint_checks import validate_log

ASSETS = {"fw_jump", "rootfs", "kmh_h_stream_kernel", "kmh_h_stream_workload"}
RAM = 16 * 1024**3
# Exact instructions in the locked stream_c Add/Scale/Triad loops; Copy calls memcpy.
LOOPS = ((0x1238e, 0x123a4), (0x12408, 0x1241e), (0x1247c, 0x1248e))
PASS = ["Copy:", "Scale:", "Add:", "Triad:", "Solution Validates", "H_STREAM_GUEST_PASS",
        "H_STREAM_HOST_PASS guest_qemu_exit=0", "TEST DONE"]


class QMP:
    def __init__(self, path, timeout=60):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self.stream = self.sock.makefile("rwb", buffering=0)
        self.serial = 0
        self.trace = [json.loads(self.stream.readline())]
        self.call("qmp_capabilities")

    def call(self, command, **arguments):
        self.serial += 1
        request = dict(execute=command, id=self.serial)
        if arguments:
            request["arguments"] = {key.replace("_", "-"): value for key, value in arguments.items()}
        self.trace.append(request)
        self.stream.write(json.dumps(request).encode() + b"\n")
        while True:
            reply = json.loads(self.stream.readline())
            self.trace.append(reply)
            if reply.get("id") == self.serial:
                if "error" in reply:
                    raise RuntimeError(str(reply["error"]))
                return reply["return"]

    def close(self):
        self.stream.close()
        self.sock.close()


def registers(qmp, hart):
    text = qmp.call("human-monitor-command", command_line="info registers", cpu_index=hart)
    def field(name, base=10):
        match = re.search(r"^\s*" + name + r"\s*(?:=\s*)?([0-9a-fA-F]+)\s*$", text, re.M)
        if not match:
            raise AssertionError("missing monitor CPU field: " + name)
        return int(match[1], base)
    if field("mhartid", 16) != hart:
        raise AssertionError("monitor returned the wrong hart")
    return dict(hart=hart, virt=field("V"), pc=field("pc", 16), registers=text)


def execute(run):
    # Image is wrapped at the established five-stage address, outside firmware work RAM.
    obj, kernel, linker = (run.scratch / n for n in ("kernel.o", "kernel.elf", "kernel.ld"))
    run.tool("h-stream-wrap", ["riscv64-linux-gnu-objcopy", "-I", "binary", "-O", "elf64-littleriscv", "-B", "riscv",
             "--rename-section", ".data=.text,alloc,load,readonly,code,contents", run.paths["kmh_h_stream_kernel"], obj])
    linker.write_text('ENTRY(_kernel)\nPHDRS { image PT_LOAD FLAGS(5); }\n'
                      'SECTIONS { . = 0x80400000; _kernel = .; .text : { *(.text) } :image }\n')
    run.tool("h-stream-link", ["riscv64-linux-gnu-ld", "-T", linker, obj, "-o", kernel])
    trigger = run.fixtures / "h-stream-trigger.info"
    image = run.scratch / "h-stream-v1.zst"
    extra = ["-bios", run.paths["fw_jump"], "-kernel", kernel, "-append",
             "console=hvc0 earlycon=sbi loglevel=5 root=/dev/pmem0 rw "
             "task=0x90000000 guest_task=0x90400000 nokaslr random.trust_cpu=on"]
    for path, addr in ((run.paths["rootfs"], "0x3c0000000"),
                       (run.paths["kmh_h_stream_workload"], "0x3e0000000"), (trigger, "0x90000000")):
        extra += ["-device", f"loader,file={path},addr={addr},force-raw=on"]
    props = ",generated-dtb=on,autotest-dtb=on,checkpoint-marker=off,checkpoint-path=" + str(image)
    def command(address, restore=False):
        boot = ["-bios", image] if restore else extra
        return run.command(",generated-dtb=off,autotest-dtb=on" if restore else props,
                           ram="16G", semihosting=False,
                           extra=[*boot, "-qmp", f"unix:{address},server=on,wait=off"])

    def connect(proc, address):
        while not address.exists():
            if proc.poll() is not None:
                raise AssertionError("QEMU exited before QMP")
            run.remaining()
            time.sleep(.02)
        return QMP(address, min(600, run.remaining()))

    def finish(name, argv, address, restored=False):
        with run.running(name, argv) as (proc, text):
            qmp = connect(proc, address)
            try:
                while "TEST DONE" not in text():
                    validate_log(text())
                    if re.search(r"TEST FAIL|H_STREAM_FAIL", text()):
                        raise AssertionError("H + STREAM task failed")
                    if proc.poll() is not None:
                        raise AssertionError("QEMU exited before successful host task")
                    run.remaining()
                    time.sleep(.05)
                data = validate_log(text(), PASS)
                if restored:
                    validate_log(data, ["KMH_NATIVE_PLATFORM_RESTORED", "no host CSR/device fixups",
                                       f"STREAM_EXIT pid={run.data['stream_pid']} code=0"],
                                 ["Linux version", "OpenSBI", "STREAM_EXEC_READY", "STREAM version", "Number of Threads"])
                qmp.call("quit")
                if proc.wait(timeout=min(30, run.remaining())):
                    raise AssertionError("QEMU exit failure")
            finally:
                write_json(run.directory / (name + "-qmp.json"), qmp.trace)
                qmp.close()
        return data

    with tempfile.TemporaryDirectory(prefix=".kmh-h-stream-", dir=SOURCE.parent) as tmp:
        address = Path(tmp) / "qmp"
        baseline = finish("h-stream-baseline", command(address), address)
        validate_log(baseline, ["H_STREAM_HOST_KVM_READY", "H_STREAM_VCPU_AFFINITY", "Number of Threads counted = 1",
                                "STREAM_EXEC_READY", "code=0", "host_hart=0", "guest_hart=1", "hart=1"])
        run.check("baseline")
        address.unlink(missing_ok=True)
        samples = []
        with run.running("h-stream-create", command(address)) as (proc, text):
            qmp = connect(proc, address)
            try:
                while "Number of Threads counted = 1" not in text():
                    validate_log(text())
                    if proc.poll() is not None or "TEST FAIL" in text():
                        raise AssertionError("guest failed before STREAM")
                    run.remaining()
                    time.sleep(.02)
                deadline = min(time.monotonic() + 120, time.monotonic() + run.remaining())
                while time.monotonic() < deadline:
                    validate_log(text(), forbidden=["Solution Validates", "STREAM_EXIT", "H_STREAM_GUEST_PASS"])
                    qmp.call("stop")
                    cpus = [registers(qmp, hart) for hart in range(2)]
                    sample = dict(cpus=cpus)
                    samples.append(sample)
                    # The save API rejects M-mode; inspect the committed CPU
                    # records below for U/S and VU instead of requiring a new
                    # privilege field in the monitor's register dump.
                    if (cpus[0]["virt"] == 0 and cpus[1]["virt"] == 1
                            and any(lo <= cpus[1]["pc"] < hi for lo, hi in LOOPS)):
                        # Saving may reject a transient pending external IRQ. Retry a
                        # later stopped instruction; no image may be published on failure.
                        try:
                            qmp.call("x-xiangshan-checkpoint-save", path=str(image))
                        except RuntimeError as exc:
                            sample["save_error"] = str(exc)
                            if image.exists():
                                raise AssertionError("failed save left a checkpoint")
                        else:
                            if proc.wait(timeout=min(120, run.remaining())) != 0:
                                raise AssertionError("producer exit failure")
                            break
                    qmp.call("cont")
                    time.sleep(.025)
                else:
                    raise TimeoutError("no stopped STREAM V=1 compute context")
                data = validate_log(text(), ["portable checkpoint committed", "STREAM_EXEC_READY"],
                                    ["Solution Validates", "STREAM_EXIT", "H_STREAM_GUEST_PASS"])
                run.data["stream_pid"] = int(re.search(r"STREAM_EXEC_READY pid=(\d+)", data)[1])
            finally:
                write_json(run.directory / "h-stream-samples.json", samples)
                write_json(run.directory / "h-stream-create-qmp.json", qmp.trace)
                qmp.close()
        run.check("stopped-compute-v1")
        raw = run.scratch / "h-stream.raw"
        run.tool("h-stream-unpack", [run.fixtures / "kmh-zstd-unpack", image, raw])
        if raw.stat().st_size != RAM:
            raise AssertionError("checkpoint must contain complete 16 GiB DDR")
        records = []
        with raw.open("rb") as stream:
            stream.seek(0x12000000); header = stream.read(192)
            if struct.unpack_from("<II", header, 20) != (2, 1) or struct.unpack_from("<I", header, 172)[0] != 3:
                raise AssertionError("expected CPU-only ABI3 dual image")
            for hart in range(2):
                stream.seek(RAM - 64 * 1024**2 + hart * 1024**2); record = stream.read(1024**2)
                pc, mode = struct.unpack_from("<QQ", record, 0xecdb8)
                virt, files = struct.unpack_from("<II", record, 0xece10)
                mstatus = struct.unpack_from("<Q", record, 0xedff0 + 0x300 * 8)[0]
                if ((pc, virt, files) != (cpus[hart]["pc"], cpus[hart]["virt"], 5)
                        or mode not in ((0, 1) if hart == 0 else (0,))
                        or ((mstatus >> 11) & 3) != mode or ((mstatus >> 39) & 1) != virt):
                    raise AssertionError("checkpoint is not the sampled U/S or VU context")
                records.append(dict(hart=hart, pc=hex(pc), mode=mode, saved_virt=virt, guest_files=files,
                                    hgatp=hex(struct.unpack_from("<Q", record, 0xedff0 + 0x680 * 8)[0]),
                                    vsatp=hex(struct.unpack_from("<Q", record, 0xedff0 + 0x280 * 8)[0])))
        write_json(run.directory / "h-stream-cpu-records.json", records)
        raw.unlink()
        run.check("cpu-records")
        address.unlink(missing_ok=True)
        finish("h-stream-restore", command(address, True), address, True)
        run.check("fresh-bios-restore")
        run.data.update(stream_continued=True, stream_threads=1, stream_guest_exit=0, stream_host_exit=0,
                        stream_saved_virt=[0, 1], stream_compute_pc=cpus[1]["pc"], portable_sections=[5],
                        stream_sha256=read_json(HERE / "images.lock.json")["assets"]["kmh_h_stream_workload"]
                                      ["components"]["package/stream/bin/stream_c"]["sha256"])
        run.check("same-stream-validates")
        # The deliverable is copied before normal scratch cleanup.
        import os
        import shutil
        if os.environ.get("BOSC_CI_KEEP_CHECKPOINT") == "1":
            shutil.copy2(image, run.directory / "h-stream-v1.zst")
