import unittest
from semantics import SSA, classify_features, result_sinks, traversal_evidence


class SemanticsTests(unittest.TestCase):
    def test_load_branch_does_not_prove_compute(self):
        self.assertEqual(classify_features({'unexplained': []})['type'], 'UNRESOLVED')

    def test_known_wait_is_static_candidate_not_filter(self):
        result = classify_features({'wait': ['known condition wait'], 'unexplained': []})
        self.assertEqual(result['type'], 'SYNC_WAIT_CANDIDATE')
        self.assertEqual(result['filter_action'], 'UNCHANGED_KEEP_FOR_REVIEW')

    def test_work_and_wait_are_mixed(self):
        result = classify_features({'work': ['result arithmetic'], 'wait': ['child poll'], 'unexplained': []})
        self.assertEqual(result['type'], 'MIXED')

    def test_io_is_not_pure_sync_wait(self):
        self.assertEqual(classify_features({'io': ['fscanf'], 'unexplained': []})['type'], 'PROGRAM_CONTROL_IO')

    def test_unknown_callee_is_not_assumed_compute(self):
        self.assertEqual(classify_features({'unexplained': ['indirect callback']})['type'], 'UNRESOLVED')

    def test_useful_work_with_unknown_call_remains_unresolved(self):
        result = classify_features({'work': ['floating output'], 'unexplained': ['callback']})
        self.assertEqual(result['type'], 'UNRESOLVED')
        self.assertTrue(result['has_work_evidence'])

    def test_local_replay_is_not_shared_wait(self):
        self.assertEqual(classify_features({'local_nonprogress': True, 'unexplained': []})['type'], 'LOCAL_NONPROGRESS')

    def test_wait_with_state_changes_is_not_pure_wait(self):
        self.assertEqual(classify_features({'wait': ['poll'], 'state_updates': [12]})['type'], 'MIXED')

    def test_traversal_is_not_automatically_sync_wait(self):
        self.assertEqual(classify_features({'traversal': [12]})['type'], 'DATA_TRAVERSAL_SEARCH')

    def test_known_join_is_wait_even_if_handles_are_indexed(self):
        self.assertEqual(classify_features({'wait': ['join'], 'wait_is_protocol': True,
            'traversal': [12]})['type'], 'SYNC_WAIT_CANDIDATE')

    def test_result_flow_ignores_dead_arithmetic(self):
        rows = [
            {'id': 1, 'kind': 'gimple_assign', 'def': 3, 'uses': [1, 2], 'value_uses': [1, 2]},
            {'id': 2, 'kind': 'gimple_cond', 'def': None, 'uses': [3]},
        ]
        self.assertEqual(result_sinks(3, rows), [])

    def test_result_flow_reaches_store_value_not_just_address(self):
        rows = [
            {'id': 1, 'kind': 'gimple_assign', 'def': 3, 'uses': [1], 'value_uses': [1]},
            {'id': 2, 'kind': 'gimple_assign', 'def': None, 'uses': [3, 8], 'value_uses': [8], 'is_store': True},
        ]
        self.assertEqual(result_sinks(3, rows), [])
        self.assertEqual(result_sinks(8, rows), [2])

    def test_result_flow_terminates_on_phi_cycle(self):
        rows = [
            {'id': 1, 'kind': 'gimple_phi', 'def': 3, 'uses': [4]},
            {'id': 2, 'kind': 'gimple_assign', 'def': 4, 'uses': [3]},
            {'id': 3, 'kind': 'gimple_return', 'def': None, 'uses': [4]},
        ]
        self.assertEqual(result_sinks(3, rows), [3])

    def test_known_fma_preserves_value_flow_but_unknown_call_does_not(self):
        rows = [
            {'id': 1, 'kind': 'gimple_call', 'def': 4, 'uses': [3],
             'internal_call': True, 'internal_name': 'FMA'},
            {'id': 2, 'kind': 'gimple_assign', 'def': None, 'uses': [4],
             'is_store': True, 'value_uses': [4]},
        ]
        self.assertEqual(result_sinks(3, rows), [2])
        rows[0]['internal_name'] = 'UNSUPPORTED'
        self.assertEqual(result_sinks(3, rows), [])

    def test_pointer_chase_is_traversal_not_invariant_address_poll(self):
        rows = [
            {'id': 1, 'kind': 'gimple_phi', 'def': 3, 'uses': [1, 4]},
            {'id': 2, 'kind': 'gimple_assign', 'def': 4, 'uses': [3],
             'value_uses': [3], 'is_load': True},
            {'id': 3, 'kind': 'gimple_cond', 'def': None, 'uses': [4]},
        ]
        evidence = traversal_evidence(rows, SSA(rows), {3})
        self.assertEqual(evidence[0]['rule'], 'LOOP_INDEXED_MEMORY_SEARCH')


if __name__ == '__main__':
    unittest.main()
