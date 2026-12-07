"""Console cases through the common build/assets/worker lifecycle. GPL-2.0-or-later."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import re
import subprocess
import threading
import uuid

from build import bundle_dir
from checks import FATAL, clean
from common import HERE, read_json, run_logged, sha256, write_json
from console_build import create_initrd
from console_checks import (CHECKS, INVALID, SMOKE, VALID, endpoints, evidence_assertions,
                            payloads, raw_assertions)
from console_vm import ConsoleVM


def command(binary, backend, memory="256M", generated=True):
    props = ("xiangshan-kunminghu,my-virtio-console=on,my-virtio-devices=console,"
             f"generated-dtb={'on' if generated else 'off'},"
             "my-virtio-console-backend=" + backend + ",my-virtio-console-telnet=127.0.0.1:0")
    return [binary, "-L", binary.parent / "share/qemu", "-M", props,
            "-accel", "tcg,thread=single", "-cpu", "xiangshan-kunminghu", "-smp", "1", "-m", memory]


def config_case(binary, directory, timeout):
    for selection in VALID:
        with ConsoleVM(command(binary, selection) + ["-bios", "none"], selection,
                       directory / ("config-" + selection), timeout / len(VALID)) as vm:
            if vm.request("query-status")["running"]:
                raise AssertionError("configuration VM was not paused")
            vm.request("system_reset")
            if vm.request("query-status")["running"]:
                raise AssertionError("configuration reset resumed the VM")
    for index, selection in enumerate(INVALID):
        log = directory / f"invalid-{index}.log"
        run_logged([*command(binary, selection), "-bios", "none", "-display", "none",
                    "-monitor", "none", "-serial", "null"], log, timeout=10, expected_exit=1)
        if "invalid my-virtio-console backend" not in log.read_text():
            raise AssertionError("invalid backend failed for an unrelated reason")
    return {"valid": list(VALID), "invalid": list(INVALID), "clean_cycles": len(VALID)}


def linux_inputs(bundle, paths, directory):
    # Raw Image load placement is not its linked address on all KMH revisions.
    # Wrap the locked bytes in an ELF with the established 0x80400000 entry.
    obj, kernel = directory / "kernel.o", directory / "kernel.elf"
    run_logged(["riscv64-linux-gnu-objcopy", "-I", "binary", "-O", "elf64-littleriscv", "-B", "riscv",
                "--rename-section", ".data=.text,alloc,load,readonly,code,contents",
                paths["iommu_kernel"], obj], directory / "kernel-wrap.log", timeout=30)
    linker = directory / "kernel.ld"
    linker.write_text('ENTRY(_kernel)\nPHDRS { image PT_LOAD FLAGS(5); }\n'
                      'SECTIONS { . = 0x80400000; _kernel = .; .text : { *(.text) } :image }\n')
    run_logged(["riscv64-linux-gnu-ld", "-T", linker, obj, "-o", kernel],
               directory / "kernel-link.log", timeout=30)
    initrd = directory / "initramfs.cpio"
    create_initrd(Path(paths["kmh_checkpoint_initrd"]), bundle / "virtio-console/probe", initrd)
    return kernel, initrd


def linux_case(work, case, paths, directory, binary):
    scratch = work / "scratch" / case["id"]
    scratch.mkdir(parents=True, exist_ok=False)
    kernel, initrd = linux_inputs(bundle_dir(work, case), paths, scratch)
    boot = ["-bios", paths["video_socket_firmware"], "-kernel", kernel, "-initrd", initrd,
            "-append", "console=hvc1 earlycon=sbi loglevel=7 rdinit=/init nokaslr random.trust_cpu=on"]
    dtb = directory / "machine.dtb"
    args = command(binary, "none", "16G")
    args[args.index("-M") + 1] += ",dumpdtb=" + str(dtb)
    run_logged([*args, *boot, "-display", "none", "-serial", "null", "-monitor", "none"],
               directory / "dumpdtb.log", timeout=30)
    run_logged(["dtc", "-I", "dtb", "-O", "dts", dtb], directory / "machine.dts", timeout=30)
    stdout_path = subprocess.check_output(["fdtget", "-t", "s", dtb, "/chosen", "stdout-path"],
                                          text=True, timeout=10).strip()
    if stdout_path != "/soc/virtio0@310a0000":
        raise AssertionError("DT does not select the generated VirtIO console")
    names = endpoints(case["backend"])
    token = ("CONSOLE_" + uuid.uuid4().hex).encode()
    with ConsoleVM([*command(binary, case["backend"], "16G", generated=False),
                    *boot, "-dtb", dtb], case["backend"], directory, case["timeout"]) as vm:
        vm.request("cont")
        vm.wait(b"CONSOLE_CI_SHELL_READY")
        # The guest expands t; command echo cannot contain the final markers.
        script = (b"t=" + token + b"; echo; echo $t:BOOT_BEGIN; "
                  b"cat /sys/devices/system/cpu/online; uname -r; echo $t:BOOT_END\n")
        (directory / "boot-probe.sh").write_bytes(script)
        vm.send(names[0], script)
        vm.wait(token + b":BOOT_END\r\n")
        release = read_json(HERE / "images.lock.json")["assets"]["iommu_kernel"]["kernel_release"]
        expected = token.decode() + ":BOOT_BEGIN\n0\n" + release + "\n" + token.decode() + ":BOOT_END"
        for name in names:
            if expected not in clean(vm.captures[name].decode(errors="replace")):
                raise AssertionError("missing Linux CPU/kernel shell response on " + name)
        for name in names:
            vm.send(name, b"echo; echo $t:INPUT:" + name.encode() + b"\n")
            vm.wait(token + b":INPUT:" + name.encode() + b"\r\n")
        end = token + b":INPUT:" + names[-1].encode() + b"\r\n"
        common = {n: bytes(vm.captures[n]).split(end, 1)[0] + end for n in names}
        hashes = {n: hashlib.sha256(data).hexdigest() for n, data in common.items()}
        if len(set(hashes.values())) != 1:
            raise AssertionError("console boot and command output differ between endpoints")
        if "telnet" in names:
            vm.reconnect()
            vm.send("telnet", b"echo; echo $t:RECONNECTED\n")
            vm.wait(token + b":RECONNECTED\r\n")
        data = payloads(names)
        vm.send(names[0], b"/console-probe " + token + b" " + str(256 * len(names)).encode() +
                b"; rc=$?; echo; echo $t:PROBE_STATUS:$rc\n")
        vm.wait(token + b":RAW_READY\n")
        barrier = threading.Barrier(len(names))

        def send_raw(name, value):
            barrier.wait(timeout=5)
            vm.send(name, value)

        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            pending = [pool.submit(send_raw, name, value) for name, value in data.items()]
            for future in pending:
                future.result(timeout=10)
        vm.wait(token + b":RAW_DONE\n")
        vm.wait(token + b":PROBE_STATUS:0\r\n")
        count, digest = raw_assertions({n: bytes(vm.captures[n]) for n in names}, token, names)
        vm.request("stop")
        vm.pump()
        for n in names:
            if FATAL.search(vm.captures[n].decode(errors="replace")):
                raise AssertionError("fatal output after console probe")
        for n in names:
            (directory / (n + "-decoded.log")).write_bytes(vm.captures[n])
        evidence = {"backend": case["backend"], "endpoints": names, "kernel": release,
                    "online": "0", "input_sources": names, "output_sha256": hashes,
                    "common_output_bytes": len(common[names[0]]), "concurrent_bytes": count,
                    "raw_sha256": digest, "source_order": True, "binary_echo": True,
                    "telnet_reconnect": "telnet" in names,
                    "dt": {"stdout_path": stdout_path, "sha256": sha256(dtb)}}
    evidence.update(exitcode=vm.proc.returncode, forced_shutdown=vm.forced)
    # Keep startup and shutdown diagnostics separate from guest byte streams.
    qemu_log = (directory / "qemu.log").read_text(errors="replace")
    if FATAL.search(qemu_log) or "console endpoint" in qemu_log:
        raise AssertionError("QEMU/backend reported an error")
    return evidence


def execute(work, case, paths, directory):
    bundle = bundle_dir(work, case)
    binary = bundle / "qemu-system-riscv64"
    scenario = case["scenario"]
    if scenario == "backend":
        run_logged([bundle / "virtio-console/backend-smoke"], directory / "backend.log", timeout=case["timeout"])
        if (directory / "backend.log").read_text().splitlines().count(SMOKE) != 1:
            raise AssertionError("incomplete console backend regression")
        evidence = {"marker": SMOKE, "exitcode": 0}
    elif scenario == "config":
        evidence = config_case(binary, directory, case["timeout"])
    else:
        evidence = linux_case(work, case, paths, directory, binary)
    evidence.update(scenario=scenario, qemu_sha256=sha256(binary),
                    input_sha256={name: sha256(path) for name, path in paths.items()},
                    logs={str(p.relative_to(directory)): sha256(p)
                          for p in directory.rglob("*.log") if p.is_file()})
    checks = [{"id": name, "status": "PASS"} for name in CHECKS[scenario]]
    evidence_assertions(case, evidence, checks)
    return evidence, checks
