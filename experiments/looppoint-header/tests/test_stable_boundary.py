import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.maps.stability import classify_candidate_tiles, choose_boundary


def discovery_run(bins, tile_bbv=None):
    tile_bbv = tile_bbv or {0: {"hart0:0x100": 50, "hart1:0x200": 50}}
    return {
        "tiles": [{"index": idx, "bbv": bbv} for idx, bbv in tile_bbv.items()],
        "events": [
            {
                "record_type": "edge_tile",
                "edge_id": "0x108->0x100",
                "tile_index": 0,
                "event_count": sum(item[1] for item in bins),
                "bins": bins,
            }
        ] if bins else [],
    }


def census_bin(index, count, offset, pc_count):
    return [index, count, offset, pc_count, offset, pc_count, offset, pc_count]


class StableCandidateTests(unittest.TestCase):
    def test_same_edge_context_and_similar_bbv_is_stable(self):
        runs = [discovery_run([census_bin(31, 1, 490_000, 12)]), discovery_run([census_bin(31, 1, 493_000, 12)]), discovery_run([census_bin(31, 1, 495_000, 12)])]
        result = classify_candidate_tiles(runs, tile_work=1_000_000, region_length=1_000_000)
        record = result[0]
        self.assertEqual(record["status"], "STABLE_CANDIDATE")
        self.assertEqual(record["edge_id"], "0x108->0x100")
        self.assertEqual(record["run_coverage"], 3)

    def test_missing_candidate_in_compressed_run_is_unknown_not_unstable(self):
        runs = [discovery_run([census_bin(31, 1, 490_000, 12)]), discovery_run([]), discovery_run([census_bin(31, 1, 493_000, 12)])]
        result = classify_candidate_tiles(runs, tile_work=1_000_000, region_length=1_000_000)
        self.assertEqual(result[0]["status"], "UNKNOWN")
        self.assertIn("absent", " ".join(result[0]["reasons"]).lower())

    def test_event_offset_spread_over_one_percent_is_unstable(self):
        runs = [discovery_run([census_bin(6, 1, 100_000, 12)]), discovery_run([census_bin(6, 1, 111_000, 12)]), discovery_run([census_bin(6, 1, 120_000, 12)])]
        result = classify_candidate_tiles(runs, tile_work=1_000_000, region_length=1_000_000)
        self.assertEqual(result[0]["status"], "UNSTABLE")
        self.assertIn("offset", " ".join(result[0]["reasons"]).lower())

    def test_same_total_but_different_bin_counts_is_unstable(self):
        runs = [
            discovery_run([census_bin(10, 2, 160_000, 3), census_bin(11, 1, 180_000, 4)]),
            discovery_run([census_bin(10, 1, 160_000, 3), census_bin(11, 2, 180_000, 4)]),
            discovery_run([census_bin(10, 2, 160_000, 3), census_bin(11, 1, 180_000, 4)]),
        ]
        result = classify_candidate_tiles(runs, tile_work=1_000_000, region_length=1_000_000)
        self.assertEqual(result[0]["status"], "UNSTABLE")
        self.assertTrue(any("bin" in reason and "counts" in reason for reason in result[0]["reasons"]))

    def test_dissimilar_tile_bbv_is_unstable(self):
        runs = [
            discovery_run([census_bin(31, 1, 490_000, 12)]),
            discovery_run([census_bin(31, 1, 493_000, 12)], {0: {"hart0:0x300": 50, "hart1:0x400": 50}}),
            discovery_run([census_bin(31, 1, 495_000, 12)]),
        ]
        result = classify_candidate_tiles(runs, tile_work=1_000_000, region_length=1_000_000)
        self.assertEqual(result[0]["status"], "UNSTABLE")
        self.assertIn("bbv", " ".join(result[0]["reasons"]).lower())


class BoundaryPriorityTests(unittest.TestCase):
    def test_global_barrier_wins_within_window(self):
        candidates = [
            {"work": 1_000_100, "source": "STABLE_CANDIDATE", "pc": 0x108, "event_order": 1},
            {"work": 1_004_000, "source": "GLOBAL_BARRIER", "complete": True, "pc": 0x220, "event_order": 2, "generation": 3},
        ]
        chosen = choose_boundary(candidates, start_work=0, region_length=1_000_000)
        self.assertEqual(chosen["source"], "GLOBAL_BARRIER")
        self.assertEqual(chosen["work"], 1_004_000)

    def test_nearest_stable_beats_nearer_unvalidated_fallback(self):
        candidates = [
            {"work": 1_000_001, "source": "UNVALIDATED_FALLBACK", "pc": 0x108},
            {"work": 1_003_000, "source": "STABLE_CANDIDATE", "pc": 0x220},
        ]
        chosen = choose_boundary(candidates, start_work=0, region_length=1_000_000)
        self.assertEqual(chosen["source"], "STABLE_CANDIDATE")
        self.assertEqual(chosen["work"], 1_003_000)

    def test_full_priority_order_and_three_percent_window(self):
        candidates = [
            {"work": 1_000_000, "source": "UNSTABLE_LOOPHEAD", "pc": 0x101},
            {"work": 1_000_000, "source": "UNKNOWN_LOOPHEAD", "pc": 0x102},
            {"work": 1_000_000, "source": "STABLE_LOOPHEAD", "pc": 0x103},
            {"work": 1_000_000, "source": "TEAM_FORK_JOIN", "pc": 0x104},
            {"work": 1_000_000, "source": "GLOBAL_BARRIER", "complete": True, "pc": 0x105},
        ]
        chosen = choose_boundary(candidates, start_work=0, region_length=1_000_000,
                                 max_error=0.03)
        self.assertEqual(chosen["source"], "GLOBAL_BARRIER")
        candidates[4]["complete"] = False
        chosen = choose_boundary(candidates, start_work=0, region_length=1_000_000,
                                 max_error=0.03)
        self.assertEqual(chosen["source"], "TEAM_FORK_JOIN")
        candidates[3]["work"] = 1_040_000
        chosen = choose_boundary(candidates, start_work=0, region_length=1_000_000,
                                 max_error=0.03)
        self.assertEqual(chosen["source"], "STABLE_LOOPHEAD")

    def test_fallback_is_used_when_no_higher_priority_candidate_exists(self):
        candidates = [{"work": 1_006_000, "source": "UNVALIDATED_FALLBACK", "pc": 0x108}]
        self.assertEqual(
            choose_boundary(candidates, start_work=0, region_length=1_000_000)["source"],
            "UNVALIDATED_FALLBACK",
        )

    def test_out_of_tolerance_candidate_is_rejected(self):
        candidates = [{"work": 1_010_001, "source": "GLOBAL_BARRIER", "pc": 0x220}]
        result = choose_boundary(candidates, start_work=0, region_length=1_000_000)
        self.assertIsNone(result)

    def test_ties_are_broken_by_event_order_then_pc(self):
        candidates = [
            {"work": 1_001_000, "source": "STABLE_CANDIDATE", "pc": 0x200, "event_order": 2},
            {"work": 999_000, "source": "STABLE_CANDIDATE", "pc": 0x100, "event_order": 1},
        ]
        result = choose_boundary(candidates, start_work=0, region_length=1_000_000)
        self.assertEqual(result["event_order"], 1)
        self.assertEqual(result["pc"], 0x100)


if __name__ == "__main__":
    unittest.main()
