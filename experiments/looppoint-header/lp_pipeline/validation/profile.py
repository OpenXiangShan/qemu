#!/usr/bin/env python3
"""Normalize QEMU plugin sidecars into the dynamic map-audit schema."""
import json
from pathlib import Path
from lp_pipeline.files import sha as sha256


def _read_jsonl(path):
    rows = []
    with Path(path).open() as stream:
        for line_no, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSONL {path}:{line_no}: {exc}") from exc
    return rows


def summarize_profile(*, run_id, binary, pc_audit, regions, loops, barriers,
                      tile_work, active_filter_map=None, static_mark_events=None,
                      filter_mode="apply", candidate_filter_map_sha256=None):
    if type(tile_work) is not int or tile_work <= 0:
        raise ValueError("tile_work must be a positive integer")
    binary = Path(binary)
    pc_rows = _read_jsonl(pc_audit)
    pc_complete = [row for row in pc_rows if row.get("type") == "complete"]
    if len(pc_complete) != 1:
        raise ValueError("instruction-pcs.jsonl must contain exactly one complete record")
    pc_footer = pc_complete[0]
    if pc_footer.get("event_semantics") != "instruction_callback_dispatch_pre_execution":
        raise ValueError("unknown PC audit event semantics")
    pc_rows = [row for row in pc_rows if row.get("type") == "pc"]
    pc_counts = []
    for row in pc_rows:
        if row.get("roi_observed", 0) != sum(row.get("roi_privilege", {}).values()):
            raise ValueError(f"privilege accounting mismatch at {row.get('pc')}")
        if row.get("roi_pc_filtered", 0) + row.get("roi_pc_kept", 0) > row.get("roi_privilege", {}).get("U", 0):
            raise ValueError(f"U FILTER/KEEP accounting overflow at {row.get('pc')}")
        pc_counts.append({
            "pc": row["pc"],
            "executions": row["roi_observed"],
            "privilege": row["roi_privilege"],
            "roi_pc_filtered": row.get("roi_pc_filtered", 0),
            "roi_pc_kept": row.get("roi_pc_kept", 0),
            **({"sync_context": row["sync_context"],
                "sync_context_observed": row.get("sync_context_observed", False)}
               if "sync_context" in row else {}),
        })

    region_rows = _read_jsonl(regions)
    footer = [row for row in region_rows if row.get("type") == "complete"]
    if len(footer) != 1:
        raise ValueError("regions JSONL must contain exactly one complete record")
    complete = footer[0]
    if complete.get("roi_end_seen") is not True:
        raise ValueError("profile did not complete ROI")
    if pc_footer.get("roi_end_seen") is not True:
        raise ValueError("PC audit did not observe ROI end")
    region_data = [row for row in region_rows if row.get("type") == "region"]
    region_categories = []
    for row in region_data:
        distribution = row.get("instruction_distribution")
        if not isinstance(distribution, dict):
            raise ValueError(f"region {row.get('index')} has no instruction distribution")
        required = ["M/S_APP", "M/S_OUTSIDE_APP", "U_SYNC", "U_KEEP_UNCLASSIFIED",
                    "U_OUTSIDE_APP", "PRIVILEGE_UNKNOWN_APP",
                    "PRIVILEGE_UNKNOWN_OUTSIDE_APP", "TOTAL_GUEST_CALLBACKS",
                    "APP_RAW", "APP_EFFECTIVE"]
        if any(type(distribution.get(key)) is not int or distribution[key] < 0 for key in required):
            raise ValueError(f"region {row.get('index')} has invalid instruction categories")
        total_categories = sum(distribution[key] for key in required[:7])
        total_raw = sum(row.get("raw_work", []))
        total_effective = sum(row.get("work", []))
        if total_categories != distribution["TOTAL_GUEST_CALLBACKS"]:
            raise ValueError(f"region {row.get('index')} guest category/callback mismatch")
        if distribution["APP_RAW"] != total_raw:
            raise ValueError(f"region {row.get('index')} app raw/category mismatch")
        if distribution["APP_EFFECTIVE"] != total_effective or distribution["U_KEEP_UNCLASSIFIED"] != total_effective:
            raise ValueError(f"region {row.get('index')} KEEP/effective accounting mismatch")
        region_categories.append({"index": row["index"], **distribution,
                                  "raw_total": total_raw,
                                  "effective_total": total_effective})

    barrier_rows = _read_jsonl(barriers)
    anchors = sorted((row.get("global_work"), row.get("barrier_pc"), row.get("generation"))
                     for row in barrier_rows
                     if type(row.get("global_work")) is int and
                     type(row.get("generation")) is int)

    loop_rows = _read_jsonl(loops)
    observed_edges = []
    event_by_marker = {}
    for edge in loop_rows:
        if edge.get("record_type") != "edge_tile":
            continue
        branch_pc = edge["branch_pc"]
        target_pc = edge["target_pc"]
        tile_index = edge["tile_index"]
        header_counts = {row[0]: row[1:] for row in edge.get("header_counts", [])}
        observed_edges.append({"branch_pc": branch_pc, "target_pc": target_pc,
                               "tile_index": tile_index,
                               "event_count": edge.get("event_count", 0)})
        for item in edge.get("bins", []):
            if not isinstance(item, list) or len(item) != 8:
                raise ValueError("edge census bins must use the 8-field schema")
            bin_index, _, first_work, first_branch_count, last_work, last_branch_count, center_work, center_branch_count = item
            counts = header_counts.get(bin_index)
            if not counts or len(counts) != 3:
                continue
            first_count, center_count, last_count = counts
            samples = ((first_count, first_work), (center_count, center_work),
                       (last_count, last_work))
            for count, offset in samples:
                if type(count) is not int or count <= 0:
                    continue
                work = tile_index * tile_work + offset
                preceding = [anchor for anchor in anchors if anchor[0] <= work]
                context = None
                if preceding:
                    _, barrier_pc, generation = preceding[-1]
                    context = f"barrier:{barrier_pc}:generation:{generation}"
                else:
                    context = "roi-start"
                event_by_marker[(target_pc, str(count))] = {
                    "pc": target_pc, "count": count, "trigger": "before_instruction",
                    "work": work, "context": context,
                    "source": "dynamic-edge-census-header-count",
                    "source_branch_pc": branch_pc,
                    "source_branch_count": first_branch_count if count == first_count else
                    last_branch_count if count == last_count else center_branch_count,
                }
    for barrier in barrier_rows:
        pc = barrier.get("barrier_pc")
        generation = barrier.get("generation")
        work = barrier.get("global_work")
        if not isinstance(pc, str) or type(generation) is not int or type(work) is not int:
            continue
        event_by_marker[(pc, str(generation), "after_all_harts_observe_generation")] = {
            "pc": pc, "count": generation,
            "trigger": "after_all_harts_observe_generation",
            "work": work, "context": f"barrier-site:{pc}",
            "source": "all-hart-barrier-generation-observer",
        }
    if static_mark_events:
        for event in _read_jsonl(static_mark_events):
            if event.get("type") != "mark":
                continue
            event_by_marker[(event["pc"], str(event["count"]), event["trigger"])] = {
                "pc": event["pc"], "count": int(event["count"]),
                "trigger": event["trigger"], "work": event["work"],
                "context": event.get("context") or "roi-start",
                "hart": event.get("hart"),
                "site_type": event.get("site_type"),
                "source": "exact-static-site-instruction-callback",
            }
    return {
        "schema_version": 1,
        "run_id": run_id,
        "binary": str(binary.resolve()),
        "binary_sha256": sha256(binary),
        "active_filter_map": str(Path(active_filter_map).resolve()) if active_filter_map else None,
        "active_filter_map_sha256": sha256(active_filter_map) if active_filter_map else None,
        "filter_mode": filter_mode,
        "candidate_filter_map_sha256": candidate_filter_map_sha256,
        "complete": complete.get("roi_end_seen") is True,
        "event_semantics": "QEMU instruction callback dispatch; PC counters use plugin's pre-instruction occurrence convention",
        "mark_event_coverage": "compressed_first_center_last_per_edge_tile",
        "instruction_pc_audit": {
            "path": str(Path(pc_audit).resolve()), "sha256": sha256(pc_audit),
            "event_semantics": pc_footer["event_semantics"],
            "complete": pc_footer.get("roi_end_seen") is True,
            "unique_pc": pc_footer.get("unique_pc"),
        },
        "pc_counts": pc_counts,
        "region_instruction_distribution": region_categories,
        "observed_edges": observed_edges,
        "mark_events": sorted(event_by_marker.values(),
                               key=lambda row: (int(row["pc"], 16), row["count"])),
        "barrier_events": barrier_rows,
    }
