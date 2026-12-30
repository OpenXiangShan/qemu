"""Regression tests for bounded, purpose-separated passive diagnostics."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

class CollectorCallbacks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.binary = Path(cls.temp.name) / 'probe-test'
        flags = subprocess.check_output(['pkg-config','--cflags','--libs','glib-2.0'], text=True).split()
        command = ['gcc','-std=c11','-O1','-ffunction-sections','-fdata-sections','-Wl,--gc-sections',
                   '-I'+str(ROOT.parents[1]/'include/plugins'), str(ROOT/'tests/test_probe_collector.c'),
                   '-o',str(cls.binary),*flags]
        subprocess.run(command, check=True, capture_output=True, text=True)
    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()
    def run_case(self, name):
        result = subprocess.run([str(self.binary),name], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
    def test_probe_addresses_do_not_feed_legacy_poll_writes(self): self.run_case('isolation')
    def test_legacy_poll_read_and_write_remain_available(self): self.run_case('poll')
    def test_exhausted_event_budget_stops_state_growth(self): self.run_case('budget')
    def test_state_budget_is_checked_before_insertion(self): self.run_case('state')
    def test_nonselected_accesses_produce_only_summary_counts(self): self.run_case('selection')
    def test_address_with_both_purposes_has_both_evidence_channels(self): self.run_case('both')
    def test_probe_only_does_not_rebuild_dynamic_graph(self): self.run_case('no-graph')

class PerLoopAddressCap(unittest.TestCase):
    setUpClass = classmethod(CollectorCallbacks.setUpClass.__func__)
    tearDownClass = classmethod(CollectorCallbacks.tearDownClass.__func__)
    run_case = CollectorCallbacks.run_case
    def test_distinct_history_is_capped_without_global_truncation(self): self.run_case('address-cap')
    def test_each_loop_has_independent_quota(self): self.run_case('independent-cap')
    def test_same_address_counts_once_for_each_loop(self): self.run_case('shared-address')
    def test_threads_have_separate_loop_quotas(self): self.run_case('thread-shared-cap')
    def test_repeated_episodes_reuse_state_without_losing_episode_identity(self): self.run_case('episodes')

class StreamingCapture(unittest.TestCase):
    def test_stream_reader_rejects_large_line_before_json_decode(self):
        from lp_pipeline.validation.probe import iter_events
        import io
        with self.assertRaisesRegex(ValueError,'line'):
            list(iter_events(io.StringIO('x'*100+'\n'), max_line_bytes=32))
    def test_stream_reader_has_event_limit(self):
        from lp_pipeline.validation.probe import iter_events
        import io
        stream = io.StringIO('{"event":"X"}\n'*3)
        with self.assertRaisesRegex(ValueError,'event'):
            list(iter_events(stream, max_events=2))
    def test_complete_footer_cannot_hide_following_events(self):
        from lp_pipeline.validation.probe import validate_capture
        request={'loops':[],'binary_sha256':'a'*64}
        events=iter([{'event':'COMPLETE','roi_end_seen':True}, {'event':'X','seq':1}])
        with self.assertRaisesRegex(ValueError,'after.*completion'):
            validate_capture(events,request)
    def test_validator_bounds_retained_state(self):
        from lp_pipeline.validation.probe import validate_capture
        request={'loops':[],'binary_sha256':'a'*64}
        events=({'event':'PROBE_WRITE','seq':i,'thread_id':'p','address':hex(i),'value':'0x1','size':8,'pc':'0x200'} for i in range(1,10))
        with self.assertRaisesRegex(ValueError,'state'):
            validate_capture(events,request,max_state_entries=2)


class ExitDependencySelection(unittest.TestCase):
    def select(self, text, pcs):
        from lp_pipeline.validation.probe_selection import select_observations
        request={'loops':[{'probe_id':1,'loop_id':'q','header':pcs[0],'instruction_pcs':pcs,'decision':'KEEP'}]}
        return select_observations(request,text)['loops'][0]
    def test_follows_register_definition_not_previous_instruction(self):
        result=self.select('''00000100 <worker>:
 100: 00052303 lw t1,0(a0)
 104: 0005b383 ld t2,0(a1)
 108: 00640433 add s0,s0,t1
 10c: 00d41063 bne s0,a3,100 <worker>
 110: 00008067 ret
''',['0x100','0x104','0x108','0x10c'])
        self.assertEqual(result['load_pcs'],['0x100'])
        self.assertEqual(result['branch_pcs'],['0x10c'])
        self.assertFalse(result['map_generation_allowed'])
    def test_unresolved_call_does_not_fall_back_to_all_loads(self):
        result=self.select('''00000100 <worker>:
 100: 00052303 lw t1,0(a0)
 104: 000000ef jal 400 <other>
 108: 00031063 bne t1,zero,100 <worker>
 10c: 00008067 ret
''',['0x100','0x104','0x108'])
        self.assertEqual(result['load_pcs'],[])
        self.assertTrue(result['unresolved'])
        self.assertEqual(result['decision'],'KEEP')
    def test_compressed_load_and_branch_are_supported(self):
        result=self.select('''00000100 <worker>:
 100: 4000 lw s0,0(s0)
 102: c001 beqz s0,100 <worker>
 104: 8082 ret
''',['0x100','0x102'])
        self.assertEqual(result['load_pcs'],['0x100'])
        self.assertEqual(result['branch_pcs'],['0x102'])

class ConservativeReceipts(unittest.TestCase):
    def test_truncation_never_passes_even_with_complete_roi(self):
        from lp_pipeline.validation.probe import validate_capture
        request={'loops':[],'binary_sha256':'a'*64}
        with self.assertRaisesRegex(ValueError,'incomplete'):
            validate_capture(iter([{'event':'COMPLETE','roi_end_seen':True,'probe_truncated':True}]),request)

    def test_generator_input_retains_only_bounded_summary_state(self):
        from lp_pipeline.validation.probe import validate_capture
        request={'loops':[{'probe_id':1,'loop_id':'q','header':'0x100','instruction_pcs':['0x100']}],
                 'binary_sha256':'a'*64}
        events=iter([{'event':'PROBE_SUMMARY','seq':1,'probe_id':1,'instructions':1000000000,
                     'reads':200000000,'stores':100000000,'tests':10000000},
                     {'event':'COMPLETE','roi_end_seen':True}])
        result=validate_capture(events,request,max_state_entries=1)
        self.assertEqual(result['validator_state_entries'],1)
        self.assertEqual(result['loops'][0]['status'],'NOT_EXECUTED')
        self.assertEqual(result['loops'][0]['dynamic_summary']['instructions'],1000000000)
        self.assertEqual(result['loops'][0]['decision'],'KEEP')
        self.assertFalse(result['semantic_coverage_complete'])

class AddressLimitedReceipt(unittest.TestCase):
    def test_address_limit_is_subset_not_capture_failure_or_filter(self):
        from lp_pipeline.validation.probe import validate_capture
        request={'loops':[{'probe_id':1,'loop_id':'q','header':'0x100','instruction_pcs':['0x100']}],
                 'binary_sha256':'a'*64}
        events=iter([{'event':'PROBE_SUMMARY','seq':1,'probe_id':1,'instructions':100,
                     'reads':100,'stores':0,'tests':0,'tracked_addresses':2,
                     'address_limit':2,'skipped_address_accesses':50},
                     {'event':'COMPLETE','roi_end_seen':True}])
        result=validate_capture(events,request)
        self.assertEqual(result['status'],'BOUNDED_HISTORY_KEEP')
        self.assertEqual(result['loops'][0]['status'],'ADDRESS_LIMITED_KEEP')
        self.assertEqual(result['loops'][0]['dynamic_summary']['tracked_addresses'],2)
        self.assertFalse(result['map_generation_allowed'])
        self.assertFalse(result['semantic_coverage_complete'])

class ThreadLocalLRU(unittest.TestCase):
    setUpClass = classmethod(CollectorCallbacks.setUpClass.__func__)
    tearDownClass = classmethod(CollectorCallbacks.tearDownClass.__func__)
    run_case = CollectorCallbacks.run_case
    def test_new_address_evicts_least_recently_used(self):self.run_case('lru-new')
    def test_threads_have_independent_loop_quotas(self):self.run_case('lru-thread')
    def test_eviction_cannot_cancel_other_threads_watch(self):self.run_case('lru-shared-watch')
    def test_long_address_stream_reclaims_old_observation_state(self):self.run_case('lru-reclaim')
    def test_evicted_history_does_not_invent_writes_during_gap(self):self.run_case('lru-gap')
    def test_eviction_reclaims_store_and_read_state(self):self.run_case('lru-store-reclaim')
    def test_hart_migration_does_not_create_another_thread_quota(self):self.run_case('lru-hart-migration')

class ThreadHistoryReceipts(unittest.TestCase):
    def test_two_thread_histories_have_independent_limits(self):
        from lp_pipeline.validation.probe import validate_capture
        request={'loops':[{'probe_id':1,'loop_id':'q','header':'0x100','instruction_pcs':['0x100']}],
                 'binary_sha256':'a'*64}
        history={'event':'PROBE_HISTORY','probe_id':1,'history_policy':'lru_per_thread_loop',
                 'address_limit':1,'tracked_addresses':1,'peak_addresses':1,'admissions':3,'evictions':2}
        events=iter([{**history,'seq':1,'thread_id':'a'}, {**history,'seq':2,'thread_id':'b'},
                     {'event':'PROBE_SUMMARY','seq':3,'probe_id':1,'instructions':100,'reads':6,'stores':0,'tests':0},
                     {'event':'COMPLETE','roi_end_seen':True}])
        result=validate_capture(events,request)
        self.assertEqual(result['status'],'BOUNDED_HISTORY_KEEP')
        histories=result['loops'][0]['address_histories']
        self.assertEqual(len(histories),2)
        self.assertEqual({r['thread_id'] for r in histories},{'a','b'})
        self.assertEqual(result['loops'][0]['decision'],'KEEP')

    def test_duplicate_thread_history_is_rejected(self):
        from lp_pipeline.validation.probe import validate_capture
        request={'loops':[{'probe_id':1,'loop_id':'q','header':'0x100','instruction_pcs':['0x100']}],
                 'binary_sha256':'a'*64}
        h={'event':'PROBE_HISTORY','probe_id':1,'thread_id':'a','history_policy':'lru_per_thread_loop',
           'address_limit':1,'tracked_addresses':1,'peak_addresses':1,'admissions':1,'evictions':0}
        with self.assertRaisesRegex(ValueError,'duplicate'):
            validate_capture(iter([{**h,'seq':1},{**h,'seq':2}]),request)

    def test_thread_history_cannot_exceed_its_own_limit(self):
        from lp_pipeline.validation.probe import validate_capture
        request={'loops':[{'probe_id':1,'loop_id':'q','header':'0x100','instruction_pcs':['0x100']}],
                 'binary_sha256':'a'*64}
        h={'event':'PROBE_HISTORY','seq':1,'probe_id':1,'thread_id':'a','history_policy':'lru_per_thread_loop',
           'address_limit':1,'tracked_addresses':2,'peak_addresses':2,'admissions':2,'evictions':0}
        with self.assertRaisesRegex(ValueError,'exceeds'):
            validate_capture(iter([h]),request)

if __name__ == '__main__': unittest.main()
