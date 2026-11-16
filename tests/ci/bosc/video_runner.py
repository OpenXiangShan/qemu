"""Video execution through the common CI worker. SPDX-License-Identifier: GPL-2.0-or-later."""
import shutil
import sys

from build import bundle_dir
from common import HERE, read_json, run_logged, sha256
from video_checks import CHECKS, QOM, checked_text, evidence_assertions, linux_assertions, socket_assertions

TOOLS = HERE / "virtio-video"


def execute(work, case, paths, directory):
    binary = bundle_dir(work, case) / "qemu-system-riscv64"
    scenario = case["scenario"]
    if scenario == "qom":
        log = directory / "video-qom.log"
        run_logged([sys.executable, TOOLS / "test-qom.py", binary, log],
                   directory / "video-harness.log", timeout=case["timeout"])
        if checked_text(log.read_text()).splitlines().count(QOM) != 1:
            raise AssertionError("missing QOM lifecycle result")
        evidence = {"scenario": "qom", "cycles": 8, "pause_resume": "PASS"}
        logs = [log]
    else:
        inputs = directory / "inputs"
        inputs.mkdir()
        if scenario == "linux":
            names = {"Image": "video_kernel", "fw_jump.bin": "video_fw_jump", "video-abc.dtb": "video_dtb",
                     "rootfs.ext4": "video_rootfs", "workload.ext4": "video_workload", "trigger.info": "video_trigger"}
            for filename, name in names.items():
                shutil.copyfile(paths[name], inputs / filename)
            if (inputs / "video-abc.dtb").read_bytes() not in (inputs / "fw_jump.bin").read_bytes():
                raise ValueError("video firmware does not embed the locked DTB")
            args = ["--firmware", inputs / "fw_jump.bin", "--five-inputs", inputs, "--pause", "--reset"]
        else:
            args = ["--firmware", paths["video_socket_firmware"], "--initrd", paths["video_socket_initrd"],
                    "--socket-mode", case["socket_mode"]]
        output = directory / "video-run"
        run_logged([sys.executable, TOOLS / "run-linux.py", "--qemu", binary,
                    "--image", paths["video_kernel"], *args, "--timeout", str(case["timeout"] - 30),
                    "--output", output], directory / "video-harness.log", timeout=case["timeout"])
        report = read_json(output / "result.json")
        # Do not accept results from a different host executable or harness.
        if (report.get("harness_sha256") != sha256(TOOLS / "run-linux.py")
                or report.get("inputs", {}).get("qemu", {}).get("sha256") != sha256(binary)
                or report.get("inputs", {}).get("image", {}).get("sha256") != sha256(paths["video_kernel"])):
            raise ValueError("video run input/harness identity mismatch")
        uart = output / "uart.log"
        stderr = output / "qemu.log"
        if report.get("uart_sha256") != sha256(uart) or report.get("stderr_sha256") != sha256(stderr):
            raise ValueError("video raw log hash mismatch")
        checked_text(stderr.read_text(errors="replace"))
        logs = [uart, stderr, output / "result.json"]
        if scenario == "linux":
            evidence = linux_assertions(uart.read_text(errors="replace"), report)
        else:
            fixture = output / "socket-fixture.log"
            evidence = socket_assertions(uart.read_text(errors="replace"), fixture.read_text(),
                                         report, case["socket_mode"])
            logs.append(fixture)
    evidence.update(qemu_sha256=sha256(binary), input_sha256={name: sha256(path) for name, path in paths.items()},
                    logs={str(log.relative_to(directory)): sha256(log) for log in logs})
    checks = [{"id": name, "status": "PASS"} for name in CHECKS[scenario]]
    evidence_assertions(case, evidence, checks)
    return evidence, checks
