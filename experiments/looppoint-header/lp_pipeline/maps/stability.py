"""Repeatability screening and bounded stable-boundary selection.

The emitted statuses are empirical screening results, not proofs of task or
performance equivalence.
"""
from itertools import combinations
import math


def normalized_bbv_l1(a, b):
    """Return the L1 distance between normalized sparse BBVs, or None if empty."""
    total_a = sum(a.values())
    total_b = sum(b.values())
    if total_a <= 0 or total_b <= 0:
        return None
    keys = set(a) | set(b)
    return sum(abs(a.get(k, 0) / total_a - b.get(k, 0) / total_b) for k in keys)


def _run_tiles(run):
    tiles = {}
    for tile in run.get("tiles", []):
        index = tile.get("index")
        bbv = tile.get("bbv")
        if not isinstance(index, int) or not isinstance(bbv, dict):
            raise ValueError("each tile must contain an integer index and a BBV object")
        if index in tiles:
            raise ValueError(f"duplicate BBV tile index {index}")
        if any(type(v) is not int or v < 0 for v in bbv.values()):
            raise ValueError(f"tile {index} has invalid BBV counts")
        tiles[index] = bbv
    return tiles


def classify_candidate_tiles(runs, *, tile_work, region_length,
                             max_bbv_l1=0.05, max_error=0.01):
    """Classify compressed per-edge/per-tile discovery census records.

    Each event record contains one edge identity, a tile index, a total event
    count, and 64 fixed work-offset bins with count/first/last/center samples.
    No per-branch instruction event stream is needed in the report.
    """
    if len(runs) < 2:
        raise ValueError("at least two independent discovery runs are required")
    if type(tile_work) is not int or tile_work <= 0:
        raise ValueError("tile_work must be a positive integer")
    if type(region_length) is not int or region_length <= 0:
        raise ValueError("region_length must be a positive integer")
    if not 0 <= max_error < 1 or not 0 <= max_bbv_l1 <= 2:
        raise ValueError("invalid stability thresholds")

    tile_maps = []
    census_maps = []
    all_contexts = set()
    for run in runs:
        tile_map = _run_tiles(run)
        census_map = {}
        for record in run.get("events", []):
            if record.get("record_type") != "edge_tile":
                continue
            edge_id = record.get("edge_id")
            tile_index = record.get("tile_index")
            bins = record.get("bins")
            event_count = record.get("event_count")
            if not isinstance(edge_id, str) or type(tile_index) is not int or not isinstance(bins, list):
                raise ValueError("edge_tile record is malformed")
            if type(event_count) is not int or event_count < 0:
                raise ValueError("edge_tile event_count is invalid")
            context = (edge_id, tile_index)
            if context in census_map:
                raise ValueError(f"duplicate edge_tile census record: {context}")
            census_map[context] = (event_count, bins)
            all_contexts.add(context)
        tile_maps.append(tile_map)
        census_maps.append(census_map)

    max_offset_spread = max_error * region_length
    results = []
    for edge_id, tile_index in sorted(all_contexts):
        per_run = [census.get((edge_id, tile_index)) for census in census_maps]
        reasons = []
        counts = [entry[0] if entry is not None else 0 for entry in per_run]
        if not all(counts):
            reasons.append("candidate edge absent from one or more runs in this tile")
        if len(set(counts)) != 1:
            reasons.append("candidate edge event counts differ across runs")
        bbvs = [tiles.get(tile_index) for tiles in tile_maps]
        distances = []
        if any(bbv is None for bbv in bbvs):
            reasons.append("matching BBV tile missing from one or more runs")
        else:
            distances = [normalized_bbv_l1(a, b) for a, b in combinations(bbvs, 2)]
            if any(distance is None for distance in distances):
                reasons.append("one or more BBV tiles are empty")
            elif max(distances, default=0.0) > max_bbv_l1:
                reasons.append("pairwise normalized BBV L1 distance exceeds threshold")

        aligned_bins = []
        if len(set(counts)) == 1 and counts[0] > 0 and all(entry is not None for entry in per_run):
            bin_maps = []
            for _, bins in per_run:
                parsed = {}
                for item in bins:
                    if not isinstance(item, list) or len(item) != 8:
                        raise ValueError("edge_tile bin must have 8 fields")
                    bin_index, count, first_work, first_pc, last_work, last_pc, center_work, center_pc = item
                    if any(type(v) is not int or v < 0 for v in item):
                        raise ValueError("edge_tile bin contains invalid integer")
                    parsed[bin_index] = {
                        "count": count, "first_work": first_work, "first_pc": first_pc,
                        "last_work": last_work, "last_pc": last_pc,
                        "center_work": center_work, "center_pc": center_pc,
                    }
                bin_maps.append(parsed)
            common_bins = set(bin_maps[0])
            for parsed in bin_maps[1:]:
                common_bins &= set(parsed)
            all_bins = set().union(*(set(parsed) for parsed in bin_maps))
            if any(any(index not in parsed for index in all_bins) for parsed in bin_maps):
                reasons.append("candidate bin occupancy differs across runs")
            for bin_index in sorted(common_bins):
                bin_counts = [parsed[bin_index]["count"] for parsed in bin_maps]
                if len(set(bin_counts)) != 1:
                    reasons.append(f"candidate bin {bin_index} event counts differ across runs")
                offsets = [parsed[bin_index]["center_work"] for parsed in bin_maps]
                if max(offsets) - min(offsets) > max_offset_spread:
                    reasons.append(f"candidate bin {bin_index} center offset spread exceeds threshold")
                aligned_bins.append({
                    "bin": bin_index,
                    "event_counts": [parsed[bin_index]["count"] for parsed in bin_maps],
                    "center_offsets": offsets,
                    "center_pc_counts": [parsed[bin_index]["center_pc"] for parsed in bin_maps],
                    "first_offsets": [parsed[bin_index]["first_work"] for parsed in bin_maps],
                    "last_offsets": [parsed[bin_index]["last_work"] for parsed in bin_maps],
                })
        missing_evidence = (
            any(entry is None for entry in per_run)
            or any(bbv is None for bbv in bbvs)
            or (len(set(counts)) == 1 and counts[0] > 0 and not aligned_bins)
            or any("empty" in reason.lower() for reason in reasons)
        )
        contradictory_evidence = (
            (all(entry is not None for entry in per_run) and len(set(counts)) != 1)
            or any("distance exceeds" in reason.lower() for reason in reasons)
            or (all(entry is not None for entry in per_run) and
                any("event counts differ" in reason.lower() for reason in reasons))
            or (all(entry is not None for entry in per_run) and
                any("occupancy differs" in reason.lower() for reason in reasons))
            or any("offset spread exceeds" in reason.lower() for reason in reasons)
        )
        status = ("UNSTABLE" if contradictory_evidence else
                  "UNKNOWN" if missing_evidence else "STABLE_CANDIDATE")
        results.append({
            "edge_id": edge_id,
            "tile_index": tile_index,
            "status": status,
            "run_coverage": sum(entry is not None for entry in per_run),
            "event_counts": counts,
            "aligned_bins": aligned_bins,
            "max_center_offset_spread": max(
                (max(item["center_offsets"]) - min(item["center_offsets"]) for item in aligned_bins),
                default=None,
            ),
            "max_pairwise_bbv_l1": max((d for d in distances if d is not None), default=None),
            "reasons": reasons,
        })
    return results


