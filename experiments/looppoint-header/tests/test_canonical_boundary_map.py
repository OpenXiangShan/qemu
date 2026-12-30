import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.maps.boundaries import build_boundary_inputs


HASH = "a" * 64


class CanonicalBoundaryMapTests(unittest.TestCase):
    def test_maps_dynamic_loop_status_and_stable_team_barrier_sites(self):
        static_marks = {"binary_sha256": HASH, "candidates": [
            {"type": "LOOP_HEAD", "pc": "0x1000", "trigger": "before_instruction"},
            {"type": "LOOP_HEAD", "pc": "0x2000", "trigger": "before_instruction"},
            {"type": "TEAM_FORK_BEGIN", "pc": "0x3000", "trigger": "before_create_call"},
            {"type": "TEAM_JOIN_COMPLETE", "pc": "0x4000", "trigger": "before_team_join_loop_exit"},
            {"type": "BARRIER_COMPLETE", "pc": "0x5000", "trigger": "after_all_harts_observe_generation"},
        ]}
        dynamic_audit = {"binary_sha256": HASH, "mark_audit": [
            {"pc": "0x1000", "trigger": "before_instruction", "status": "STABLE", "static_types": ["LOOP_HEAD"]},
            {"pc": "0x2000", "trigger": "before_instruction", "status": "UNKNOWN", "static_types": ["LOOP_HEAD"]},
            {"pc": "0x3000", "trigger": "before_create_call", "status": "STABLE", "semantic_event_validated": True, "static_types": ["TEAM_FORK_BEGIN"]},
            {"pc": "0x4000", "trigger": "before_team_join_loop_exit", "status": "UNSTABLE", "static_types": ["TEAM_JOIN_COMPLETE"]},
            {"pc": "0x5000", "trigger": "after_all_harts_observe_generation", "status": "STABLE", "static_types": ["BARRIER_COMPLETE"]},
        ]}
        profiles = [{"binary_sha256": HASH, "observed_edges": [
            {"branch_pc": "0x1010", "target_pc": "0x1000", "tile_index": 2},
            {"branch_pc": "0x2010", "target_pc": "0x2000", "tile_index": 2},
            {"branch_pc": "0x9010", "target_pc": "0x9000", "tile_index": 3},
        ]}]
        result = build_boundary_inputs(static_marks, dynamic_audit, profiles)
        self.assertEqual(result["barrier_pcs"], ["0x5000"])
        self.assertEqual(result["team_markers"], [{
            "pc": "0x3000", "type": "TEAM_FORK_BEGIN",
            "trigger": "before_create_call", "status": "STABLE",
            "priority": "TEAM_FORK_JOIN"}])
        self.assertEqual(result["loop_contexts"], [
            {"edge": "0x1010->0x1000:2", "priority": "STABLE_LOOPHEAD", "pc": "0x1000"},
            {"edge": "0x2010->0x2000:2", "priority": "UNKNOWN_LOOPHEAD", "pc": "0x2000"},
            {"edge": "0x9010->0x9000:3", "priority": "UNVALIDATED_FALLBACK", "pc": "0x9000"},
        ])
        self.assertTrue(any(x["pc"] == "0x4000" for x in result["skipped_team_marks"]))

    def test_pc_stability_does_not_prove_team_completion(self):
        result = build_boundary_inputs(
            {"binary_sha256": HASH, "candidates": [{"type":"TEAM_JOIN_COMPLETE", "pc":"0x100", "trigger":"return"}]},
            {"binary_sha256": HASH, "mark_audit": [{"pc":"0x100", "trigger":"return", "status":"STABLE"}]}, [])
        self.assertEqual(result["team_markers"], [])

    def test_rejects_elf_hash_mismatch(self):
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            build_boundary_inputs({"binary_sha256": HASH, "candidates": []},
                                  {"binary_sha256": "b" * 64, "mark_audit": []}, [])


if __name__ == "__main__":
    unittest.main()
