import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.maps.audit import audit_dynamic_maps
from lp_pipeline.maps.finalize import finalize_maps
from lp_pipeline.legacy.ai_review_bundle import build_ai_review_bundle
from lp_pipeline.validation.profile import summarize_profile
from lp_pipeline.legacy.run_map_audit_profile import validate_image_contract


HASH = "a" * 64


def static_filter():
    return {
        "binary_sha256": HASH,
        "policy_version": "test-v1",
        "candidates": [
            {"begin": "0x100", "end": "0x104", "label": "SYNC_HELPER",
             "semantic_status": "RULE_CONFIRMED_SYNC", "proposed_action": "FILTER"},
            {"begin": "0x200", "end": "0x204", "label": "LEGACY",
             "semantic_status": "LEGACY_UNVERIFIED", "proposed_action": "KEEP"},
        ],
    }


def static_marks():
    return {"binary_sha256": HASH, "candidates": [
        {"type": "LOOP_HEAD", "pc": "0x300", "trigger": "before_instruction"}
    ]}


def dynamic_profile(run_id, work=1000, context="phase-1", hit=True, sync=None, compute=None):
    return {
        "run_id": run_id,
        "binary_sha256": HASH,
        "complete": True,
        "mark_event_coverage": "exact_targets",
        "filter_mode": "apply",
        "candidate_filter_map_sha256": "c" * 64,
        "pc_counts": [
            {"pc": "0x100", "executions": sync if sync is not None else 6,
             "sync_context": sync if sync is not None else 6,
             "compute_context": compute or 0, "privilege": {"U": sync or 6},
             "roi_pc_filtered": sync if sync is not None else 6, "roi_pc_kept": 0},
            {"pc": "0x500", "executions": 3, "sync_context": 3,
             "compute_context": 0, "privilege": {"U": 3},
             "roi_pc_filtered": 3, "roi_pc_kept": 0},
        ],
        "mark_events": ([{"pc": "0x300", "count": 9, "trigger": "before_instruction",
                          "context": context, "work": work}]
                        if hit else []),
    }


class ImageContractTests(unittest.TestCase):
    def test_requires_static_elf_and_firmware_hashes_to_match_image_manifest(self):
        import hashlib
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            firmware = root / "firmware.bin"
            firmware.write_bytes(b"fresh firmware")
            digest = hashlib.sha256(firmware.read_bytes()).hexdigest()
            manifest = root / "image.json"
            manifest.write_text(json.dumps({"status": "PASS", "binary_sha256": "a" * 64,
                                            "firmware_sha256": digest}))
            self.assertEqual(validate_image_contract("a" * 64, firmware, manifest)["status"], "PASS")
            with self.assertRaisesRegex(ValueError, "ELF/image ELF hash"):
                validate_image_contract("b" * 64, firmware, manifest)
            firmware.write_bytes(b"different firmware")
            with self.assertRaisesRegex(ValueError, "firmware/image manifest hash"):
                validate_image_contract("a" * 64, firmware, manifest)


