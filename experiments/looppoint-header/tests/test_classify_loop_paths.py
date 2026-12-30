import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.legacy.loop_classification import validate_poll_episodes, classify_paths, predicate_kind


def episode(writer='producer',changed=True):
    return [
        {'event':'POLL_ENTER','seq':1,'thread_id':'consumer','loop_id':1,'episode':1,'pc':'0x100'},
        {'event':'POLL_READ','seq':2,'thread_id':'consumer','loop_id':1,'episode':1,'pc':'0x100','address':'0x900','value':'0x0','size':8,'writer_seq':0},
        {'event':'POLL_WRITE','seq':3,'thread_id':writer,'pc':'0x200','address':'0x900','value':'0x1' if changed else '0x0','size':8},
        {'event':'POLL_READ','seq':4,'thread_id':'consumer','loop_id':1,'episode':1,'pc':'0x100','address':'0x900','value':'0x1' if changed else '0x0','size':8,'writer_seq':3,'writer_thread_id':writer,'writer_pc':'0x200'},
        {'event':'POLL_EXIT','seq':5,'thread_id':'consumer','loop_id':1,'episode':1,'pc':'0x108'},
        {'event':'COMPLETE','roi_end_seen':True,'missing_registers':0},
    ]

class LoopClassification(unittest.TestCase):
    def test_explicit_zero_comparisons_match_equivalent_boolean_rules(self):
        for condition,kind in [('b->ready == 0','ANY_NONZERO'),('0 == b->ready','ANY_NONZERO'),
                               ('b->ready != 0','ZERO'),('0 != b->ready','ZERO')]:
            with self.subTest(condition=condition):
                self.assertEqual(predicate_kind({'source_evidence':[{'condition':condition}]}),kind)
        self.assertIsNone(predicate_kind({'source_evidence':[{'condition':'b->done != b->children'}]}))

    def test_peer_publication_value_change_and_exit_are_proven(self):
        result=validate_poll_episodes(episode(),1,'ANY_NONZERO',{'0x100'})
        self.assertEqual(result['proven_episodes'],1)

    def test_self_write_unchanged_value_and_missing_exit_do_not_prove_wait(self):
        self.assertEqual(validate_poll_episodes(episode('consumer'),1,'ANY_NONZERO',{'0x100'})['proven_episodes'],0)
        self.assertEqual(validate_poll_episodes(episode(changed=False),1,'ANY_NONZERO',{'0x100'})['proven_episodes'],0)
        rows=[x for x in episode() if x['event']!='POLL_EXIT']
        self.assertEqual(validate_poll_episodes(rows,1,'ANY_NONZERO',{'0x100'})['proven_episodes'],0)

    def test_zero_wait_ready_on_entry_is_separate_from_peer_publication_proof(self):
        events=[
            {'event':'POLL_ENTER','seq':1,'thread_id':'consumer','loop_id':1,'episode':1,'pc':'0x100'},
            {'event':'POLL_READ','seq':2,'thread_id':'consumer','loop_id':1,'episode':1,'pc':'0x100','address':'0x900','value':'0x0','size':4,'writer_seq':0},
            {'event':'POLL_EXIT','seq':3,'thread_id':'consumer','loop_id':1,'episode':1,'pc':'0x108'},
            {'event':'COMPLETE','roi_end_seen':True,'missing_registers':0},
        ]
        result=validate_poll_episodes(events,1,'ZERO',{'0x100'})
        self.assertEqual(result['proven_episodes'],0)
        self.assertEqual(result['ready_on_entry_episodes'],1)

    def test_two_runs_required_and_only_exact_loop_body_can_be_filtered(self):
        candidates=[{'runtime_loop_id':1,'header_pc':'0x100','instruction_pcs':['0x100','0x104'],
            'source_evidence':[{'condition':'!q->head'}], 'machine_evidence':'loads and branches',
            'loads':[{'pc':'0x100','destination':'t1','base_register':'a0','offset':'0'}]}]
        graph={'binary_sha256':'a'*64,'loops':[
            {'loop_id':'outer','header':'0x80','body':['0x80','0x100'],'parent':None,'children':['wait'],'type':'UNKNOWN','decision':'KEEP'},
            {'loop_id':'wait','header':'0x100','body':['0x100'],'parent':'outer','children':[],'type':'UNKNOWN','decision':'KEEP'}]}
        scfg={'binary_sha256':'a'*64,'nodes':[{'id':'0x80','instruction_pcs':['0x80']},{'id':'0x100','instruction_pcs':['0x100','0x104']}]}
        one=classify_paths(graph,scfg,candidates,[episode()])
        self.assertEqual(one['filter_instruction_pcs'],[])
        two=classify_paths(graph,scfg,candidates,[episode(),episode()])
        self.assertEqual(two['filter_instruction_pcs'],['0x100','0x104'])
        self.assertEqual(two['loops'][0]['decision'],'KEEP')
        self.assertEqual(two['loops'][0]['type'],'MIXED')
        self.assertFalse(two['loops'][1]['compute_mark_eligible'])

    def test_other_instructions_inside_same_machine_loop_block_force_keep(self):
        candidates=[{'runtime_loop_id':1,'header_pc':'0x100','instruction_pcs':['0x100'],
            'source_evidence':[{'condition':'!q->head'}], 'loads':[{'pc':'0x100'}]}]
        graph={'binary_sha256':'a'*64,'loops':[{'loop_id':'w','header':'0x100','body':['0x100'],'parent':None,'children':[]}]}
        scfg={'binary_sha256':'a'*64,'nodes':[{'id':'0x100','instruction_pcs':['0x100','0x104']} ]}
        self.assertEqual(classify_paths(graph,scfg,candidates,[episode(),episode()])['filter_instruction_pcs'],[])

if __name__=='__main__':unittest.main()
