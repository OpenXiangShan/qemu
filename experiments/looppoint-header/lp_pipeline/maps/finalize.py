#!/usr/bin/env python3
"""Deterministically finalize binary FILTER/KEEP PC maps.

AI review data is intentionally not an input to this module.
"""
import hashlib
import json
from pathlib import Path

from lp_pipeline.maps.audit import _pc


def _merge_filter_ranges(ranges):
    ordered = sorted(set((begin, end) for begin, end in ranges))
    merged = []
    for begin, end in ordered:
        if end <= begin:
            raise ValueError("invalid FILTER range")
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((begin, end))
    return [[f"0x{begin:x}", f"0x{end:x}"] for begin, end in merged]


def finalize_maps(static_filter, dynamic_audit, static_marks, manifest):
    hashes = {static_filter.get("binary_sha256"), dynamic_audit.get("binary_sha256"),
              static_marks.get("binary_sha256"), manifest.get("binary_sha256")}
    if None in hashes or len(hashes) != 1:
        raise ValueError("ELF hash mismatch or missing hash")
    binary_hash = hashes.pop()
    if dynamic_audit.get("filter_mode", "apply") == "audit_unfiltered":
        if dynamic_audit.get("candidate_filter_map_sha256") not in (
                None, static_filter.get("candidate_map_sha256")):
            raise ValueError("unfiltered audit used an unexpected candidate filter map")
    elif dynamic_audit.get("active_filter_map_sha256") not in (
            None, static_filter.get("candidate_map_sha256")):
        raise ValueError("dynamic audit used an unexpected filter map")
    dynamic_by_range = {(row["begin"], row["end"]): row
                        for row in dynamic_audit.get("filter_audit", [])}
    filter_ranges = []
    decisions = {}
    evidence = []
    unresolved = []
    seen = {}
    for candidate in static_filter.get("candidates", []):
        begin, end = _pc(candidate["begin"]), _pc(candidate["end"])
        key = (f"0x{begin:x}", f"0x{end:x}")
        if key in seen:
            previous = seen[key]
            rank = {"LEGACY_UNVERIFIED": 0, "UNKNOWN": 0, "MIXED": 0,
                    "RULE_CONFIRMED_SYNC": 1}
            old_rank = rank.get(previous.get("semantic_status"), 0)
            new_rank = rank.get(candidate.get("semantic_status"), 0)
            if old_rank == new_rank and previous.get("semantic_status") != candidate.get("semantic_status"):
                raise ValueError(f"conflicting static filter candidates: {key}")
            if new_rank <= old_rank:
                continue
        seen[key] = candidate
        dynamic = dynamic_by_range.get(key, {})
        semantic = candidate.get("semantic_status")
        dynamic_status = dynamic.get("status", "NOT_OBSERVED")
        include = (semantic == "RULE_CONFIRMED_SYNC"
                   and dynamic_status in {"DYNAMIC_COVERED_NO_CONFLICT_OBSERVED",
                                          "DYNAMIC_COVERED_CONTEXT_UNOBSERVED",
                                          "DYNAMIC_CANDIDATE_OBSERVED_UNFILTERED",
                                          "DYNAMIC_VALIDATED"})
        decision = "FILTER" if include else "KEEP"
        decisions[f"{key[0]}-{key[1]}"] = decision
        row = {"begin": key[0], "end": key[1], "label": candidate.get("label"),
               "semantic_status": semantic, "dynamic_status": dynamic_status,
               "decision": decision, "static_evidence": candidate.get("evidence", {}),
               "dynamic_evidence": dynamic}
        evidence.append(row)
        if include:
            filter_ranges.append((begin, end))
        else:
            unresolved.append({"begin": key[0], "end": key[1],
                               "reason": dynamic_status if dynamic_status != "NOT_OBSERVED" else semantic,
                               "decision": "KEEP"})

    final_ranges = _merge_filter_ranges(filter_ranges)
    mark_audit = dynamic_audit.get("mark_audit", [])
    mark_map = {"schema_version": 1, "binary_sha256": binary_hash,
                "filter_policy_version": static_filter.get("policy_version"),
                "sites": mark_audit,
                "static_candidates_without_dynamic_events": [
                    row for row in static_marks.get("candidates", [])
                    if not any(mark.get("pc") == row.get("pc") for mark in mark_audit)]}
    filter_map_text = "".join(f"{begin}\t{end}\n" for begin, end in final_ranges)
    return {
        "schema_version": 1,
        "binary_sha256": binary_hash,
        "filter_ranges": final_ranges,
        "filter_map_text": filter_map_text,
        "decisions": decisions,
        "evidence": evidence,
        "unresolved": unresolved,
        "mark_map": mark_map,
        "filter_map_sha256": hashlib.sha256(filter_map_text.encode()).hexdigest(),
        "candidate_filter_map_sha256": static_filter.get("candidate_map_sha256"),
        "active_filter_map_sha256": dynamic_audit.get("active_filter_map_sha256"),
        "ai_review_consumed": False,
    }


def write_outputs(result, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "filter-ranges.tsv").write_text(result["filter_map_text"])
    (output_dir / "mark-map.json").write_text(json.dumps(result["mark_map"], indent=2, sort_keys=True) + "\n")
    (output_dir / "filter-evidence.json").write_text(json.dumps({
        "schema_version": result["schema_version"], "binary_sha256": result["binary_sha256"],
        "filter_map_sha256": result["filter_map_sha256"],
        "decisions": result["evidence"]}, indent=2, sort_keys=True) + "\n")
    (output_dir / "filter-unresolved.json").write_text(json.dumps({
        "schema_version": result["schema_version"], "binary_sha256": result["binary_sha256"],
        "items": result["unresolved"]}, indent=2, sort_keys=True) + "\n")
    (output_dir / "manifest.json").write_text(json.dumps({
        "schema_version": result["schema_version"],
        "status": "FINAL_MAP_GENERATED",
        "binary_sha256": result["binary_sha256"],
        "filter_map_sha256": result["filter_map_sha256"],
        "filter_range_count": len(result["filter_ranges"]),
        "decision_count": len(result["decisions"]),
        "candidate_filter_map_sha256": result.get("candidate_filter_map_sha256"),
        "active_filter_map_sha256": result.get("active_filter_map_sha256"),
        "ai_review_consumed": False,
    }, indent=2, sort_keys=True) + "\n")
    return output_dir
