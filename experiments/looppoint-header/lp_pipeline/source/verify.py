#!/usr/bin/env python3
"""Verify all-workload static map hashes, addresses, and exact PC ranges."""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lp_pipeline.files import sha as sha256
from lp_pipeline.graphs.elf import parse_disassembly as _parse_disassembly


def verify_batch(root):
    root = Path(root)
    batch = json.loads((root / "batch-static-maps.json").read_text())
    if batch.get("workloads") != len(batch.get("reports", [])):
        raise ValueError("static batch workload count mismatch")
    reports = []
    for record in batch["reports"]:
        workload_dir = root / record["workload"]
        manifest = json.loads((workload_dir / "manifest.json").read_text())
        mark_map = json.loads((workload_dir / "static-mark-map.json").read_text())
        filter_map = json.loads((workload_dir / "static-filter-candidates.json").read_text())
        if manifest["binary_sha256"] != mark_map["binary_sha256"] or manifest["binary_sha256"] != filter_map["binary_sha256"]:
            raise ValueError(f"ELF hash mismatch for {record['workload']}")
        disassembly_path = Path(manifest["disassembly_path"])
        symbols_path = Path(manifest["symbols_path"])
        instructions = _parse_disassembly(disassembly_path.read_text())
        starts = {ins["pc"] for ins in instructions}
        ends = {ins["pc"] + ins["size"] for ins in instructions}
        for candidate in mark_map["candidates"]:
            if int(candidate["pc"], 16) not in starts:
                raise ValueError(f"mark PC is not an instruction start: {record['workload']} {candidate['pc']}")
        for begin_text, end_text in filter_map["proposed_filter_ranges"]:
            begin, end = int(begin_text, 16), int(end_text, 16)
            if begin not in starts or end not in ends:
                raise ValueError(f"filter range not instruction-aligned: {record['workload']} {begin_text}-{end_text}")
            pc = begin
            for ins in instructions:
                if ins["pc"] < begin or ins["pc"] >= end:
                    continue
                if ins["pc"] != pc:
                    raise ValueError(f"filter range crosses an unmapped gap: {record['workload']} {pc:#x}")
                pc += ins["size"]
            if pc != end:
                raise ValueError(f"filter range does not end on a decoded instruction: {record['workload']} {end:#x}")
        if sha256(Path(manifest["binary"])) != manifest["binary_sha256"]:
            raise ValueError(f"final ELF hash changed for {record['workload']}")
        if sha256(disassembly_path) != manifest["disassembly_sha256"]:
            raise ValueError(f"disassembly identity changed for {record['workload']}")
        if sha256(symbols_path) != manifest["symbols_sha256"]:
            raise ValueError(f"symbol identity changed for {record['workload']}")
        reports.append({"workload": record["workload"],
                        "mark_candidates": len(mark_map["candidates"]),
                        "unresolved_marks": len(mark_map["unresolved"]),
                        "filter_candidates": len(filter_map["candidates"]),
                        "proposed_filter_ranges": len(filter_map["proposed_filter_ranges"]),
                        "unresolved_filter": len(filter_map["unresolved"])})
    return {"status": "PASS", "workloads": len(reports), "reports": reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = verify_batch(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"status": report["status"], "workloads": report["workloads"]}, indent=2))


if __name__ == "__main__":
    main()
