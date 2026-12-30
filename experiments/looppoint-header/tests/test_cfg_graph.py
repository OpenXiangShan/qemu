"""Architecture-independent loop structure and boundary regression cases."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.graphs.cfg import adjacency, analyze_function, dominators, natural_loops, components


def cfg(edges, extra=()):
    nodes = set(extra) | {n for edge in edges for n in edge}
    succ, pred = adjacency(nodes, edges)
    return nodes, succ, pred


class GraphTests(unittest.TestCase):
    def test_diamond_dominance_and_unreachable_cycle(self):
        nodes, succ, pred = cfg([('A', 'B'), ('A', 'X'), ('B', 'D'), ('X', 'D'),
                                ('D', 'E'), ('U', 'U')])
        idom, dominates = dominators('A', nodes, succ, pred)
        self.assertEqual(idom['D'], 'A')
        self.assertFalse(dominates('B', 'D'))
        self.assertFalse(dominates('U', 'U'))
        self.assertTrue(dominates('A', 'E'))
        result = analyze_function('A', nodes, succ, pred)
        self.assertEqual(result['unreachable'], ['U'])
        self.assertEqual(result['loops'], [])

    def test_multiple_latches_do_not_pull_entry_into_body(self):
        nodes, succ, pred = cfg([('A', 'B'), ('B', 'C'), ('C', 'B'), ('B', 'D'),
                                ('D', 'B'), ('B', 'E')])
        loop = natural_loops('A', nodes, succ, pred)[0]
        self.assertEqual(loop['header'], 'B')
        self.assertEqual(loop['latches'], ['C', 'D'])
        self.assertEqual(loop['body'], ['B', 'C', 'D'])
        self.assertEqual(loop['entry_edges'], [{'src': 'A', 'dst': 'B'}])
        self.assertEqual(loop['exit_edges'], [{'src': 'B', 'dst': 'E'}])

    def test_bypass_to_latch_is_multi_entry_not_natural_loop(self):
        nodes, succ, pred = cfg([('A', 'B'), ('B', 'C'), ('C', 'D'), ('D', 'B'),
                                ('A', 'X'), ('X', 'D')])
        result = analyze_function('A', nodes, succ, pred)
        self.assertEqual(result['loops'], [])
        self.assertEqual(result['irreducible_cycles'], [
            {'body': ['B', 'C', 'D'], 'entries': ['B', 'D']}])

    def test_nesting_and_own_blocks(self):
        nodes, succ, pred = cfg([('A', 'B'), ('B', 'C'), ('C', 'D'), ('D', 'C'),
                                ('C', 'E'), ('E', 'B'), ('B', 'F')])
        loops = {r['header']: r for r in analyze_function('A', nodes, succ, pred)['loops']}
        self.assertEqual(loops['C']['parent'], 'B')
        self.assertEqual(loops['B']['children'], ['C'])
        self.assertEqual(loops['B']['own_blocks'], ['B', 'E'])

    def test_nested_irreducible_component(self):
        nodes, succ, pred = cfg([('A', 'B'), ('B', 'C'), ('B', 'D'), ('C', 'D'),
                                ('D', 'C'), ('C', 'E'), ('D', 'E'), ('E', 'B')])
        result = analyze_function('A', nodes, succ, pred)
        self.assertIn({'body': ['C', 'D'], 'entries': ['C', 'D']}, result['irreducible_cycles'])

    def test_self_loop_and_integer_nodes(self):
        nodes, succ, pred = cfg([(0, 1), (1, 1), (1, 2)])
        result = analyze_function(0, nodes, succ, pred)
        self.assertEqual(result['loops'][0]['body'], [1])
        self.assertEqual(result['loops'][0]['latches'], [1])
        self.assertEqual(result['irreducible_cycles'], [])

    def test_scc_partition_including_isolated_node(self):
        nodes, succ, pred = cfg([(1, 2), (2, 1), (2, 3), (3, 3)], [4])
        self.assertEqual({frozenset(c) for c in components(nodes, succ, pred)},
                         {frozenset({1, 2}), frozenset({3}), frozenset({4})})

    def test_deep_graph_uses_iterative_traversal(self):
        nodes, succ, pred = cfg([(n, n + 1) for n in range(2500)] + [(2500, 2000)])
        loop = analyze_function(0, nodes, succ, pred)['loops'][0]
        self.assertEqual(loop['header'], 2000)
        self.assertEqual(len(loop['body']), 501)

    def test_invalid_entry_and_unknown_edge_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'unknown'):
            adjacency({'A'}, [('A', 'X')])
        nodes, succ, pred = cfg([('A', 'B')])
        with self.assertRaisesRegex(ValueError, 'entry'):
            analyze_function('X', nodes, succ, pred)


if __name__ == '__main__':
    unittest.main()
