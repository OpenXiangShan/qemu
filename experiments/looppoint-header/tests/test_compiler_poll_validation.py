import copy
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.legacy.loop_classification import validate_poll_episodes,predicate_kind

PRED={'continue_comparison':'ne_expr','target_kind':'loop_invariant','branch_pc':'0x104','load_pc':'0x100','load_register':'a4','target_register':'ra','exit_pc':'0x108'}

def trace():
    common={'thread_id':'consumer','loop_id':1,'episode':1}
    return [
      {'event':'POLL_ENTER','seq':1,'pc':'0x100',**common},
      {'event':'POLL_READ','seq':2,'pc':'0x100','address':'0x900','value':'0x1','size':4,'writer_seq':0,**common},
      {'event':'POLL_TEST','seq':3,'pc':'0x104','left_register':14,'right_register':1,'left_value':'0x1','right_value':'0x3','continues':True,'next_pc':'0x100',**common},
      {'event':'POLL_WRITE','seq':4,'thread_id':'producer','pc':'0x200','address':'0x900','value':'0x3','size':4},
      {'event':'POLL_READ','seq':5,'pc':'0x100','address':'0x900','value':'0x3','size':4,'writer_seq':4,'writer_thread_id':'producer','writer_pc':'0x200',**common},
      {'event':'POLL_TEST','seq':6,'pc':'0x104','left_register':14,'right_register':1,'left_value':'0x3','right_value':'0x3','continues':False,'next_pc':'0x108',**common},
      {'event':'POLL_EXIT','seq':7,'pc':'0x108',**common},
      {'event':'COMPLETE','roi_end_seen':True,'missing_registers':0}]

class CompilerPredicateValidation(unittest.TestCase):
    def validate(self,events,pred=None):
        return validate_poll_episodes(events,1,'COMPILER_PREDICATE',{'0x100'},runtime_predicate=pred or PRED)

    def test_runtime_target_and_peer_publication_are_proven(self):
        result=self.validate(trace());self.assertEqual(result['proven_episodes'],1)
        self.assertEqual(result['proofs'][0]['comparison_target'],3)
        self.assertEqual(predicate_kind({'compiler_evidence':{},'runtime_predicate':PRED}),'COMPILER_PREDICATE')

    def test_missing_wrong_or_changing_targets_do_not_admit_filter(self):
        variants=[]
        variants.append([x for x in trace() if x['event']!='POLL_TEST'])
        t=trace();t[5]['right_value']='0x4';variants.append(t)
        t=trace();t[2]['right_value']='0x2';variants.append(t)
        t=trace();t[5]['next_pc']='0x110';variants.append(t)
        t=trace();t[5]['left_value']='0x4';variants.append(t)
        for t in variants:
            with self.subTest(events=t):self.assertEqual(self.validate(t)['proven_episodes'],0)

    def test_two_address_boolean_poll_has_per_load_invariance(self):
        p1={**PRED,'continue_comparison':'eq_expr','target_kind':'constant','target_value':0,
            'branch_pc':'0x104','load_pc':'0x100','target_register':'zero','exit_pc':'0x120'}
        p2={**p1,'branch_pc':'0x10c','load_pc':'0x108','exit_pc':'0x110'}
        events=trace();events[1]['value']='0x0';events[2].update(right_register=0,left_value='0x0',right_value='0x0',next_pc='0x108')
        c={'thread_id':'consumer','loop_id':1,'episode':1}
        extra=[{'event':'POLL_READ','seq':4,'pc':'0x108','address':'0x908','value':'0x0','size':4,'writer_seq':0,**c},
               {'event':'POLL_TEST','seq':5,'pc':'0x10c','left_register':14,'right_register':0,'left_value':'0x0','right_value':'0x0','continues':True,'next_pc':'0x100',**c}]
        for e in events[3:]:
            if 'seq' in e:e['seq']+=2
            if e.get('writer_seq'):e['writer_seq']+=2
            if 'address' in e:e['address']='0x908'
            if e.get('value')=='0x3':e['value']='0x1'
        events[4]['pc']='0x108'
        events[5].update(pc='0x10c',left_value='0x1',right_value='0x0',right_register=0,next_pc='0x110')
        events[6]['pc']='0x110'
        combined=events[:3]+extra+events[3:]
        result=self.validate(combined,{'combine':'all','tests':[p1,p2]})
        self.assertEqual(result['proven_episodes'],1)

    def test_lost_initial_test_and_self_publication_are_not_proofs(self):
        events=[e for e in trace() if e.get('seq')!=3]
        result=self.validate(events)
        self.assertEqual(result['proven_episodes'],0)
        self.assertEqual(result['ready_on_entry_episodes'],0)
        events=trace();events[3]['thread_id']='consumer';events[4]['writer_thread_id']='consumer'
        self.assertEqual(self.validate(events)['proven_episodes'],0)

    def test_static_constant_must_match_actual_register_target(self):
        pred={**PRED,'target_kind':'constant','target_value':1}
        self.assertEqual(self.validate(trace(),pred)['proven_episodes'],0)

    def test_invariant_target_can_differ_across_episodes(self):
        a=trace();b=copy.deepcopy(trace())
        for e in b:
            if 'episode' in e:e['episode']=2
            if 'seq' in e:e['seq']+=7
            if e.get('writer_seq'):e['writer_seq']+=7
            if e.get('right_value')=='0x3':e['right_value']='0x4'
            if e.get('left_value')=='0x3':e['left_value']='0x4'
            if e.get('value')=='0x3':e['value']='0x4'
        self.assertEqual(self.validate(a[:-1]+b)['proven_episodes'],2)

if __name__=='__main__':unittest.main()
