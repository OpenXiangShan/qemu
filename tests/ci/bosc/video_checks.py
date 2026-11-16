"""Virtio-video guest and ownership acceptance. SPDX-License-Identifier: GPL-2.0-or-later."""
import math
import re

from checks import FATAL, clean
from common import HERE, read_json

SOCKET_MODES = ("bad-ack", "disconnect", "timeout", "pending-cancel")
FAULTS = ("pending-RX-cancel", "RX-unbind-pending", "decode-failure", "TX-reset",
          "RX-no-buffer", "encoder-backpressure", "encoder-exit", "sender-exit",
          "capture-restart", "capture-unbind", "sender-SIGKILL")
SCENARIOS = [("VP8", 320, 240), ("VP8", 640, 480), ("YUYV", 320, 240),
             ("YUYV", 640, 480), ("VP8", 320, 240)]
CHECKS = {"qom": ["qom-lifecycle"],
          "linux": ["rx-pixels", "binder-ownership", "early-A", "cleanup-backpressure",
                    "pause-resume", "system-reset"],
          "socket": ["socket-fault"]}
BOOT = "ABC_FIVE_INPUT_BOOT_PASS rootfs=pmem0 workload=pmem1 trigger=0x90000000"
SUITE = "ABC_LINUX_SUITE_PASS codec=NV12-VP8-NV12,YUYV resolutions=2 frames=320"
QOM = "QEMU_VIDEO_QOM_UNIT_PASS cycles=8 pause_resume=pass"


def checked_text(text):
    text = clean(text)
    if FATAL.search(text) or any(s in text for s in ("ABC_FAIL", "WARNING:", "sbi_trap_error:")):
        raise AssertionError("fatal virtio-video output")
    return text


def linux_assertions(text, report):
    lines = checked_text(text).splitlines()
    if (report.get("result") != "PASS" or report.get("pause_resume") != "PASS"
            or report.get("system_reset") != "PASS"):
        raise AssertionError("missing video pause/reset completion")
    counts = {"boots": lines.count(BOOT), "suites": lines.count(SUITE),
              "early_a": lines.count("ABC_EARLY_A_PASS B_queued=0 input_DQBUF=done"),
              "binder_tx": lines.count("ABC_TX_PASS binder_fd_identity=pass ownership=pass"),
              "binder_encoder": lines.count("ABC_ENCODER_PASS binder_fd_identity=pass independent_A_B=pass"),
              "binder_passthrough": lines.count("ABC_PASSTHROUGH_PASS binder_fd_identity=pass independent_A_B=pass"),
              "restarts": lines.count("ABC_RESTART_PASS after=encoder-cancel,RX-unbind,TX-reset,decode-failure")}
    faults = {name: sum(line.startswith("ABC_FAULT_PASS case=" + name + " ") for line in lines)
              for name in FAULTS}
    if counts != dict(boots=2, suites=2, early_a=6, binder_tx=10,
                      binder_encoder=6, binder_passthrough=4, restarts=2) or set(faults.values()) != {2}:
        raise AssertionError("incomplete video boot/Binder/cleanup evidence")
    frames, scenarios, boots, suites = [], [], 0, 0
    pixels = 0
    for line in lines:
        if line == BOOT:
            boots += 1
            if len(scenarios) != (boots - 1) * 5 or suites != boots - 1:
                raise AssertionError("video boot before previous suite completed")
        if line.startswith("ABC_RX "):
            match = re.fullmatch(r"ABC_RX session=(\d+) frame=(\d+) C=([0-2]) bytesused=(\d+) pixel=pass", line)
            if not match:
                raise AssertionError("invalid RX pixel result")
            frames.append(tuple(map(int, match.groups())))
        if line.startswith("ABC_LINUX_CASE_PASS "):
            match = re.fullmatch(r"ABC_LINUX_CASE_PASS format=(VP8|YUYV) width=(\d+) height=(\d+) "
                                 r"frames=64 pools=3\+3\+3 processes=3 binder_hops=2 pixel_id=pass "
                                 r"PSNR_Y=(\S+) PSNR_U=(\S+) PSNR_V=(\S+) submitted=64 received=64", line)
            if not match or len(scenarios) >= 10:
                raise AssertionError("invalid video scenario result")
            fmt, width, height, *psnr = match.groups()
            shape = (fmt, int(width), int(height))
            if (shape != SCENARIOS[len(scenarios) % 5] or boots != len(scenarios) // 5 + 1
                    or len(frames) != 64 or {f[1] for f in frames} != set(range(64))
                    or len({f[0] for f in frames}) != 1
                    or any(f[3] != int(width) * int(height) * (2 if fmt == "YUYV" else 1.5) for f in frames)
                    or any(math.isnan(float(p)) or float(p) < 35 for p in psnr)):
                raise AssertionError("missing/duplicate pixels, wrong format or poor video quality")
            pixels += len(frames)
            frames = []
            scenarios.append(shape)
        if line == SUITE:
            suites += 1
            if len(scenarios) != suites * 5 or boots != suites:
                raise AssertionError("video suite ended with incomplete scenarios")
    if pixels != 640 or frames or len(scenarios) != 10:
        raise AssertionError("video requires 640 actual RX pixel results")
    return dict(counts, scenario="linux", pixel_frames=pixels, scenarios=len(scenarios),
                fault_cases=faults, pause_resume="PASS", system_reset="PASS")


