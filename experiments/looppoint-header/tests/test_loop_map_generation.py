import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.maps.compose import generate_loop_maps

class LoopMaps(unittest.TestCase):
    def test_wait_is_filtered_and_not_a_compute_mark_but_other_loop_kept(self):
        scfg={'binary_sha256':'a'*64,'nodes':[{'id':'0x100','instruction_pcs':['0x100','0x104'],'end':'0x108'},
                                               {'id':'0x200','instruction_pcs':['0x200'],'end':'0x204'}]}
        classified={'binary_sha256':'a'*64,'classification_mode':'deterministic_rules_no_AI_input',
            'filter_instruction_pcs':['0x100','0x104'],
            'loops':[{'header':'0x100','type':'WAIT','decision':'FILTER','compute_mark_eligible':False,'instruction_pcs':['0x100','0x104'],
              'runtime_evidence':{'run_evidence':[{'proven_episodes':1,'observed_episodes':1},{'proven_episodes':1,'observed_episodes':1}]}}]}
        marks={'binary_sha256':'a'*64,'candidates':[{'pc':'0x100','type':'LOOP_HEAD'},
            {'pc':'0x200','type':'LOOP_HEAD'},{'pc':'0x300','type':'LOOP_HEAD'},{'pc':'0x108','type':'BARRIER_COMPLETE'}]}
        result=generate_loop_maps(scfg,classified,marks,'0x300\t0x304\n')
        self.assertEqual(result['filter_ranges'],[['0x100','0x108'],['0x300','0x304']])
        self.assertEqual([x['pc'] for x in result['mark_map']['candidates']],['0x200','0x108'])
        self.assertEqual(result['mark_map']['stability'],'REQUIRES_REPROFILE_WITH_NEW_FILTER')

    def test_only_proven_wait_records_may_supply_new_filter_pcs(self):
        scfg={'binary_sha256':'a'*64,'nodes':[{'id':'0x100','instruction_pcs':['0x100'],'end':'0x104'}]}
        classified={'binary_sha256':'a'*64,'classification_mode':'deterministic_rules_no_AI_input',
            'filter_instruction_pcs':['0x100'],'loops':[{'header':'0x100','type':'UNKNOWN','decision':'KEEP'}]}
        with self.assertRaisesRegex(ValueError,'WAIT evidence'):
            generate_loop_maps(scfg,classified,{'binary_sha256':'a'*64,'candidates':[]},'')

    def test_unknown_and_noninstruction_filter_targets_rejected(self):
        scfg={'binary_sha256':'a'*64,'nodes':[{'id':'0x100','instruction_pcs':['0x100'],'end':'0x104'}]}
        classified={'binary_sha256':'a'*64,'classification_mode':'deterministic_rules_no_AI_input',
             'filter_instruction_pcs':['0x102'],'loops':[]}
        with self.assertRaisesRegex(ValueError,'instruction'):
            generate_loop_maps(scfg,classified,{'binary_sha256':'a'*64,'candidates':[]},'')

if __name__=='__main__':unittest.main()

class FilteredLoopMarkAdmission(unittest.TestCase):
    def test_filtered_loop_header_rejected_even_if_only_body_range_filtered(self):
        model={'binary_sha256':'a'*64,'nodes':[{'instruction_pcs':['0x100','0x104'],'end':'0x108'}]}
        classified={'binary_sha256':'a'*64,'classification_mode':'deterministic_rules_no_AI_input',
                    'filter_instruction_pcs':[], 'loops':[{'header':'0x100','loop_id':'wait-body','type':'WAIT','decision':'FILTER'}]}
        marks={'binary_sha256':'a'*64,'candidates':[{'pc':'0x100','type':'LOOP_HEAD'}]}
        result=generate_loop_maps(model,classified,marks,'0x104\t0x108\n')
        self.assertEqual(result['mark_map']['candidates'],[])
        self.assertEqual(result['mark_map']['rejected_compute_loop_marks'][0]['reason_code'],'FILTERED_LOOP')

    def test_mixed_outer_loop_with_filtered_child_is_preserved(self):
        model={'binary_sha256':'a'*64,'nodes':[{'instruction_pcs':['0x100','0x104'],'end':'0x108'}]}
        classified={'binary_sha256':'a'*64,'classification_mode':'deterministic_rules_no_AI_input',
                    'filter_instruction_pcs':[], 'loops':[{'header':'0x100','type':'MIXED','decision':'KEEP'}]}
        marks={'binary_sha256':'a'*64,'candidates':[{'pc':'0x100','type':'LOOP_HEAD'}]}
        result=generate_loop_maps(model,classified,marks,'0x104\t0x108\n')
        self.assertEqual(result['mark_map']['candidates'][0]['pc'],'0x100')

    def test_one_filtered_loop_at_shared_header_blocks_that_header(self):
        model={'binary_sha256':'a'*64,'nodes':[{'instruction_pcs':['0x100'],'end':'0x104'}]}
        classified={'binary_sha256':'a'*64,'classification_mode':'deterministic_rules_no_AI_input',
                    'filter_instruction_pcs':[], 'loops':[{'header':'0x100','type':'WAIT','decision':'FILTER'},
                                                        {'header':'0x100','type':'UNKNOWN','decision':'KEEP'}]}
        marks={'binary_sha256':'a'*64,'candidates':[{'pc':'0x100','type':'LOOP_HEAD'}]}
        self.assertEqual(generate_loop_maps(model,classified,marks,'')['mark_map']['candidates'],[])

class SampleMarkerAdmission(unittest.TestCase):
    def test_filtered_w_rejected_before_checkpoint_generation(self):
        from lp_pipeline.maps.admission import check_sample_markers
        marks={'candidates':[{'type':'LOOP_HEAD','pc':'0x100'}]}
        metadata={'0':{'warmup':{'start':{'pc':'0x100'}},'simulation':{'start':{'pc':'0x200'},'end':{'pc':'0x300'}}}}
        with self.assertRaisesRegex(ValueError,'filtered loop header'):
            check_sample_markers(metadata,marks,'0x100\t0x104\n','0x200','0x300')

    def test_unlisted_header_cannot_be_used_as_w(self):
        from lp_pipeline.maps.admission import check_sample_markers
        metadata={'0':{'warmup':{'start':{'pc':'0x100'}},'simulation':{'start':{'pc':'0x200'},'end':{'pc':'0x300'}}}}
        with self.assertRaisesRegex(ValueError,'not in final mark map'):
            check_sample_markers(metadata,{'candidates':[]},'','0x200','0x300')

    def test_roi_end_and_semantic_barrier_remain_valid_events(self):
        from lp_pipeline.maps.admission import check_sample_markers
        metadata={'0':{'simulation':{'start':{'pc':'0x200'},'end':{'pc':'0x300'}}}}
        marks={'candidates':[{'type':'BARRIER_COMPLETE','pc':'0x200'}]}
        self.assertEqual(check_sample_markers(metadata,marks,'0x200\t0x204\n','0x190','0x300')['status'],'PASS')
