#!/usr/bin/env python3
"""Compare static mark/filter candidates with hash-bound dynamic evidence."""


def _pc(value):
    return int(value, 16) if isinstance(value, str) else int(value)


def _in_ranges(pc, ranges):
    return any(_pc(row["begin"]) <= pc < _pc(row["end"]) for row in ranges)


def _validate_ranges(static_filter):
    result = []
    for row in static_filter.get("candidates", []):
        begin, end = _pc(row["begin"]), _pc(row["end"])
        if end <= begin:
            raise ValueError("invalid static filter range")
        result.append({**row, "begin_int": begin, "end_int": end})
    return result


def _fixed_mark_id(row):
    return (row["pc"], str(row["count"]), row["trigger"])


def audit_dynamic_maps(static_filter, static_marks, profiles, *,
                       region_length=None, max_marker_drift=0.01, max_evidence_records=None):
    if not profiles:
        raise ValueError("at least one dynamic profile is required")
    hashes = {static_filter.get("binary_sha256"), static_marks.get("binary_sha256")}
    hashes.update(profile.get("binary_sha256") for profile in profiles)
    if None in hashes or len(hashes) != 1:
        raise ValueError("ELF identity hash mismatch or missing hash")
    if len({profile.get("run_id") for profile in profiles}) != len(profiles):
        raise ValueError("duplicate dynamic run_id")
    active_filter_hashes = {profile.get("active_filter_map_sha256") for profile in profiles}
    if len(active_filter_hashes) > 1:
        raise ValueError("active filter-map hash differs across dynamic runs")
    filter_modes = {profile.get("filter_mode", "apply") for profile in profiles}
    if len(filter_modes) != 1:
        raise ValueError("filter mode differs across dynamic runs")
    filter_mode = filter_modes.pop()
    candidate_hashes = {profile.get("candidate_filter_map_sha256") for profile in profiles
                        if profile.get("candidate_filter_map_sha256") is not None}
    if len(candidate_hashes) > 1:
        raise ValueError("candidate filter-map hash differs across dynamic runs")
    if not 0 <= max_marker_drift < 1:
        raise ValueError("max_marker_drift must be in [0,1)")
    binary_hash = hashes.pop()
    static_candidates = _validate_ranges(static_filter)

    per_pc = {}
    marks_by_run = {}
    for profile in profiles:
        counts = {}
        for row in profile.get("pc_counts", []):
            pc = _pc(row["pc"])
            item = counts.setdefault(pc, {"executions": 0, "sync_context": 0,
                                          "compute_context": 0, "privilege": {}})
            for field in ("executions", "sync_context", "compute_context"):
                value = row.get(field, 0)
                if type(value) is not int or value < 0:
                    raise ValueError(f"invalid {field} for PC {row['pc']}")
                item[field] += value
            roi_privilege = row.get("roi_privilege", row.get("privilege", {}))
            if not isinstance(roi_privilege, dict):
                raise ValueError("privilege counts must be an object")
            user_roi = roi_privilege.get("U", 0)
            if type(user_roi) is not int or user_roi < 0:
                raise ValueError("invalid ROI user privilege count")
            item["user_roi"] = item.get("user_roi", 0) + user_roi
            item["pc_filtered"] = item.get("pc_filtered", 0) + row.get("roi_pc_filtered", 0)
            item["pc_kept"] = item.get("pc_kept", 0) + row.get("roi_pc_kept", 0)
            item["compute_context_observed"] = item.get("compute_context_observed", True) and "compute_context" in row
            for privilege, value in row.get("privilege", {}).items():
                if type(value) is not int or value < 0:
                    raise ValueError("invalid privilege count")
                item["privilege"][privilege] = item["privilege"].get(privilege, 0) + value
            global_item = per_pc.setdefault(pc, {"executions": 0, "sync_context": 0,
                                                   "compute_context": 0, "privilege": {}})
            for field in ("executions", "sync_context", "compute_context"):
                global_item[field] += item[field]
            for field in ("user_roi", "pc_filtered", "pc_kept"):
                global_item[field] = global_item.get(field, 0) + item.get(field, 0)
            global_item["compute_context_observed"] = (
                global_item.get("compute_context_observed", True)
                and item.get("compute_context_observed", False))
            for privilege, value in item["privilege"].items():
                global_item["privilege"][privilege] = global_item["privilege"].get(privilege, 0) + value
        indexed_marks = {}
        for row in profile.get("mark_events", []):
            key = (row["pc"], row["trigger"])
            indexed_marks.setdefault(key, {})[str(row["count"])] = row
        marks_by_run[profile["run_id"]] = indexed_marks

    filter_audit = []
    for candidate in static_candidates:
        evidence_rows = []
        executions = sync = compute = user_roi = pc_filtered = pc_kept = 0
        compute_context_observed = True
        for pc, data in per_pc.items():
            if candidate["begin_int"] <= pc < candidate["end_int"]:
                executions += data["executions"]
                sync += data["sync_context"]
                compute += data["compute_context"]
                user_roi += data.get("user_roi", 0)
                pc_filtered += data.get("pc_filtered", 0)
                pc_kept += data.get("pc_kept", 0)
                compute_context_observed &= data.get("compute_context_observed", False)
                evidence_rows.append({"pc": f"0x{pc:x}", **data})
        if candidate["semantic_status"] in {"LEGACY_UNVERIFIED", "UNKNOWN", "MIXED"}:
            status = "STATIC_ONLY_NOT_COVERED" if executions == 0 else "UNVERIFIED_STATIC_CANDIDATE"
        elif compute > 0:
            status = "COMPUTE_CONFLICT"
        elif executions > 0 and (sync > 0 or user_roi > 0):
            if filter_mode == "audit_unfiltered":
                if user_roi != executions:
                    status = "DYNAMIC_COVERAGE_PARTIAL"
                else:
                    status = "DYNAMIC_CANDIDATE_OBSERVED_UNFILTERED"
            elif user_roi and pc_filtered + pc_kept != user_roi:
                status = "PC_FILTER_KEEP_ACCOUNTING_INCOMPLETE"
            elif user_roi and pc_kept:
                status = "STATIC_FILTER_NOT_APPLIED"
            elif compute_context_observed:
                status = "DYNAMIC_COVERED_NO_CONFLICT_OBSERVED"
            else:
                status = "DYNAMIC_COVERED_CONTEXT_UNOBSERVED"
        else:
            status = "STATIC_ONLY_NOT_COVERED"
        filter_audit.append({"begin": candidate["begin"], "end": candidate["end"],
                             "label": candidate["label"],
                             "semantic_status": candidate["semantic_status"],
                             "status": status, "executions": executions,
                             "sync_context": sync, "compute_context": compute,
                             "user_roi": user_roi, "pc_filtered": pc_filtered,
                             "pc_kept": pc_kept,
                             "compute_context_observed": compute_context_observed,
                             "semantic_validation": "NOT_PROVEN_BY_PC_COUNTS",
                             "coverage_validation": "COVERED" if executions else "NOT_COVERED",
                             "dynamic_pc_evidence": evidence_rows})

    new_sync = []
    for pc, data in sorted(per_pc.items()):
        if data["sync_context"] <= 0 or _in_ranges(pc, static_candidates):
            continue
        new_sync.append({"pc": f"0x{pc:x}", "executions": data["executions"],
                         "sync_context": data["sync_context"],
                         "compute_context": data["compute_context"],
                         "status": "NEW_CANDIDATE"})

    static_mark_pcs = {_pc(row["pc"]) for row in static_marks.get("candidates", [])}
    observed_edges = {}
    for profile in profiles:
        for edge in profile.get("observed_edges", []):
            target_pc = _pc(edge["target_pc"])
            branch_pc = _pc(edge["branch_pc"])
            key = (target_pc, branch_pc)
            entry = observed_edges.setdefault(key, {"runs": set(), "event_count": 0,
                                                      "tiles": set()})
            entry["runs"].add(profile["run_id"])
            entry["event_count"] += edge.get("event_count", 0)
            entry["tiles"].add(edge.get("tile_index"))
    new_mark_candidates = [
        {"type": "DYNAMIC_BACKEDGE", "pc": f"0x{target:x}",
         "branch_pc": f"0x{branch:x}", "status": "NEW_CANDIDATE",
         "run_coverage": len(value["runs"]), "event_count": value["event_count"],
         "tiles": sorted(tile for tile in value["tiles"] if tile is not None)}
        for (target, branch), value in sorted(observed_edges.items())
        if target not in static_mark_pcs]

    mark_specs = {}
    for row in static_marks.get("candidates", []):
        mark_specs.setdefault((row["pc"], row["trigger"]), []).append(row)
    mark_audit = []
    run_ids = [profile["run_id"] for profile in profiles]
    coverage_by_run = {profile["run_id"]: profile.get("mark_event_coverage", "exact_targets")
                       for profile in profiles}
    complete_by_run = {profile["run_id"]: profile.get("complete") is True for profile in profiles}
    for (pc, trigger), specs in sorted(mark_specs.items()):
        matching = [marks_by_run[run_id].get((pc, trigger), {})
                    for run_id in run_ids]
        all_counts = sorted({count_id for events in matching for count_id in events}, key=int)
        instances = []
        total_instance_count = 0
        all_statuses = set()
        context_statuses = {}
        for count_id in all_counts:
            selected = []
            missing = []
            for run_id, events in zip(run_ids, matching):
                event = events.get(count_id)
                if event is None:
                    missing.append(run_id)
                else:
                    selected.append(event)
            if len(run_ids) < 2 or any(not complete_by_run[run_id] for run_id in run_ids):
                instance_status, reason, drift = "UNKNOWN", "independent complete runs are required", None
            elif missing:
                exact_trigger = trigger in {"before_create_call", "before_team_join_loop_exit",
                                            "after_all_harts_observe_generation"}
                if exact_trigger or all(coverage_by_run[run_id] == "exact_targets" for run_id in run_ids):
                    instance_status, reason, drift = "UNSTABLE", "fixed target missing in a complete exact-target run", None
                else:
                    instance_status, reason, drift = "UNKNOWN", "compressed dynamic evidence cannot prove this sample absent", None
            else:
                contexts = [event.get("context") for event in selected]
                works = [event.get("work") for event in selected]
                if any(not context for context in contexts) or len(set(contexts)) != 1:
                    instance_status, reason, drift = "UNKNOWN", "marker phase/context cannot be aligned", None
                elif any(type(work) is not int or work < 0 for work in works) or not region_length:
                    instance_status, reason, drift = "UNKNOWN", "marker work or region_length evidence is missing", None
                else:
                    drift = max(abs(work - works[0]) for work in works) / region_length
                    if drift <= max_marker_drift:
                        instance_status, reason = "STABLE", "fixed marker context and work position repeat within threshold"
                    else:
                        instance_status, reason = "UNSTABLE", "fixed marker work-position drift exceeds threshold"
            total_instance_count += 1
            all_statuses.add(instance_status)
            context_key = selected[0].get("context") if selected else None
            context_statuses.setdefault(str(context_key), set()).add(instance_status)
            if max_evidence_records is not None and len(instances) >= max_evidence_records:
                continue
            instances.append({"count": count_id, "status": instance_status,
                              "reason": reason, "max_relative_work_drift": drift,
                              "missing_runs": missing, "events": selected})
        statuses = all_statuses
        if "UNSTABLE" in statuses:
            site_status = "UNSTABLE"
        elif statuses and all(status == "STABLE" for status in statuses):
            site_status = "STABLE"
        else:
            site_status = "UNKNOWN"
        mark_audit.append({"pc": pc, "trigger": trigger, "status": site_status,
                           "instance_count": total_instance_count, "instances": instances,
                           "evidence_records_truncated": total_instance_count > len(instances),
                           "context_statuses": {ctx: sorted(states) for ctx,states in context_statuses.items()},
                           "static_types": sorted({row["type"] for row in specs}),
                           "runs": {run_id: (dict(list(matching[i].items())[:max_evidence_records])
                                     if max_evidence_records is not None else matching[i])
                                    for i, run_id in enumerate(run_ids)}})

    return {"schema_version": 1, "binary_sha256": binary_hash,
            "active_filter_map_sha256": next(iter(active_filter_hashes), None),
            "filter_mode": filter_mode,
            "candidate_filter_map_sha256": next(iter(candidate_hashes), None),
            "dynamic_runs": run_ids, "filter_audit": filter_audit,
            "new_sync_candidates": new_sync, "new_mark_candidates": new_mark_candidates,
            "capabilities": {"sync_context": "COLLECTED" if all(
                bool(p.get("pc_counts")) and all(row.get("sync_context_observed", False) for row in p.get("pc_counts", []))
                for p in profiles) else "NOT_COLLECTED",
                "arbitrary_sync_completeness": "NOT_PROVEN"},
            "mark_audit": mark_audit}
