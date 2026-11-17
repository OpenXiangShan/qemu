"""Fail-closed acceptance for Kunminghu native CPU and blk checkpoints.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import re

from checks import FATAL, clean
from common import HERE, read_json

ASSETS = {"video_kernel", "video_socket_firmware", "kmh_checkpoint_initrd"}
EXPECTED = {
    "cpu-smoke": ["create", "restore"],
    "cpu": ["baseline", "s-mode", "u-mode", "continue", "reslice", "interval", "qmp"],
    "blk": ["baseline", "create", "native-directory", "zstd-restore", "disk-data",
            "raw-restore", "load-property", "frozen-unchanged"],
    "invalid": ["truncated", "corrupt", "trailing", "wrong-ram", "bad-entry", "bad-firmware",
                "disk-size", "disk-sha256", "topology-mismatch", "bad-cpu-record", "bad-vlen", "bad-mode", "bad-virtual",
                "bad-hartid", "bad-bitmap", "bad-leader", "bad-layout", "external-stub", "unsupported-m",
                "unsupported-bad-m", "unsupported-bad-virt", "unsupported-bad-vs-file"],
    "linux-ext4": ["create-mounted", "native-directory", "restore-shell", "direct-read",
                   "direct-write-read", "umount", "fsck", "persisted-data", "frozen-unchanged"],
}
BLK_MARKERS = ["CPT_CPU_PASS GPR/FPR/vector/vstart/vcsr/RAM",
               "CPT_QUEUE_PASS index=1 irq=1 no-reinit", "CPT_WRITE_PASS", "CPT_FLUSH_PASS",
               "CPT_READBACK_PASS index=4 irq=4", "CPT_RESET_PASS", "CPT_BLK_PASS"]
LINUX_MARKERS = ["LINUX_EXT4_RESUMED pid=", "LINUX_EXT4_SHELL_RESUMED",
                 "+ ls -l /mnt/blk", "checkpoint-visible.txt", "LINUX_EXT4_LS_PASS",
                 "+ /cpt-io verify", "LINUX_EXT4_DIRECT_READ_PASS bytes=4096",
                 "LINUX_EXT4_DIRECT_WRITE_READ_PASS bytes=4096", "+ umount /mnt/blk",
                 "LINUX_EXT4_UMOUNT_PASS /dev/vda", "LINUX_EXT4_SHELL_PASS", "LINUX_EXT4_PASS"]


def validate_log(text, required=(), forbidden=()):
    text = clean(text)
    if FATAL.search(text) or re.search(r"CPT_FAIL|KMH_CPU_FAIL|LINUX_EXT4_FAIL|I/O error|Buffer I/O|EXT4-fs error", text):
        raise AssertionError("fatal Kunminghu checkpoint output")
    for token in required:
        if token not in text:
            raise AssertionError("missing checkpoint evidence: " + token)
    if any(token in text for token in forbidden):
        raise AssertionError("unexpected cold boot or premature completion")
    return text


def ordered(text, markers):
    text = validate_log(text)
    pos = 0
    for marker in markers:
        found = text.find(marker, pos)
        if found < 0:
            raise AssertionError("missing/out-of-order checkpoint evidence: " + marker)
        pos = found + len(marker)


def evidence_assertions(case, evidence, checks):
    names = EXPECTED[case["scenario"]]
    if ([c.get("id") for c in checks] != names or any(c.get("status") != "PASS" for c in checks)
            or evidence.get("scenario") != case["scenario"]
            or evidence.get("check_count") != len(names)
            or type(evidence.get("commands")) is not int or evidence["commands"] < 1
            or evidence.get("scratch_cleaned") is not True
            or evidence.get("guest_exit") != 0):
        raise ValueError("missing/invalid Kunminghu checkpoint checks")
    for digest in [evidence.get("qemu_sha256", ""), *evidence.get("logs", {}).values()]:
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("invalid checkpoint evidence digest")
    if not evidence.get("logs"):
        raise ValueError("missing checkpoint logs")
    specs = read_json(HERE / "images.lock.json")["assets"]
    if evidence.get("input_sha256") != {name: specs[name]["sha256"] for name in case["assets"]}:
        raise ValueError("checkpoint input provenance mismatch")
    if case["scenario"] in ("blk", "linux-ext4"):
        if (evidence.get("frozen_unchanged") is not True or evidence.get("portable_sections") != [5, 2, 3]
                or evidence.get("persisted_bytes") != (512 if case["scenario"] == "blk" else 4096)):
            raise ValueError("missing portable device/disk evidence")
    if case["scenario"] == "linux-ext4" and (
            evidence.get("direct_io") is not True or evidence.get("unmounted") is not True
            or evidence.get("fsck_exit") != 0):
        raise ValueError("missing Linux direct I/O/unmount evidence")
