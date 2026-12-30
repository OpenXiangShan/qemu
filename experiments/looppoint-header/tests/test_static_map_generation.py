import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.graphs.scfg import build_scfg
from lp_pipeline.source.marks import build_mark_map
from lp_pipeline.source.filters import build_static_filter_map
from lp_pipeline.source.analysis import derive_runtime_artifacts


ELF_HASH = "a" * 64


def inputs(disassembly=None, barriers=None):
    return {
        "binary": "/tmp/fixture.elf",
        "binary_sha256": ELF_HASH,
        "headers": {
            "binary_sha256": ELF_HASH,
            "loop_headers": [
                {"header_pc": "0x2000", "branch_pc": "0x2010",
                 "function": "worker", "dominates_latch": True}
            ],
        },
        "barriers": barriers or {
            "binary_sha256": ELF_HASH,
            "markers": [{"return_pc": "0x3000", "object_expression": "global->barrier"}],
        },
        "disassembly": disassembly or """
0000000000010000 <main>:
   10000: 000000ef           jal ra,11000 <pthread_create>
   10004: fe051ee3           bnez a0,10000 <main>
   10008: 000000ef           jal ra,12000 <pthread_join>
   1000c: fe051ee3           bnez a0,10008 <main+0x8>
   10010: 00008067           ret
""",
    }


class RuntimeArtifactTests(unittest.TestCase):
    def test_roi_and_basic_blocks_are_derived_from_elf_text_without_old_map(self):
        symbols = """
0000000000001000 0000000000000008 T _start
0000000000002000 0000000000000004 T __parsec_roi_begin
0000000000002010 0000000000000004 T __parsec_roi_end
"""
        disassembly = """
0000000000001000 <_start>:
 1000: 000000ef             jal ra,2000 <__parsec_roi_begin>
 1004: 000000ef             jal ra,2010 <__parsec_roi_end>
 1008: 00008067             ret
0000000000002000 <__parsec_roi_begin>:
 2000: 00008067             ret
0000000000002010 <__parsec_roi_end>:
 2010: 00008067             ret
"""
        summary, blocks = derive_runtime_artifacts(
            "fixture", "/tmp/fixture.elf", ELF_HASH, symbols, disassembly)
        self.assertEqual(summary["roi_begin"], "0x1004")
        self.assertEqual(summary["roi_end"], "0x1004")
        self.assertTrue(blocks)
        self.assertEqual(summary["map_derivation"], "final ELF nm/objdump; no historical map input")

    def test_bbv_uses_scfg_blocks_including_system_and_trap_boundaries(self):
        symbols = "2000 4 T __parsec_roi_begin\n2010 4 T __parsec_roi_end\n"
        disassembly = """
1000 <main>:
 1000: 000010ef jal 2000 <__parsec_roi_begin>
 1004: 00000073 ecall
 1008: 9002     ebreak
 100a: 007010ef jal 2010 <__parsec_roi_end>
 100e: 8082     ret
2000 <__parsec_roi_begin>:
 2000: 00008067 ret
2010 <__parsec_roi_end>:
 2010: 00008067 ret
"""
        summary, ranges = derive_runtime_artifacts(
            "fixture", "/tmp/fixture.elf", ELF_HASH, symbols, disassembly)
        graph = build_scfg(disassembly, ELF_HASH)
        self.assertEqual(ranges, [(int(node["begin"], 16), int(node["end"], 16),
                                   len(node["instruction_pcs"])) for node in graph["nodes"]])
        self.assertEqual(ranges[:5], [(0x1000, 0x1004, 1), (0x1004, 0x1008, 1),
                                      (0x1008, 0x100a, 1), (0x100a, 0x100e, 1),
                                      (0x100e, 0x1010, 1)])
        self.assertEqual(summary["roi_begin"], "0x1004")
        self.assertEqual(summary["roi_end"], "0x100a")


