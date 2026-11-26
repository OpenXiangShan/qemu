"""Independent appcov acceptance oracle. SPDX-License-Identifier: GPL-2.0-or-later."""
import hashlib
import re

from checks import FATAL, clean
from common import HERE, read_json

ASSETS = {"fw_jump", "kmh_h_stream_kernel", "rootfs", "appcov_workload", "appcov_elf"}
CHECKS = ["APPCOV-FIVE-STAGE", "APPCOV-COMPLETE", "APPCOV-EXACT-BITMAPS",
          "APPCOV-REPEAT", "APPCOV-METRICS", "APPCOV-UNION", "APPCOV-REPORTS"]
RUNS = ("asm-left", "asm-right", "asm-repeat")
# Fixture instruction order: argc, constant, branch, right, jump, left,
# exit number, ecall, unreachable addi, unreachable ret.
HITS = {"asm-left": [0, 1, 2, 5, 6, 7],
        "asm-right": [0, 1, 2, 3, 4, 6, 7],
        "asm-repeat": [0, 1, 2, 5, 6, 7],
        "union": list(range(8))}
EXPECTED = {"asm-left": [6, 1, 3, 1, 6], "asm-right": [7, 1, 3, 1, 7],
            "asm-repeat": [6, 1, 3, 1, 6], "union": [8, 1, 4, 2, 8]}
TOTALS = [10, 2, 5, 2, 10]
METRICS = ("instructions", "functions", "basic_blocks", "conditional_branch_directions", "source_lines")


def bitmap(indices, count):
    result = bytearray((count + 7) // 8)
    for index in indices:
        result[index >> 3] |= 1 << (index & 7)
    return bytes(result)


def guest_assertions(text):
    text = clean(text)
    lines = text.splitlines()
    if (FATAL.search(text) or lines.count("APPCOV_CI_PASS") != 1
            or lines.count("TEST DONE") != 1 or "TEST FAIL" in lines
            or lines.index("APPCOV_CI_PASS") > lines.index("TEST DONE")):
        raise AssertionError("missing actual appcov completion or fatal guest output")


def coverage_assertions(directory, elf_sha256):
    model = read_json(directory / "index/index.json")
    if (model["elf_sha256"] != elf_sha256 or model["instruction_count"] != 10
            or len(model["functions"]) != 2 or len(model["blocks"]) != 5
            or len(model["branches"]) != 1 or len(model["lines"]) != 10
            or model["analysis"]["unrecognized_addresses"]):
        raise AssertionError("fixture index denominator differs from hand-counted program")
    metrics = {}
    for name in (*RUNS, "union"):
        folder = directory / ("union" if name == "union" else "coverage/" + name)
        run = read_json(folder / "result.json")
        if (run["status"] != "complete" or run["index_id"] != model["index_id"]
                or run["elf_sha256"] != elf_sha256 or run["run_id"] != name):
            raise AssertionError("incomplete or mismatched appcov run: " + name)
        if name != "union" and (run.get("bound") is not True or run.get("wait_status") != 0):
            raise AssertionError("target failed or was never bound: " + name)
        branches = [4, 5] if name == "union" else [4 if name == "asm-right" else 5]
        for kind, expected in (("instructions", bitmap(HITS[name], 10)),
                               ("branches", bitmap(branches, 20))):
            data = (folder / (kind + ".bits")).read_bytes()
            if data != expected or run[kind + "_sha256"] != hashlib.sha256(data).hexdigest():
                raise AssertionError("wrong coverage bits/checksum: " + name + "/" + kind)
        summary = read_json(directory / ("report-" + name) / "summary.json")
        values = [dict(hit=hit, total=total, percent=round(100 * hit / total, 4))
                  for hit, total in zip(EXPECTED[name], TOTALS)]
        if (summary["collection_status"] != "complete" or summary["index_id"] != model["index_id"]
                or summary["elf_sha256"] != elf_sha256
                or [summary[key] for key in METRICS] != values):
            raise AssertionError("incorrect coverage metrics: " + name)
        report = directory / ("report-" + name)
        if not all((report / filename).is_file() for filename in ("index.html", "disassembly.html", "coverage.info")):
            raise AssertionError("missing HTML/LCOV artifacts")
        lcov = (report / "coverage.info").read_text()
        if (f'LF:10\nLH:{EXPECTED[name][-1]}\n' not in lcov
                or len(re.findall(r"(?m)^DA:", lcov)) != 10 or "BRDA:" in lcov):
            raise AssertionError("incorrect source-line LCOV export")
        metrics[name] = dict(zip(METRICS, values))
    if read_json(directory / "union/result.json").get("members") != list(RUNS):
        raise AssertionError("unexpected union members")
    return {"index_id": model["index_id"], "metrics": metrics, "repeat_identical": True}


def evidence_assertions(case, evidence, checks):
    specs = read_json(HERE / "images.lock.json")["assets"]
    valid_metrics = {name: {key: dict(hit=hit, total=total, percent=round(100 * hit / total, 4))
                            for key, hit, total in zip(METRICS, EXPECTED[name], TOTALS)}
                     for name in (*RUNS, "union")}
    if ([c.get("id") for c in checks] != CHECKS or any(c.get("status") != "PASS" for c in checks)
            or evidence.get("metrics") != valid_metrics or evidence.get("repeat_identical") is not True
            or evidence.get("guest_complete") is not True or evidence.get("exitcode") != 0
            or evidence.get("input_sha256") != {name: specs[name]["sha256"] for name in case["assets"]}
            or any(not re.fullmatch(r"[a-f0-9]{64}", evidence.get(key, ""))
                   for key in ("qemu_sha256", "plugin_sha256", "index_id"))
            or not evidence.get("logs")
            or any(not re.fullmatch(r"[a-f0-9]{64}", value) for value in evidence["logs"].values())):
        raise ValueError("missing or inconsistent appcov evidence")
