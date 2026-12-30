#!/usr/bin/env python3
"""Independently verify static/dynamic/final map artifacts and accounting."""
import argparse
import hashlib
import json
from pathlib import Path


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _verify_applied_profile(profile_dir, final_filter_path, binary_hash):
    profile_dir = Path(profile_dir)
    identity = json.loads((profile_dir / "identity.json").read_text())
    if identity.get("binary_sha256") != binary_hash:
        raise ValueError("final apply profile ELF hash mismatch")
    if identity.get("filter_mode") != "apply":
        raise ValueError("final apply profile did not enable filter ranges")
    if identity.get("filter_map_sha256") != sha(final_filter_path):
        raise ValueError("final apply profile used a different filter map")
    pc_rows = [json.loads(line) for line in
               (profile_dir / "profile/instruction-pcs.jsonl").read_text().splitlines()]
    regions = [json.loads(line) for line in
               (profile_dir / "profile/looppoint-regions.jsonl").read_text().splitlines()]
    pc_totals = {key: 0 for key in ("U", "S", "M", "UNKNOWN", "FILTERED", "KEPT")}
    for row in pc_rows:
        if row.get("type") != "pc":
            continue
        privilege = row.get("roi_privilege", {})
        if row.get("roi_observed") != sum(privilege.values()):
            raise ValueError("final apply PC privilege count mismatch")
        user = privilege.get("U", 0)
        filtered, kept = row.get("roi_pc_filtered", 0), row.get("roi_pc_kept", 0)
        if filtered + kept != user:
            raise ValueError(f"final apply FILTER/KEEP mismatch at {row['pc']}")
        for key in ("U", "S", "M", "UNKNOWN"):
            pc_totals[key] += privilege.get(key, 0)
        pc_totals["FILTERED"] += filtered
        pc_totals["KEPT"] += kept
    region_count = 0
    footer = []
    for row in regions:
        if row.get("type") == "complete":
            footer.append(row)
            continue
        if row.get("type") != "region":
            continue
        region_count += 1
        d = row.get("instruction_distribution", {})
        categories = ("M/S_APP", "M/S_OUTSIDE_APP", "U_SYNC", "U_KEEP_UNCLASSIFIED",
                      "U_OUTSIDE_APP", "PRIVILEGE_UNKNOWN_APP",
                      "PRIVILEGE_UNKNOWN_OUTSIDE_APP")
        if any(type(d.get(key)) is not int for key in categories):
            raise ValueError("final apply profile misses instruction category")
        if sum(d[key] for key in categories) != d.get("TOTAL_GUEST_CALLBACKS"):
            raise ValueError("final apply guest categories do not reconcile")
        if d.get("APP_RAW") != sum(row.get("raw_work", [])):
            raise ValueError("final apply app raw count mismatch")
        if d.get("APP_EFFECTIVE") != sum(row.get("work", [])):
            raise ValueError("final apply effective count mismatch")
        if d.get("U_KEEP_UNCLASSIFIED") != d.get("APP_EFFECTIVE"):
            raise ValueError("final apply U KEEP count mismatch")
    if len(footer) != 1 or footer[0].get("roi_end_seen") is not True:
        raise ValueError("final apply profile did not complete ROI")
    if pc_totals["FILTERED"] + pc_totals["KEPT"] != pc_totals["U"]:
        raise ValueError("final apply aggregate FILTER/KEEP mismatch")
    return {"profile": str(profile_dir), "regions": region_count,
            "pc_totals": pc_totals}