class StaticMarkMapTests(unittest.TestCase):
    def test_combines_loop_barrier_fork_and_complete_join_sites(self):
        result = build_mark_map(**inputs())
        by_type = {row["type"]: row for row in result["candidates"]}

        self.assertEqual(by_type["LOOP_HEAD"]["pc"], "0x10008")
        self.assertEqual(by_type["BARRIER_COMPLETE"]["pc"], "0x3000")
        self.assertEqual(by_type["TEAM_FORK_BEGIN"]["pc"], "0x10000")
        self.assertEqual(by_type["TEAM_JOIN_COMPLETE"]["pc"], "0x10010")
        self.assertEqual(result["binary_sha256"], ELF_HASH)
        self.assertTrue(all(row["evidence"] for row in result["candidates"]))

    def test_discovers_loophead_from_disassembly_without_historical_header_rows(self):
        data = inputs(disassembly="""
0000000000001000 <worker>:
 1000: 00150513             addi a0,a0,1
 1004: fe051ee3             bne a0,a6,1000 <worker>
 1008: 00008067             ret
""")
        data["headers"] = {"binary_sha256": ELF_HASH}
        result = build_mark_map(**data)
        loop_rows = [row for row in result["candidates"] if row["type"] == "LOOP_HEAD"]
        self.assertEqual([row["pc"] for row in loop_rows], ["0x1000"])
        self.assertTrue(any(row.get("source") == "elf-cfg-natural-loop"
                            for row in loop_rows[0]["evidence"].get("merged_evidence", [loop_rows[0]["evidence"]])))

    def test_reports_unresolved_indirect_control_flow(self):
        from lp_pipeline.source.marks import discover_loop_headers
        rows, unresolved = discover_loop_headers("""
0000000000002000 <worker>:
 2000: 00050067             jr a0
 2004: 00008067             ret
""")
        self.assertEqual(rows, [])
        self.assertTrue(any(row["kind"] == "CFG_INDIRECT_CONTROL_FLOW_UNRESOLVED"
                            for row in unresolved))

    def test_refuses_mismatched_elf_hashes(self):
        data = inputs()
        data["barriers"]["binary_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "hash"):
            build_mark_map(**data)

    def test_discovers_fork_loop_exit_as_candidate_without_claiming_team_stability(self):
        data = inputs(disassembly="""
0000000000010000 <main>:
 10000: 00150513             addi a0,a0,1
 10004: 000000ef             jal ra,12000 <pthread_create>
 10008: fe051ce3             bne a0,a6,10000 <main>
 1000c: 00008067             ret
""")
        result = build_mark_map(**data)
        rows = [x for x in result["candidates"] if x["type"] == "TEAM_FORK_READY"]
        self.assertEqual([x["pc"] for x in rows], ["0x1000c"])
        self.assertEqual(rows[0]["trigger"], "after_team_create_loop_exit")
        self.assertIn("candidate", rows[0]["evidence"]["qualification"])

    def test_single_join_call_is_not_team_join_complete(self):
        data = inputs(disassembly="""
0000000000010000 <main>:
   10000: 000000ef           jal ra,12000 <pthread_join>
   10004: 00008067           ret
""")
        result = build_mark_map(**data)
        self.assertFalse(any(row["type"] == "TEAM_JOIN_COMPLETE"
                             for row in result["candidates"]))
        self.assertTrue(any(row["kind"] == "JOIN_NOT_PROVEN"
                            for row in result["unresolved"]))

    def test_unresolved_indirect_join_path_is_not_promoted(self):
        data = inputs(disassembly="""
0000000000010000 <main>:
   10000: 000500e7           jalr ra,a0,0
   10004: 00008067           ret
""")
        result = build_mark_map(**data)
        self.assertFalse(any(row["type"] == "TEAM_JOIN_COMPLETE"
                             for row in result["candidates"]))

    def test_historical_header_sites_do_not_pollute_elf_candidates(self):
        data = inputs()
        alias_row = dict(data["headers"]["loop_headers"][0])
        alias_row["branch_pc"] = "0x2014"
        data["headers"]["loop_headers"].append(alias_row)
        result = build_mark_map(**data)
        rows = [row for row in result["candidates"] if row["type"] == "LOOP_HEAD"]
        rows = [row for row in rows if row["pc"] == "0x2000"]
        self.assertEqual(len(rows), 0)


class StaticFilterMapTests(unittest.TestCase):
    def setUp(self):
        self.rules = {
            "schema_version": 1,
            "policy_version": "test-v1",
            "pure_sync_symbols": ["sync_helper"],
        }
        self.symbols = """
0000000000000100 0000000000000004 t sync_helper
0000000000000200 000000000000000c T main
0000000000000300 0000000000000008 t not_sync_helper_wrapper
"""
        self.disassembly = """
0000000000000100 <sync_helper>:
 100: 0001                 nop
 102: 8082                 ret
0000000000000200 <main>:
 200: 000000ef             jal ra,100 <sync_helper>
 204: 00150513             addi a0,a0,1
 208: 00008067             ret
0000000000000300 <not_sync_helper_wrapper>:
 300: 00008067             ret
"""

    def build(self, legacy_ranges=()):
        return build_static_filter_map(
            binary="/tmp/fixture.elf", binary_sha256=ELF_HASH,
            rules=self.rules, symbols_text=self.symbols,
            disassembly_text=self.disassembly, legacy_ranges=legacy_ranges)

    def test_only_exact_rule_symbol_and_its_call_instruction_are_confirmed(self):
        result = self.build()
        confirmed = [row for row in result["candidates"]
                     if row["semantic_status"] == "RULE_CONFIRMED_SYNC"]
        ranges = {(row["begin"], row["end"]) for row in confirmed}
        self.assertEqual(ranges, {("0x100", "0x104"), ("0x200", "0x204")})
        self.assertNotIn(("0x300", "0x308"), ranges)
        self.assertEqual(result["proposed_filter_ranges"],
                         [["0x100", "0x104"], ["0x200", "0x204"]])
        self.assertEqual(result["binary_sha256"], ELF_HASH)

    def test_legacy_ranges_remain_review_candidates_not_confirmed_filter(self):
        result = self.build([("0x204", "0x208")])
        legacy = [row for row in result["candidates"]
                  if row["semantic_status"] == "LEGACY_UNVERIFIED"]
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0]["proposed_action"], "KEEP")
        self.assertNotIn(["0x204", "0x208"], result["proposed_filter_ranges"])
        self.assertFalse(any(row["begin"] == "0x204" and
                             row["semantic_status"] == "RULE_CONFIRMED_SYNC"
                             for row in result["candidates"]))

    def test_rejects_non_instruction_aligned_rule_ranges(self):
        self.rules["pure_sync_ranges"] = [{"rule_id": "bad-range", "begin": "0x101", "end": "0x104"}]
        with self.assertRaisesRegex(ValueError, "instruction"):
            self.build()

    def test_missing_rule_symbol_is_reported_not_silently_dropped(self):
        self.rules["pure_sync_symbols"].append("missing_sync_helper")
        result = self.build()
        self.assertTrue(any(item["kind"] == "RULE_SYMBOL_NOT_FOUND"
                            and item["symbol"] == "missing_sync_helper"
                            for item in result["unresolved"]))

    def test_anchored_symbol_rule_matches_only_declared_runtime_helper(self):
        self.rules["symbol_rules"] = [{
            "rule_id": "test-helper-family",
            "pattern": "^not_sync_helper$",
            "semantic": "PURE_SYNC",
        }]
        self.rules["pure_sync_symbols"] = []
        result = self.build()
        sync_ranges = {(row["begin"], row["end"])
                       for row in result["candidates"]
                       if row["semantic_status"] == "RULE_CONFIRMED_SYNC"}
        self.assertNotIn(("0x300", "0x308"), sync_ranges)
        self.assertTrue(any(item["kind"] == "RULE_PATTERN_NO_MATCH"
                            for item in result["unresolved"]))

    def test_aliased_symbols_at_same_interval_produce_one_range(self):
        self.symbols += "0000000000000100 0000000000000004 W sync_helper_alias\n"
        self.rules["pure_sync_symbols"] = []
        self.rules["symbol_rules"] = [{"rule_id": "sync-aliases",
                                       "pattern": "^sync_helper(_alias)?$",
                                       "semantic": "PURE_SYNC"}]
        result = self.build()
        confirmed = [row for row in result["candidates"]
                     if row["semantic_status"] == "RULE_CONFIRMED_SYNC"
                     and row["label"] == "SYNC_HELPER"]
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[0]["evidence"]["symbols"],
                         ["sync_helper", "sync_helper_alias"])

    def test_overlapping_helper_and_callsite_ranges_normalize_for_qemu(self):
        self.symbols = self.symbols.replace(
            "0000000000000100 0000000000000004 t sync_helper",
            "0000000000000100 0000000000000006 t sync_helper")
        self.symbols += "0000000000000106 0000000000000004 t nested_sync_helper\n"
        self.disassembly = self.disassembly.replace(
            " 102: 8082                 ret",
            " 102: 000000ef             jal ra,106 <nested_sync_helper>\n"
            "0000000000000106 <nested_sync_helper>:\n"
            " 106: 0001                 nop\n"
            " 108: 8082                 ret")
        self.rules["pure_sync_symbols"] = ["sync_helper", "nested_sync_helper"]
        result = self.build()
        self.assertIn(["0x100", "0x10a"], result["proposed_filter_ranges"])

    def test_source_operation_rule_maps_only_instructions_on_matching_dwarf_lines(self):
        from lp_pipeline.source.filters import source_instruction_candidates
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "expanded.c"
            source.write_text("\n".join([
                "Cycle = (barrier).cycle;",
                "if (++(barrier).counter != participants) {",
                "  while (Cycle == (barrier).cycle) {",
                "    pthread_cond_wait(&(barrier).cv, &(barrier).mutex);",
                "  }",
                "} else {",
                "  (barrier).cycle = !(barrier).cycle;",
                "  (barrier).counter = 0;",
                "  pthread_cond_broadcast(&(barrier).cv);",
                "}",
                "pthread_mutex_unlock(&(barrier).mutex);",
                "result += value;",
                ""]))
            dwarf = (f"{source}:1\n"
                     " 100: 0001                 ld a0,0(a0)\n"
                     " 102: 0001                 bnez a0,100\n"
                     f"{source}:2\n"
                     " 104: 0001                 add a1,a1,a2\n")
            rules = [{"rule_id": "barrier-cycle-read", "source_pattern": r"expanded\.c$",
                      "line_pattern": r"^\s*Cycle\s*=\s*\(.*\)\.cycle;",
                      "context": "barrier_cycle_block",
                      "semantic": "PURE_SYNC", "required": True},
                     {"rule_id": "barrier-arrival-counter", "source_pattern": r"expanded\.c$",
                      "line_pattern": r"^\s*if\s*\(\+\+\(.*\)\.counter\s*!=",
                      "context": "barrier_cycle_block",
                      "semantic": "PURE_SYNC", "required": True}]
            rows, unresolved = source_instruction_candidates(dwarf, Path(tmp), rules)
            self.assertEqual([(x["begin"], x["end"]) for x in rows],
                             [("0x100", "0x102"), ("0x102", "0x104"),
                              ("0x104", "0x106")])
            self.assertEqual(unresolved, [])

    def test_unmapped_source_sync_rule_is_unresolved_not_widened(self):
        from lp_pipeline.source.filters import source_instruction_candidates
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "expanded.c"
            source.write_text("\n".join(["Cycle = (barrier).cycle;",
                                           "if (++(barrier).counter != participants) {",
                                           "  pthread_cond_wait(&(barrier).cv, &(barrier).mutex);",
                                           "} else {",
                                           "  pthread_cond_broadcast(&(barrier).cv);",
                                           "}",
                                           "pthread_mutex_unlock(&(barrier).mutex);", ""]))
            rows, unresolved = source_instruction_candidates(
                "", Path(tmp), [{"rule_id": "barrier-cycle-read",
                                  "source_pattern": r"expanded\.c$",
                                  "line_pattern": r"Cycle\s*=", "context": "barrier_cycle_block",
                                  "semantic": "PURE_SYNC",
                                  "required": True}])
            self.assertEqual(rows, [])
            self.assertEqual(unresolved[0]["kind"], "SOURCE_RULE_NO_DWARF_MAPPING")


if __name__ == "__main__":
    unittest.main()