class DynamicMapAuditTests(unittest.TestCase):
    def test_reports_validated_static_filter_uncovered_range_and_external_candidate(self):
        result = audit_dynamic_maps(static_filter(), static_marks(), [
            dynamic_profile("r0"), dynamic_profile("r1")])
        statuses = {row["begin"]: row["status"] for row in result["filter_audit"]}
        self.assertEqual(statuses["0x100"], "DYNAMIC_COVERED_NO_CONFLICT_OBSERVED")
        self.assertEqual(statuses["0x200"], "STATIC_ONLY_NOT_COVERED")
        self.assertIn("0x500", {row["pc"] for row in result["new_sync_candidates"]})

    def test_computing_use_of_filter_pc_is_a_conflict(self):
        result = audit_dynamic_maps(static_filter(), static_marks(), [
            dynamic_profile("r0", compute=2), dynamic_profile("r1", compute=0)])
        row = next(row for row in result["filter_audit"] if row["begin"] == "0x100")
        self.assertEqual(row["status"], "COMPUTE_CONFLICT")

    def test_unfiltered_audit_profile_confirms_coverage_without_claiming_filter_applied(self):
        profiles = [dynamic_profile("r0"), dynamic_profile("r1")]
        for row in profiles:
            row["filter_mode"] = "audit_unfiltered"
            row["pc_counts"][0]["roi_pc_filtered"] = 0
            row["pc_counts"][0]["roi_pc_kept"] = 6
        result = audit_dynamic_maps(static_filter(), static_marks(), profiles)
        candidate = next(row for row in result["filter_audit"] if row["begin"] == "0x100")
        self.assertEqual(candidate["status"], "DYNAMIC_CANDIDATE_OBSERVED_UNFILTERED")
        self.assertEqual(result["filter_mode"], "audit_unfiltered")

    def test_fixed_marker_is_stable_only_when_hit_context_and_drift_match(self):
        result = audit_dynamic_maps(static_filter(), static_marks(), [
            dynamic_profile("r0", work=1000), dynamic_profile("r1", work=1005)],
            region_length=1000, max_marker_drift=0.01)
        self.assertEqual(result["mark_audit"][0]["status"], "STABLE")

    def test_fixed_marker_missing_in_complete_run_is_unstable(self):
        result = audit_dynamic_maps(static_filter(), static_marks(), [
            dynamic_profile("r0"), dynamic_profile("r1", hit=False)])
        self.assertEqual(result["mark_audit"][0]["status"], "UNSTABLE")

    def test_no_dynamic_samples_for_static_site_is_unknown_not_unstable(self):
        profiles = [dynamic_profile("r0", hit=False), dynamic_profile("r1", hit=False)]
        result = audit_dynamic_maps(static_filter(), static_marks(), profiles)
        self.assertEqual(result["mark_audit"][0]["status"], "UNKNOWN")

    def test_fixed_marker_without_comparable_context_is_unknown(self):
        result = audit_dynamic_maps(static_filter(), static_marks(), [
            dynamic_profile("r0", context=None), dynamic_profile("r1", context=None)])
        self.assertEqual(result["mark_audit"][0]["status"], "UNKNOWN")

    def test_hash_mismatch_fails_closed(self):
        profiles = [dynamic_profile("r0"), dynamic_profile("r1")]
        profiles[1]["binary_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "hash"):
            audit_dynamic_maps(static_filter(), static_marks(), profiles)

    def test_incomplete_trace_does_not_prove_missing_marker_unstable(self):
        profiles = [dynamic_profile("r0"), dynamic_profile("r1", hit=False)]
        profiles[1]["complete"] = False
        result = audit_dynamic_maps(static_filter(), static_marks(), profiles)
        self.assertEqual(result["mark_audit"][0]["status"], "UNKNOWN")

    def test_one_run_cannot_classify_marker_stable(self):
        result = audit_dynamic_maps(static_filter(), static_marks(),
                                    [dynamic_profile("r0")], region_length=1000)
        self.assertEqual(result["mark_audit"][0]["status"], "UNKNOWN")


class FinalMapTests(unittest.TestCase):
    def test_only_rule_confirmed_covered_conflict_free_ranges_are_filtered(self):
        static = static_filter()
        audit = {"binary_sha256": HASH, "filter_audit": [
            {"begin": "0x100", "end": "0x104", "status": "DYNAMIC_COVERED_NO_CONFLICT_OBSERVED"},
            {"begin": "0x200", "end": "0x204", "status": "STATIC_ONLY_NOT_COVERED"},
        ]}
        result = finalize_maps(static, audit, static_marks(), {"binary_sha256": HASH})
        self.assertEqual(result["filter_ranges"], [["0x100", "0x104"]])
        self.assertEqual(result["decisions"]["0x200-0x204"], "KEEP")

    def test_compute_conflict_forces_keep(self):
        static = static_filter()
        audit = {"binary_sha256": HASH, "filter_audit": [
            {"begin": "0x100", "end": "0x104", "status": "COMPUTE_CONFLICT"},
        ]}
        result = finalize_maps(static, audit, static_marks(), {"binary_sha256": HASH})
        self.assertEqual(result["filter_ranges"], [])

    def test_final_manifest_preserves_static_candidate_and_dynamic_active_hashes(self):
        static = static_filter()
        static["candidate_map_sha256"] = "c" * 64
        audit = {"binary_sha256": HASH, "filter_mode": "audit_unfiltered",
                 "candidate_filter_map_sha256": "c" * 64,
                 "active_filter_map_sha256": "d" * 64, "filter_audit": []}
        from lp_pipeline.maps.finalize import write_outputs
        result = finalize_maps(static, audit, static_marks(), {"binary_sha256": HASH})
        with tempfile.TemporaryDirectory() as tmp:
            write_outputs(result, Path(tmp))
            manifest = json.loads((Path(tmp) / "manifest.json").read_text())
            self.assertEqual(manifest["candidate_filter_map_sha256"], "c" * 64)
            self.assertEqual(manifest["active_filter_map_sha256"], "d" * 64)

    def test_finalizer_is_deterministic_and_does_not_accept_ai_review(self):
        static = static_filter()
        audit = {"binary_sha256": HASH, "filter_audit": [
            {"begin": "0x100", "end": "0x104", "status": "DYNAMIC_COVERED_NO_CONFLICT_OBSERVED"},
        ]}
        first = finalize_maps(static, audit, static_marks(), {"binary_sha256": HASH})
        second = finalize_maps(static, audit, static_marks(), {"binary_sha256": HASH})
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))

    def test_ai_review_bundle_is_read_only_evidence_with_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = {}
            for name, data in (("static", static_filter()), ("dynamic", {"binary_sha256": HASH}),
                               ("final", {"binary_sha256": HASH})):
                path = root / f"{name}.json"
                path.write_text(json.dumps(data))
                paths[name] = path
            bundle = build_ai_review_bundle(paths["static"], paths["dynamic"], paths["final"])
            self.assertEqual(bundle["binary_sha256"], HASH)
            self.assertEqual(set(bundle["inputs"]), {"static", "dynamic", "final"})
            self.assertTrue(all(row["sha256"] for row in bundle["inputs"].values()))

    def test_dynamic_profile_summary_uses_barrier_anchor_and_header_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "program.elf"
            binary.write_bytes(b"fixture ELF")
            pc_audit = root / "instruction-pcs.jsonl"
            pc_audit.write_text("\n".join([
                json.dumps({"type": "pc", "pc": "0x100", "observed": 12,
                            "roi_observed": 10, "privilege": {"U": 12, "S": 0, "M": 0, "UNKNOWN": 0},
                            "roi_privilege": {"U": 10, "S": 0, "M": 0, "UNKNOWN": 0},
                            "roi_pc_filtered": 2, "roi_pc_kept": 8}),
                json.dumps({"type": "complete", "event_semantics": "instruction_callback_dispatch_pre_execution",
                            "roi_end_seen": True, "unique_pc": 1}),
            ]) + "\n")
            regions = root / "regions.jsonl"
            regions.write_text("\n".join([
                json.dumps({"type": "region", "index": 0, "raw_work": [10, 0],
                            "work": [8, 0], "instruction_distribution": {
                                "M/S": 0, "M/S_APP": 0, "M/S_OUTSIDE_APP": 0,
                                "U_SYNC": 2, "U_KEEP_UNCLASSIFIED": 8,
                                "U_OUTSIDE_APP": 0, "PRIVILEGE_UNKNOWN": 0,
                                "PRIVILEGE_UNKNOWN_APP": 0,
                                "PRIVILEGE_UNKNOWN_OUTSIDE_APP": 0,
                                "TOTAL_GUEST_CALLBACKS": 10, "APP_RAW": 10,
                                "APP_EFFECTIVE": 8}}),
                json.dumps({"type": "complete", "regions": 1, "roi_end_seen": True}),
            ]) + "\n")
            loops = root / "loops.jsonl"
            loops.write_text(json.dumps({"record_type": "edge_tile", "branch_pc": "0x210",
                                         "target_pc": "0x200", "tile_index": 1, "event_count": 3,
                                         "bins": [[0, 3, 100, 7, 300, 9, 200, 8]],
                                         "header_counts": [[0, 11, 12, 13]]}) + "\n")
            barriers = root / "barriers.jsonl"
            barriers.write_text(json.dumps({"barrier_pc": "0x180", "generation": 2,
                                            "global_work": 1000100}) + "\n")
            result = summarize_profile(run_id="r0", binary=binary, pc_audit=pc_audit,
                                       regions=regions, loops=loops, barriers=barriers,
                                       tile_work=1_000_000)
            self.assertEqual(result["pc_counts"][0]["roi_pc_filtered"], 2)
            marker = next(row for row in result["mark_events"] if row["count"] == 12)
            self.assertEqual(marker["pc"], "0x200")
            self.assertEqual(marker["work"], 1_000_200)
            self.assertEqual(marker["context"], "barrier:0x180:generation:2")
            self.assertEqual(result["region_instruction_distribution"][0]["raw_total"], 10)


if __name__ == "__main__":
    unittest.main()
