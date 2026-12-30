import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.legacy.header_maps import natural_loops


class NaturalLoopTests(unittest.TestCase):
    def test_header_dominates_latch_and_body_contains_cycle(self):
        graph = {0x100: {0x110}, 0x110: {0x120, 0x130},
                 0x120: {0x110}, 0x130: set()}
        loops = natural_loops(graph, 0x100)
        self.assertEqual(loops, [{'header': 0x110, 'latch': 0x120,
                                 'nodes': [0x110, 0x120]}])

    def test_backward_jump_to_return_merge_is_not_loop(self):
        graph = {0x100: {0x110, 0x150}, 0x110: set(), 0x150: {0x110}}
        self.assertEqual(natural_loops(graph, 0x100), [])

    def test_unreachable_cycle_is_not_selected(self):
        graph = {0x100: set(), 0x110: {0x120}, 0x120: {0x110}}
        self.assertEqual(natural_loops(graph, 0x100), [])

    def test_self_loop_and_nested_loop_have_distinct_headers(self):
        graph = {0x100: {0x110}, 0x110: {0x120, 0x150},
                 0x120: {0x120, 0x130}, 0x130: {0x110}, 0x150: set()}
        loops = natural_loops(graph, 0x100)
        self.assertEqual({(x['header'], x['latch']) for x in loops},
                         {(0x110, 0x130), (0x120, 0x120)})
        self.assertEqual(next(x for x in loops if x['header'] == 0x120)['nodes'], [0x120])

class InstructionCFGTests(unittest.TestCase):
    def test_call_is_fallthrough_and_not_callee_edge(self):
        from lp_pipeline.legacy.header_maps import instruction_successors
        ins = SimpleNamespace(pc=0x120, size=4, opcode=0x000000ef, target=0x100)
        self.assertEqual(instruction_successors(ins,{0x100,0x120,0x124}),{0x124})

    def test_unknown_indirect_jump_rejected(self):
        from lp_pipeline.legacy.header_maps import instruction_successors
        ins = SimpleNamespace(pc=0x120, size=4, opcode=0x00078067, target=None)
        with self.assertRaisesRegex(ValueError,'unresolved indirect jump'):
            instruction_successors(ins,{0x120,0x124})


if __name__ == '__main__':
    unittest.main()