def verify_map_outputs(static_dir, dynamic_dir, final_dir, apply_profile=None):
    static_dir, dynamic_dir, final_dir = map(Path, (static_dir, dynamic_dir, final_dir))
    static_filter = json.loads((static_dir / "static-filter-candidates.json").read_text())
    static_marks = json.loads((static_dir / "static-mark-map.json").read_text())
    static_manifest = json.loads((static_dir / "manifest.json").read_text())
    dynamic_audit = json.loads((dynamic_dir / "dynamic-audit.json").read_text())
    final_manifest = json.loads((final_dir / "manifest.json").read_text())
    evidence = json.loads((final_dir / "filter-evidence.json").read_text())
    unresolved = json.loads((final_dir / "filter-unresolved.json").read_text())
    mark_map = json.loads((final_dir / "mark-map.json").read_text())

    expected_hash = static_filter["binary_sha256"]
    for name, data in (("static marks", static_marks), ("static manifest", static_manifest),
                       ("dynamic audit", dynamic_audit), ("final manifest", final_manifest),
                       ("filter evidence", evidence), ("unresolved", unresolved),
                       ("mark map", mark_map)):
        if data.get("binary_sha256") != expected_hash:
            raise ValueError(f"{name} ELF hash mismatch")
    if final_manifest.get("status") != "FINAL_MAP_GENERATED":
        raise ValueError("final manifest is not generated")
    if dynamic_audit.get("filter_mode") == "audit_unfiltered":
        expected_candidate_hash = static_filter.get("candidate_map_sha256")
        if dynamic_audit.get("candidate_filter_map_sha256") != expected_candidate_hash:
            raise ValueError("unfiltered dynamic audit candidate map hash mismatch")
        if final_manifest.get("candidate_filter_map_sha256") != expected_candidate_hash:
            raise ValueError("final manifest candidate filter map hash mismatch")
    elif final_manifest.get("active_filter_map_sha256") != static_filter.get("candidate_map_sha256"):
        raise ValueError("dynamic audit did not use the static candidate filter map")

    ranges = []
    for line_no, line in enumerate((final_dir / "filter-ranges.tsv").read_text().splitlines(), 1):
        fields = line.split()
        if len(fields) != 2:
            raise ValueError(f"invalid final range at line {line_no}")
        begin, end = (int(field, 16) for field in fields)
        if end <= begin or (ranges and begin <= ranges[-1][1]):
            raise ValueError("final filter ranges are invalid, overlapping, or unsorted")
        ranges.append((begin, end))
    if sha(final_dir / "filter-ranges.tsv") != final_manifest.get("filter_map_sha256"):
        raise ValueError("final filter map hash mismatch")

    evidence_rows = evidence.get("decisions", [])
    filtered_rows = [row for row in evidence_rows if row.get("decision") == "FILTER"]
    for row in filtered_rows:
        if row.get("semantic_status") != "RULE_CONFIRMED_SYNC":
            raise ValueError("non-confirmed static candidate entered FILTER map")
        if row.get("dynamic_status") not in {"DYNAMIC_COVERED_NO_CONFLICT_OBSERVED",
                                               "DYNAMIC_COVERED_CONTEXT_UNOBSERVED",
                                               "DYNAMIC_CANDIDATE_OBSERVED_UNFILTERED",
                                               "DYNAMIC_VALIDATED"}:
            raise ValueError("FILTER candidate lacks required dynamic coverage")
    for begin, end in ranges:
        covered = begin
        for row in sorted(filtered_rows, key=lambda item: int(item["begin"], 16)):
            lo, hi = int(row["begin"], 16), int(row["end"], 16)
            if hi <= covered or lo > covered:
                continue
            covered = max(covered, hi)
            if covered >= end:
                break
        if covered < end:
            raise ValueError(f"final FILTER range {begin:#x}-{end:#x} has no evidence")
    if { (r["begin"], r["end"]) for r in filtered_rows } == set():
        if ranges:
            raise ValueError("final ranges exist without FILTER decisions")

    profile_paths = []
    for run_dir in sorted(dynamic_dir.glob("rep-*/profile")):
        profile_paths.append(run_dir)
    if not profile_paths:
        raise ValueError("no dynamic profile directories found")
    region_total = 0
    per_pc_total = {key: 0 for key in ("U", "S", "M", "UNKNOWN", "FILTERED", "KEPT")}
    for profile in profile_paths:
        pc_rows = [json.loads(line) for line in (profile / "instruction-pcs.jsonl").read_text().splitlines()]
        pc_complete = [row for row in pc_rows if row.get("type") == "complete"]
        if len(pc_complete) != 1 or not pc_complete[0].get("roi_end_seen"):
            raise ValueError(f"incomplete per-PC profile: {profile}")
        for row in pc_rows:
            if row.get("type") != "pc":
                continue
            privilege = row.get("roi_privilege", {})
            if row["roi_observed"] != sum(privilege.values()):
                raise ValueError(f"PC privilege accounting mismatch in {profile}")
            user = privilege.get("U", 0)
            filtered, kept = row.get("roi_pc_filtered", 0), row.get("roi_pc_kept", 0)
            if filtered + kept != user:
                raise ValueError(f"PC FILTER/KEEP accounting mismatch at {row['pc']}")
            for key in ("U", "S", "M", "UNKNOWN"):
                per_pc_total[key] += privilege.get(key, 0)
            per_pc_total["FILTERED"] += filtered
            per_pc_total["KEPT"] += kept

        lines = (profile / "looppoint-regions.jsonl").read_text().splitlines()
        for line in lines:
            row = json.loads(line)
            if row.get("type") != "region":
                continue
            region_total += 1
            distribution = row.get("instruction_distribution", {})
            names = ("M/S_APP", "M/S_OUTSIDE_APP", "U_SYNC", "U_KEEP_UNCLASSIFIED",
                     "U_OUTSIDE_APP", "PRIVILEGE_UNKNOWN_APP",
                     "PRIVILEGE_UNKNOWN_OUTSIDE_APP")
            if any(type(distribution.get(name)) is not int for name in names):
                raise ValueError(f"missing region category in {profile}")
            if sum(distribution[name] for name in names) != distribution["TOTAL_GUEST_CALLBACKS"]:
                raise ValueError(f"region categories do not reconcile with guest callbacks in {profile}")
            if distribution["APP_RAW"] != sum(row["raw_work"]):
                raise ValueError(f"region app raw does not reconcile in {profile}")
            if distribution["U_KEEP_UNCLASSIFIED"] != sum(row["work"]):
                raise ValueError(f"region KEEP count does not reconcile with work in {profile}")

    if per_pc_total["FILTERED"] + per_pc_total["KEPT"] != per_pc_total["U"]:
        raise ValueError("aggregate U FILTER/KEEP does not reconcile")
    if dynamic_audit.get("new_mark_candidates") is None or dynamic_audit.get("new_sync_candidates") is None:
        raise ValueError("dynamic map audit omits map-external candidate reports")
    if unresolved.get("items") is None:
        raise ValueError("unresolved report missing items")
    if any(row.get("status") not in {"STABLE", "UNSTABLE", "UNKNOWN"}
           for row in mark_map.get("sites", [])):
        raise ValueError("invalid final mark status")
    apply_report = (_verify_applied_profile(apply_profile, final_dir / "filter-ranges.tsv", expected_hash)
                    if apply_profile else None)
    return {"status": "PASS", "workload": static_manifest["workload"],
            "binary_sha256": expected_hash, "dynamic_runs": len(profile_paths),
            "region_records": region_total, "final_filter_ranges": len(ranges),
            "filter_decisions": len(evidence_rows),
            "unresolved_filter_items": len(unresolved["items"]),
            "per_pc_totals": per_pc_total,
            "final_apply_profile": apply_report,
            "ai_review_is_downstream_only": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--static-dir", type=Path, required=True)
    parser.add_argument("--dynamic-dir", type=Path, required=True)
    parser.add_argument("--final-dir", type=Path, required=True)
    parser.add_argument("--apply-profile", type=Path,
                        help="optional final-filter application profile directory")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = verify_map_outputs(args.static_dir, args.dynamic_dir, args.final_dir,
                                args.apply_profile)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
