#!/usr/bin/env python3
"""Run one isolated QEMU profile with candidate FILTER ranges and map-audit sidecars."""
from lp_pipeline.paths import ROOT
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = ROOT
BASE = Path("/nfs/home/zhengzhongqiang/WorkL3Prefetch")
PIPELINE = BASE / "looppoint-experiments/20261118-splash2-riscv-test"


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_image_contract(static_binary_sha256, firmware, image_manifest):
    manifest = json.loads(Path(image_manifest).read_text())
    if manifest.get("status") != "PASS":
        raise ValueError("image manifest is not PASS")
    if manifest.get("binary_sha256") != static_binary_sha256:
        raise ValueError("static ELF/image ELF hash mismatch")
    if sha(firmware) != manifest.get("firmware_sha256"):
        raise ValueError("firmware/image manifest hash mismatch")
    return manifest


def run_profile(*, workload, static_root, maps_root=None, qemu, plugin, firmware, image_manifest,
                output, tcg="single", interval=10_000_000, tile_work=1_000_000,
                filter_mode="apply", filter_map=None, canonical_boundary_map=None,
                region_tolerance_pct=3):
    sys.path.insert(0, str(PIPELINE))
    from splash2_pipeline import qemu_profile_command, workload_specs
    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f"output must be fresh: {output}")
    output.mkdir(parents=True, exist_ok=True)
    static_dir = Path(static_root) / workload
    source_map_dir = Path(maps_root) / workload if maps_root else static_dir
    map_dir = output / "runtime-map"
    map_dir.mkdir()
    summary = json.loads((source_map_dir / "map-summary.json").read_text())
    if sha(summary["binary"]) != summary["binary_sha256"]:
        raise ValueError("map summary does not match final ELF")
    image = validate_image_contract(summary["binary_sha256"], firmware, image_manifest)
    shutil.copyfile(source_map_dir / "map-summary.json", map_dir / "map-summary.json")
    shutil.copyfile(source_map_dir / "static-blocks.tsv", map_dir / "static-blocks.tsv")
    candidate_filter_map = static_dir / "static-filter-ranges.tsv"
    active_filter_map = Path(filter_map) if filter_map else candidate_filter_map
    if filter_mode == "audit_unfiltered":
        (map_dir / "sync-ranges.tsv").write_text("")
    elif filter_mode == "apply":
        shutil.copyfile(active_filter_map, map_dir / "sync-ranges.tsv")
    else:
        raise ValueError("filter_mode must be apply or audit_unfiltered")
    marks = json.loads((static_dir / "static-mark-map.json").read_text())
    boundary_map_path = Path(canonical_boundary_map) if canonical_boundary_map else None
    if boundary_map_path:
        boundary_meta = json.loads((boundary_map_path / "boundary-map.json").read_text())
        if boundary_meta.get("binary_sha256") != summary["binary_sha256"]:
            raise ValueError("canonical boundary map ELF hash mismatch")
        for name in ("stable-map.tsv", "barrier-markers.txt", "audit-markers.tsv"):
            shutil.copyfile(boundary_map_path / name, map_dir / name)
        barriers_path = map_dir / "barrier-markers.txt"
        audit_marks_path = map_dir / "audit-markers.tsv"
    else:
        barriers = sorted({row["pc"] for row in marks["candidates"]
                           if row["type"] == "BARRIER_COMPLETE"}, key=lambda pc: int(pc, 16))
        barriers_path = map_dir / "barrier-markers.txt"
        barriers_path.write_text("".join(pc + "\n" for pc in barriers))
        team_marks = [row for row in marks["candidates"]
                      if row["type"] in {"TEAM_FORK_BEGIN", "TEAM_JOIN_COMPLETE"}]
        audit_marks_path = map_dir / "audit-markers.tsv"
        audit_marks_path.write_text("".join(
            f"{row['pc']}\t{row['type']}\t{row['trigger']}\n" for row in team_marks))

    spec = next((item for item in workload_specs(2) if item.name == workload), None)
    if spec is None:
        raise ValueError(f"unknown SPLASH-2 workload: {workload}")
    profile_dir = output / "profile"
    command = qemu_profile_command(Path(qemu), Path(firmware), Path(plugin),
                                   profile_dir, map_dir, spec, interval=interval,
                                   boundary_mode="gem5-backedge")
    command[command.index("-accel") + 1] = f"tcg,thread={tcg}"
    plugin_index = command.index("-plugin") + 1
    command[plugin_index] += (f",tile-work={tile_work}"
                              f",barrier-markers={barriers_path.resolve()}"
                              f",audit-markers={audit_marks_path.resolve()}")
    operation_map = static_dir / "sync-operations.tsv"
    if operation_map.exists():
        # Barrier events come from object/thread operation returns, not raw
        # all-hart arrival counts at a static PC.
        barriers_path.write_text("")
        command[plugin_index] += (f",sync-operations={operation_map.resolve()}"
                                f",sync-context-apply={'true' if filter_mode == 'apply' else 'false'}")
    if boundary_map_path:
        command[plugin_index] += (f",stable-map={(map_dir / 'stable-map.tsv').resolve()}"
                                  f",region-tolerance-pct={region_tolerance_pct}")
    command.extend(["-serial", f"file:{(output / 'uart.log').resolve()}"])
    identity = {
        "workload": workload, "harts": 2, "tcg": tcg,
        "binary": summary["binary"], "binary_sha256": summary["binary_sha256"],
        "image_manifest": str(Path(image_manifest).resolve()),
        "image_manifest_sha256": sha(image_manifest),
        "image_binary_sha256": image["binary_sha256"],
        "image_argv": image.get("argv"), "image_stdin": image.get("stdin"),
        "image_input_archive": image.get("input_archive"),
        "harts": image.get("harts"),
        "firmware": str(Path(firmware).resolve()), "firmware_sha256": sha(firmware),
        "qemu": str(Path(qemu).resolve()), "qemu_sha256": sha(qemu),
        "plugin": str(Path(plugin).resolve()), "plugin_sha256": sha(plugin),
        "filter_mode": filter_mode,
        "candidate_filter_map": str(candidate_filter_map.resolve()),
        "sync_operations_sha256": sha(operation_map) if operation_map.exists() else None,
        "sync_context_apply": operation_map.exists() and filter_mode == "apply",
        "candidate_filter_map_sha256": sha(candidate_filter_map),
        "filter_map": str(active_filter_map.resolve()), "filter_map_sha256": sha(active_filter_map),
        "static_mark_map": str((static_dir / "static-mark-map.json").resolve()),
        "static_mark_map_sha256": sha(static_dir / "static-mark-map.json"),
        "audit_mark_sites_sha256": sha(audit_marks_path),
        "canonical_boundary_map": str(boundary_map_path.resolve()) if boundary_map_path else None,
        "canonical_boundary_map_sha256": sha(boundary_map_path / "boundary-map.json") if boundary_map_path else None,
        "region_tolerance_pct": region_tolerance_pct if boundary_map_path else None,
        "argv": image.get("argv", list(spec.argv)), "interval": interval, "tile_work": tile_work,
    }
    (output / "identity.json").write_text(json.dumps(identity, indent=2, sort_keys=True) + "\n")
    (output / "command.json").write_text(json.dumps(command, indent=2) + "\n")
    with (output / "stdout.log").open("w") as stdout, (output / "stderr.log").open("w") as stderr:
        result = subprocess.run(command, cwd=output, stdout=stdout, stderr=stderr)
    receipt = {"returncode": result.returncode,
               "roi_complete": (profile_dir / "looppoint-regions.jsonl").exists() and
                               '"roi_end_seen":true' in
                               (profile_dir / "looppoint-regions.jsonl").read_text(),
               "pc_audit_exists": (profile_dir / "instruction-pcs.jsonl").exists(),
               "output": str(output.resolve())}
    (output / "result.json").write_text(json.dumps(receipt, indent=2) + "\n")
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, command)
    return identity, receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", required=True)
    parser.add_argument("--static-root", type=Path, required=True)
    parser.add_argument("--maps-root", type=Path,
                        help="optional historical runtime-map comparison; fresh ELF-derived maps are default")
    parser.add_argument("--qemu", type=Path, required=True)
    parser.add_argument("--plugin", type=Path, required=True)
    parser.add_argument("--firmware", type=Path, required=True)
    parser.add_argument("--image-manifest", type=Path, required=True,
                        help="image.json binding the embedded ELF and firmware hashes")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--filter-mode", choices=["apply", "audit_unfiltered"], default="apply")
    parser.add_argument("--filter-map", type=Path)
    parser.add_argument("--canonical-boundary-map", type=Path,
                        help="stable/barrier/team input directory for priority-based canonical regions")
    parser.add_argument("--region-tolerance-pct", type=int, default=3)
    parser.add_argument("--tcg", choices=["single", "multi"], default="single")
    parser.add_argument("--interval", type=int, default=10_000_000)
    parser.add_argument("--tile-work", type=int, default=1_000_000)
    args = parser.parse_args()
    identity, result = run_profile(workload=args.workload,
                                   static_root=args.static_root,
                                   maps_root=args.maps_root, qemu=args.qemu,
                                   plugin=args.plugin, firmware=args.firmware,
                                   image_manifest=args.image_manifest,
                                   output=args.output, tcg=args.tcg,
                                   interval=args.interval, tile_work=args.tile_work,
                                   filter_mode=args.filter_mode, filter_map=args.filter_map,
                                   canonical_boundary_map=args.canonical_boundary_map,
                                   region_tolerance_pct=args.region_tolerance_pct)
    print(json.dumps({"result": result, "binary_sha256": identity["binary_sha256"],
                      "filter_map_sha256": identity["filter_map_sha256"]}, indent=2))


if __name__ == "__main__":
    main()
