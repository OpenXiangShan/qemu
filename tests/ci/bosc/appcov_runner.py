"""Five-stage appcov collection with the current plugin and parser.

SPDX-License-Identifier: GPL-2.0-or-later
"""
import shlex
import socket
import sys
import tempfile
import time

from appcov_checks import CHECKS, RUNS, coverage_assertions, evidence_assertions, guest_assertions
from build import bundle_dir
from checks import FATAL, clean
from common import HERE, SOURCE, run_logged, sha256, write_json

TRIGGER = '''[cmd]
start_addr: 0x90000000
guest_start_addr: 0x90400000
[cmd_end]
[task]
GLOBAL_CFG="-h off -c x -r on -p on"
CASE_APPCOV_CMD<<EOF_CASE
set -eu
cd /opt/package/appcov
/opt/coverage-run --run-id asm-left -- ./fixture
/opt/coverage-run --run-id asm-right -- ./fixture right
/opt/coverage-run --run-id asm-repeat -- ./fixture
echo APPCOV_CI_PASS
sync
EOF_CASE
CASE_APPCOV_CFG="-c x -r on -p on"
[task_end]
[guest_task]
[guest_task_end]
'''


def collect(binary, args, directory, timeout):
    # Import lazily: offline acceptance/manifest checks need no running QEMU.
    from runner import QEMUMachine, shutdown_vm
    (directory / "replay-command.txt").write_text(shlex.join(map(str, [
        binary, "-display", "none", "-monitor", "none", "-serial", "stdio", *args])) + "\n")
    text = ""
    with tempfile.TemporaryDirectory(prefix="appcov-ci-") as tmp:
        vm = QEMUMachine(str(binary), args=list(map(str, args)), name="qemu",
                         base_temp_dir=tmp, log_dir=str(directory), qmp_timer=5)
        vm.set_console()
        try:
            vm.launch()
            write_json(directory / "process.json", {"pid": vm.get_pid(), "argv": list(vm._qemu_full_args)})
            console = vm.console_socket
            console.settimeout(0.25)
            deadline = time.monotonic() + timeout
            with (directory / "uart0.log").open("wb") as uart:
                while time.monotonic() < deadline:
                    try:
                        data = console.recv(65536)
                        if not data:
                            raise RuntimeError("appcov console closed before completion")
                        uart.write(data)
                        uart.flush()
                        text += data.decode(errors="replace")
                    except socket.timeout:
                        pass
                    normalized = clean(text)
                    if FATAL.search(normalized) or "TEST FAIL" in normalized.splitlines():
                        raise AssertionError("appcov guest failed")
                    if "TEST DONE" in normalized.splitlines():
                        guest_assertions(text)
                        break
                    if not vm.is_running():
                        raise RuntimeError(f"QEMU exited before appcov completion: {vm.exitcode()}")
                else:
                    raise TimeoutError("appcov guest exceeded its deadline")
            vm.qmp("stop")
            # Capture any late fatal UART output before stopping the VM.
            with (directory / "uart0.log").open("ab") as uart:
                while True:
                    try:
                        data = console.recv(65536)
                    except socket.timeout:
                        break
                    if not data:
                        break
                    uart.write(data)
                    text += data.decode(errors="replace")
            guest_assertions(text)
        finally:
            try:
                shutdown_vm(vm)
            finally:
                write_json(directory / "cleanup.json", {"exitcode": vm.exitcode(), "running": vm.is_running()})
        if vm.exitcode() != 0:
            raise AssertionError("QEMU did not exit cleanly")
    return vm.exitcode()


def execute(work, case, paths, directory):
    bundle = bundle_dir(work, case)
    binary = bundle / "qemu-system-riscv64"
    plugin = bundle / "contrib/plugins/libappcov.so"
    cli = SOURCE / "contrib/appcov/appcov"
    run_logged([sys.executable, cli, "index", "--elf", paths["appcov_elf"],
                "--out", directory / "index"], directory / "index.log", timeout=30)
    trigger = directory / "trigger.info"
    trigger.write_text(TRIGGER)
    args = ["-L", bundle / "share/qemu", "-M",
            "xiangshan-kunminghu,generated-dtb=on,autotest-dtb=on,fw-jump-fdt-addr=0x82200000",
            "-cpu", "xiangshan-kunminghu", "-smp", "1", "-m", "16G", "-accel", "tcg,thread=single",
            "-no-reboot", "-bios", paths["fw_jump"],
            "-device", "loader,file=" + paths["kmh_h_stream_kernel"] + ",addr=0x80400000",
            "-device", "loader,file=" + paths["rootfs"] + ",addr=0x3c0000000",
            "-device", "loader,file=" + paths["appcov_workload"] + ",addr=0x3e0000000",
            "-device", f"loader,file={trigger},addr=0x90000000",
            "-plugin", f"{plugin},index={directory / 'index'},out-dir={directory / 'coverage'}",
            "-d", "plugin", "-D", directory / "plugin.log"]
    exitcode = collect(binary, args, directory, case["timeout"] - 90)
    run_logged([sys.executable, cli, "merge", "--index", directory / "index", "--runs",
                *(directory / "coverage" / name for name in RUNS), "--out", directory / "union"],
               directory / "merge.log", timeout=30)
    for name in (*RUNS, "union"):
        folder = directory / ("union" if name == "union" else "coverage/" + name)
        run_logged([sys.executable, cli, "report", "--index", directory / "index",
                    "--run", folder, "--source-map", "/appcov-ci=" + str(HERE / "appcov"),
                    "--out", directory / ("report-" + name)], directory / ("report-" + name + ".log"), timeout=30)
    evidence = coverage_assertions(directory, sha256(paths["appcov_elf"]))
    logs = ("uart0.log", "qemu.log", "plugin.log", "cleanup.json")
    if FATAL.search(clean((directory / "qemu.log").read_text(errors="replace"))):
        raise AssertionError("fatal QEMU output")
    evidence.update(guest_complete=True, exitcode=exitcode, qemu_sha256=sha256(binary),
                    plugin_sha256=sha256(plugin), input_sha256={name: sha256(path) for name, path in paths.items()},
                    logs={name: sha256(directory / name) for name in logs})
    checks = [dict(id=name, status="PASS") for name in CHECKS]
    evidence_assertions(case, evidence, checks)
    return evidence, checks
