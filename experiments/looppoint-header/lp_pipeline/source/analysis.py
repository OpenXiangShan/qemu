#!/usr/bin/env python3
"""Generate fresh static mark/filter candidates for a SPLASH-2 map library."""
import hashlib
import json
import subprocess
from pathlib import Path

from lp_pipeline.source.barriers import audit as audit_barriers
from lp_pipeline.graphs.scfg import build_scfg
from lp_pipeline.source.filters import _parse_symbols, build_static_filter_map
from lp_pipeline.source.marks import build_mark_map
from lp_pipeline.files import sha as sha256


def _load_legacy_ranges(path):
    result = []
    for line_no, line in enumerate(Path(path).read_text().splitlines(), 1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        if len(fields) != 2:
            raise ValueError(f"invalid legacy range at {path}:{line_no}")
        result.append((fields[0], fields[1]))
    return result


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")



def derive_runtime_artifacts(workload, binary, binary_hash, symbols_text, disassembly_text, *, bbv_source="static"):
    if bbv_source=="tcg-tb":
        return derive_tcg_runtime_artifacts(workload,binary,binary_hash,symbols_text,disassembly_text)
    if bbv_source!="static":raise ValueError("unknown BBV source")
    """Project the SCFG blocks onto the BBV profiler's runtime table."""
    graph = build_scfg(disassembly_text, binary_hash)
    symbols = _parse_symbols(symbols_text)
    calls_by_target = {}
    for transfer in graph["transfers"]:
        if transfer["kind"] == "call" and transfer.get("target_pc") is not None:
            calls_by_target.setdefault(transfer["target_pc"], []).append(transfer["pc"])

    roi_calls = []
    for hook in ("__parsec_roi_begin", "__parsec_roi_end"):
        if hook not in symbols:
            raise ValueError(f"missing ROI hook symbol: {hook}")
        target = hex(symbols[hook][0])
        sites = calls_by_target.get(target, [])
        if len(sites) != 1:
            raise ValueError(f"expected one call to {hook}, found {len(sites)}")
        roi_calls.append(sites[0])

    begin_call, end_call = roi_calls
    call_blocks = {node["terminator_pc"]: node for node in graph["nodes"]
                   if node["terminator_kind"] == "call"}
    roi_begin = call_blocks[begin_call]["end"]
    if not any(edge["kind"] == "call_return" and
               edge["src"] == call_blocks[begin_call]["id"] and edge["dst"] == roi_begin
               for edge in graph["edges"]):
        raise ValueError("ROI begin call has no return-site block")

    ranges = sorted((int(node["begin"], 16), int(node["end"], 16),
                     len(node["instruction_pcs"])) for node in graph["nodes"])
    app_begin = ranges[0][0]
    app_end = max(end for _, end, _ in ranges)
    summary = {
        "status": "PASS", "workload": workload, "binary": str(Path(binary).resolve()),
        "binary_sha256": binary_hash, "harts": 2,
        "app_begin": f"0x{app_begin:x}", "app_end": f"0x{app_end:x}",
        "roi_begin": roi_begin, "roi_begin_policy": "return PC after __parsec_roi_begin call",
        "roi_end": end_call, "roi_end_policy": "call PC before __parsec_roi_end",
        "static_instruction_count": sum(count for _, _, count in ranges),
        "basic_block_count": len(ranges),
        "basic_block_source": "scfg.build_scfg",
        "map_derivation": "final ELF nm/objdump; no historical map input",
    }
    return summary, ranges

def derive_tcg_runtime_artifacts(workload,binary,binary_hash,symbols_text,disassembly_text):
    """Find ROI calls and ELF coverage without constructing blocks or a CFG."""
    from lp_pipeline.graphs.elf import parse_disassembly,control
    rows=parse_disassembly(disassembly_text);symbols=_parse_symbols(symbols_text)
    if not rows:raise ValueError('no executable instructions')
    calls={};previous=None
    for ins in rows:
        kind,target=control(ins,previous);previous=ins
        if kind=='call' and target is not None:calls.setdefault(target,[]).append(ins)
    hooks=[]
    for name in ['__parsec_roi_begin','__parsec_roi_end']:
        if name not in symbols:raise ValueError('missing ROI hook symbol: '+name)
        sites=calls.get(symbols[name][0],[])
        if len(sites)!=1:raise ValueError(f'expected one call to {name}, found {len(sites)}')
        hooks.append(sites[0])
    begin,end=hooks;return_pc=begin['pc']+begin['size']
    if return_pc not in {i['pc'] for i in rows}:raise ValueError('ROI begin return PC is not an instruction')
    return {'status':'PASS','workload':workload,'binary':str(Path(binary).resolve()),
        'binary_sha256':binary_hash,'harts':2,'app_begin':hex(min(i['pc'] for i in rows)),
        'app_end':hex(max(i['pc']+i['size'] for i in rows)),
        'roi_begin':hex(return_pc),'roi_begin_policy':'return PC after __parsec_roi_begin call',
        'roi_end':hex(end['pc']),'roi_end_policy':'call PC before __parsec_roi_end',
        'static_instruction_count':len(rows),'basic_block_count':None,
        'basic_block_source':'qemu-tcg-tb','bbv_source':'tcg-tb',
        'map_derivation':'ELF symbols and transfer decoding only; no static CFG or block table'},[]


def generate_workload(map_dir, source_dir, rules, output_dir, workload=None, *, discover_loopheads=True, bbv_source="static"):
    source_dir, output_dir = Path(source_dir), Path(output_dir)
    map_dir = Path(map_dir) if map_dir else None
    summary = json.loads((map_dir / "map-summary.json").read_text()) if map_dir else {}
    workload = workload or summary.get("workload") or source_dir.name
    binary = Path(summary["binary"]) if summary else (
        source_dir / "build/rv64/profiling/bin" / workload)
    if not binary.is_file():
        raise FileNotFoundError(f"profiling ELF not found: {binary}")
    binary_hash = sha256(binary)
    if summary.get("binary_sha256") and summary["binary_sha256"] != binary_hash:
        raise ValueError(f"ELF/map hash mismatch for {binary}")

    inputs_dir = output_dir / "static-inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    if map_dir:
        disassembly = (map_dir / "disassembly.txt").read_text()
        symbols = (map_dir / "symbols.nm").read_text()
    else:
        disassembly = subprocess.check_output(
            ["riscv64-linux-gnu-objdump", "-d", str(binary)], text=True)
        symbols = subprocess.check_output(
            ["riscv64-linux-gnu-nm", "-S", "-n", "--defined-only", str(binary)], text=True)
    source_disassembly = subprocess.check_output(
        ["riscv64-linux-gnu-objdump", "-dl", str(binary)], text=True)
    disassembly_path = inputs_dir / "disassembly.txt"
    symbols_path = inputs_dir / "symbols.nm"
    source_disassembly_path = inputs_dir / "source-disassembly.txt"
    disassembly_path.write_text(disassembly)
    symbols_path.write_text(symbols)
    source_disassembly_path.write_text(source_disassembly)

    # Historical headers and ranges are optional comparison inputs only.
    headers = None
    if summary:
        headers = {"binary_sha256": binary_hash,
                   "loop_headers": summary.get("loop_headers", [])}
    barriers = audit_barriers(binary, source_dir, output_dir / "barrier-audit")
    build_manifest_path = source_dir.parents[1] / "build-evidence" / workload / "manifest.json"
    build_evidence = None
    if build_manifest_path.exists():
        build_evidence = json.loads(build_manifest_path.read_text())
        if build_evidence["binary_sha256"] != binary_hash:
            raise ValueError("compiler evidence/final ELF hash mismatch")
        from lp_pipeline.source.barrier_returns import discover_barrier_returns
        barriers = discover_barrier_returns(disassembly, build_evidence['operations'], binary_hash)
        _write_json(output_dir / "operation-return-candidates.json", barriers)
        _write_json(output_dir / "compiler-evidence.json", build_evidence)
    runtime_summary, block_ranges = derive_runtime_artifacts(
        workload, binary, binary_hash, symbols, disassembly, bbv_source=bbv_source)
    _write_json(output_dir / "map-summary.json", runtime_summary)
    if bbv_source=="static":
        (output_dir / "static-blocks.tsv").write_text(
            "".join(f"0x{begin:x}\t0x{end:x}\t{count}\n"
                    for begin, end, count in block_ranges))
    marks = build_mark_map(binary=str(binary.resolve()), binary_sha256=binary_hash,
                           headers=headers, barriers=barriers,
                           disassembly=disassembly, discover_loopheads=discover_loopheads)
    legacy = _load_legacy_ranges(map_dir / "sync-ranges.tsv") if map_dir and (map_dir / "sync-ranges.tsv").exists() else []
    filters = build_static_filter_map(binary=str(binary.resolve()),
                                      binary_sha256=binary_hash, rules=rules,
                                      symbols_text=symbols,
                                      disassembly_text=disassembly,
                                      legacy_ranges=legacy,
                                      source_disassembly=source_disassembly,
                                      source_root=source_dir)
    if build_evidence:
        marks['unresolved'].extend({'kind': 'BARRIER_RETURN_UNRESOLVED', 'evidence': row}
                                   for row in barriers['unresolved'])
    _write_json(output_dir / "static-mark-map.json", marks)
    _write_json(output_dir / "static-filter-candidates.json", filters)
    _write_json(output_dir / "static-filter-map.json", filters)
    if build_evidence:
        op_ranges = {}
        for row in filters["candidates"]:
            if row["label"] == "SYNC_HELPER":
                key = (row["begin"], row["end"])
                names = row["evidence"].get("symbols", [])
                op_ranges[key] = 2 if any(n.startswith("__lp_sync_barrier_") for n in names) else 1
        (output_dir / "sync-operations.tsv").write_text("".join(
            f"{begin}\t{end}\t{kind}\n" for (begin,end),kind in sorted(op_ranges.items())))
    (output_dir / "static-filter-ranges.tsv").write_text(
        "".join(f"{begin}\t{end}\n" for begin, end in filters["proposed_filter_ranges"]))
    manifest = {
        "schema_version": 1,
        "workload": workload,
        "binary": str(binary.resolve()),
        "binary_sha256": binary_hash,
        "loophead_source": "elf-cfg-natural-loop" if discover_loopheads else "separate-discovery-stage",
        "runtime_map_source": "final-elf-derived-roi-and-basic-blocks",
        "runtime_map_summary": str((output_dir / "map-summary.json").resolve()),
        "runtime_static_blocks": str((output_dir / "static-blocks.tsv").resolve()) if bbv_source=="static" else None,
        "historical_map_used_for_loophead_generation": False,
        "optional_historical_map": str(map_dir.resolve()) if map_dir else None,
        "map_summary_sha256": sha256(map_dir / "map-summary.json") if map_dir else None,
        "symbols_sha256": sha256(symbols_path),
        "disassembly_sha256": sha256(disassembly_path),
        "symbols_path": str(symbols_path.resolve()),
        "disassembly_path": str(disassembly_path.resolve()),
        "legacy_sync_ranges_sha256": sha256(map_dir / "sync-ranges.tsv") if map_dir and (map_dir / "sync-ranges.tsv").exists() else None,
        "loop_headers_discovered_from_elf": sum(row["type"] == "LOOP_HEAD" for row in marks["candidates"]),
        "unresolved_cfg_count": sum(row.get("kind") == "CFG_INDIRECT_CONTROL_FLOW_UNRESOLVED" for row in marks["unresolved"]),
        "rules_sha256": hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest(),
        "operation_return_candidates": str((output_dir / "operation-return-candidates.json").resolve()) if build_evidence else None,
        "operation_return_candidates_sha256": sha256(output_dir / "operation-return-candidates.json") if build_evidence else None,
        "barrier_tail_return_candidate_count": sum(bool(row.get('tail_call_chain')) for row in barriers.get('markers', [])),
        "mark_candidate_count": len(marks["candidates"]),
        "mark_unresolved_count": len(marks["unresolved"]),
        "filter_candidate_count": len(filters["candidates"]),
        "proposed_filter_range_count": len(filters["proposed_filter_ranges"]),
        "filter_unresolved_count": len(filters["unresolved"]),
        "ai_review": "NOT_RUN",
        "dynamic_validation": "NOT_RUN",
    }
    _write_json(output_dir / "manifest.json", manifest)
    return manifest