def socket_assertions(text, fixture, report, mode):
    lines = checked_text(text).splitlines()
    fixture = checked_text(fixture)
    if (mode not in SOCKET_MODES or report.get("result") != "PASS"
            or report.get("socket_fault") != mode
            or len(re.findall(r"(?m)^ABC_SOCKET_FAULT_PASS mode=" + re.escape(mode) + r" bounded_ms=\d+$", "\n".join(lines))) != 1
            or lines.count("ABC_LINUX_SUITE_PASS scope=socket-fault-only") != 1
            or len(re.findall(r"(?m)^SOCKET_FAULT_TRIGGERED mode=" + re.escape(mode) + r" sequence=\d+ bytes=153600$", fixture)) != 1
            or fixture.splitlines().count("SOCKET_FAULT_FIXTURE_PASS") != 1
            or mode in ("timeout", "pending-cancel") and not all(
                fixture.splitlines().count(marker) == 1 for marker in ("SOCKET_ACK_WITHHELD", "SOCKET_PEER_CLOSED"))):
        raise AssertionError("socket fault not proved by guest and fixture")
    return {"scenario": "socket", "socket_mode": mode, "guest_fault": "PASS", "fixture": "PASS"}


def evidence_assertions(case, evidence, checks):
    scenario = case["scenario"]
    if (evidence.get("scenario") != scenario
            or [c.get("id") for c in checks] != CHECKS[scenario]
            or any(c.get("status") != "PASS" for c in checks)):
        raise ValueError("missing virtio-video checks")
    if scenario == "qom":
        valid = evidence.get("cycles") == 8 and evidence.get("pause_resume") == "PASS"
    elif scenario == "linux":
        expected = dict(pixel_frames=640, boots=2, suites=2, early_a=6, binder_tx=10,
                        binder_encoder=6, binder_passthrough=4, restarts=2, scenarios=10,
                        fault_cases={name: 2 for name in FAULTS}, pause_resume="PASS", system_reset="PASS")
        valid = all(evidence.get(key) == value for key, value in expected.items())
    else:
        valid = (evidence.get("socket_mode") == case["socket_mode"]
                 and evidence.get("guest_fault") == evidence.get("fixture") == "PASS")
    specs = read_json(HERE / "images.lock.json")["assets"]
    if (not valid or evidence.get("input_sha256") != {name: specs[name]["sha256"] for name in case["assets"]}
            or not re.fullmatch(r"[a-f0-9]{64}", evidence.get("qemu_sha256", ""))
            or not evidence.get("logs")
            or any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in evidence["logs"].values())):
        raise ValueError("incomplete virtio-video evidence/provenance")