def choose_boundary(candidates, *, start_work, region_length, max_error=0.01):
    """Choose a boundary in the symmetric +/- error window using frozen priority.

    Priority: verified global barrier completion, stable candidate backedge,
    then dynamically observed fallback. Ties within a tier go to the work
    position nearest the target, then event order, PC and target PC.
    """
    if type(start_work) is not int or start_work < 0:
        raise ValueError("start_work must be a non-negative integer")
    if type(region_length) is not int or region_length <= 0:
        raise ValueError("region_length must be a positive integer")
    if not 0 <= max_error < 1:
        raise ValueError("max_error must be in [0,1)")

    target = start_work + region_length
    low = math.ceil(start_work + region_length * (1.0 - max_error))
    high = math.floor(start_work + region_length * (1.0 + max_error))
    tiers = {
        "GLOBAL_BARRIER": 0,
        "TEAM_FORK_JOIN": 1,
        "STABLE_LOOPHEAD": 2,
        "STABLE_CANDIDATE": 2,  # compatibility with previous canonical-map format
        "UNKNOWN_LOOPHEAD": 3,
        "UNSTABLE_LOOPHEAD": 4,
        "UNVALIDATED_FALLBACK": 5,
    }
    eligible = []
    for candidate in candidates:
        work = candidate.get("work")
        source = candidate.get("source")
        if type(work) is not int or source not in tiers or not low <= work <= high:
            continue
        if source == "GLOBAL_BARRIER" and candidate.get("complete") is not True:
            continue
        eligible.append(candidate)
    if not eligible:
        return None
    chosen = min(
        eligible,
        key=lambda item: (
            tiers[item["source"]],
            abs(item["work"] - target),
            item.get("event_order", 2**63 - 1),
            item.get("pc", 0),
            item.get("target_pc", 0),
        ),
    )
    return {
        **chosen,
        "nominal_work": target,
        "window": [low, high],
        "actual_length": chosen["work"] - start_work,
        "error_percent": (chosen["work"] - target) * 100.0 / region_length,
    }


from lp_pipeline.maps.audit import audit_dynamic_maps

def audit_final_mark_profiles(filters, marks, profiles, final_filter_sha256):
    """Screen at least three independent complete executions under final filters.

    The original sparse census limitations remain explicit; UNKNOWN is never
    promoted merely because the same PC appears in all executions.
    """
    if len(profiles)<3 or any(not p.get('complete') for p in profiles):
        raise ValueError('three complete final-filter mark profiles required')
    if any(p.get('active_filter_map_sha256')!=final_filter_sha256 for p in profiles):
        raise ValueError('final-filter identity changed during mark verification')
    return audit_dynamic_maps(filters,marks,profiles,region_length=10000000,
                              max_marker_drift=.03,max_evidence_records=32)
