#!/usr/bin/env python3
"""Build deterministic, read-only inputs for canonical boundary selection."""
import json
from pathlib import Path

STATUS_PRIORITY = {
    "STABLE": "STABLE_LOOPHEAD",
    "UNKNOWN": "UNKNOWN_LOOPHEAD",
    "UNSTABLE": "UNSTABLE_LOOPHEAD",
}


def _pc(value):
    return int(value, 16) if isinstance(value, str) else int(value)


def build_boundary_inputs(static_marks, dynamic_audit, profiles):
    hashes = {static_marks.get("binary_sha256"), dynamic_audit.get("binary_sha256")}
    hashes.update(row.get("binary_sha256") for row in profiles)
    if None in hashes or len(hashes) != 1:
        raise ValueError("ELF hash mismatch or missing hash")

    audited = {}
    for row in dynamic_audit.get("mark_audit", []):
        audited[(row["pc"], row["trigger"])] = row

    site_status = {}
    selected_team = []
    skipped_team = []
    barriers = []
    for row in static_marks.get("candidates", []):
        typ, pc, trigger = row["type"], row["pc"], row["trigger"]
        observed = audited.get((pc, trigger))
        status = observed.get("status", "UNKNOWN") if observed else "UNKNOWN"
        if typ == "LOOP_HEAD":
            prior = site_status.get(pc)
            rank = {"STABLE": 0, "UNKNOWN": 1, "UNSTABLE": 2}
            if prior is None or rank[status] > rank[prior]:
                site_status[pc] = status
        elif typ in {"TEAM_FORK_BEGIN", "TEAM_FORK_READY", "TEAM_JOIN_COMPLETE"}:
            if status == "STABLE" and observed.get("semantic_event_validated") is True:
                selected_team.append({"pc": pc, "type": typ, "trigger": trigger,
                                      "status": status, "priority": "TEAM_FORK_JOIN"})
            else:
                skipped_team.append({"pc": pc, "type": typ, "trigger": trigger,
                                     "status": status,
                                     "reason": "team anchor is not dynamically stable"})
        elif typ == "BARRIER_COMPLETE":
            if status == "STABLE":
                barriers.append(pc)
    edge_contexts = {}
    for profile in profiles:
        for row in profile.get("observed_edges", []):
            branch, target, tile = row["branch_pc"], row["target_pc"], row["tile_index"]
            edge = f"{branch}->{target}:{tile}"
            status = site_status.get(target)
            priority = STATUS_PRIORITY.get(status, "UNVALIDATED_FALLBACK")
            previous = edge_contexts.get(edge)
            rank = {"STABLE_LOOPHEAD": 0, "UNKNOWN_LOOPHEAD": 1,
                    "UNSTABLE_LOOPHEAD": 2, "UNVALIDATED_FALLBACK": 3}
            if previous is None or rank[priority] > rank[previous["priority"]]:
                edge_contexts[edge] = {"edge": edge, "priority": priority, "pc": target}
    return {
        "schema_version": 1,
        "binary_sha256": next(iter(hashes)),
        "barrier_pcs": sorted(set(barriers), key=_pc),
        "loop_header_pcs": sorted({r["pc"] for r in static_marks.get("candidates",[]) if r["type"]=="LOOP_HEAD"}, key=_pc),
        "team_markers": sorted(selected_team, key=lambda x: (_pc(x["pc"]), x["type"])),
        "skipped_team_marks": sorted(skipped_team, key=lambda x: (_pc(x["pc"]), x["type"])),
        "loop_contexts": [edge_contexts[k] for k in sorted(edge_contexts)],
        "selection_priority": ["GLOBAL_BARRIER", "TEAM_FORK_JOIN", "STABLE_LOOPHEAD",
                               "UNKNOWN_LOOPHEAD", "UNSTABLE_LOOPHEAD",
                               "UNVALIDATED_FALLBACK"],
    }


def write_boundary_inputs(result, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=False)
    (output_dir / "boundary-map.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    (output_dir / "eligible-loop-headers.tsv").write_text("".join(pc+"\n" for pc in result["loop_header_pcs"]))
    (output_dir / "stable-map.tsv").write_text("".join(
        f"{row['edge']}\t{row['priority']}\n" for row in result["loop_contexts"]))
    (output_dir / "barrier-markers.txt").write_text("".join(
        f"{pc}\n" for pc in result["barrier_pcs"]))
    (output_dir / "audit-markers.tsv").write_text("".join(
        f"{row['pc']}\t{row['type']}\t{row['trigger']}\t{row['status']}\n"
        for row in result["team_markers"]))
    (output_dir / "skipped-team-marks.json").write_text(json.dumps(
        result["skipped_team_marks"], indent=2, sort_keys=True) + "\n")
    return output_dir
