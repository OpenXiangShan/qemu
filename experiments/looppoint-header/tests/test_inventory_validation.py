import copy
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.validation import classify as api
from test_compiler_poll_validation import PRED,trace

class InventoryValidation(unittest.TestCase):
    def fixture(self):
        inv={'binary_sha256':'a'*64,'loops':[{'loop_id':'L','header_pc':'0x100','structure':'NATURAL_LOOP',
            'body_instruction_pcs':['0x100','0x104'],'parent_loop_id':None}]}
        candidates={'binary_sha256':'a'*64,'candidate_backend':'machine_loop_inventory','candidates':[
            {'loop_id':'L','header_pc':'0x100','runtime_loop_id':1,'machine_evidence_version':1,
             'instruction_pcs':['0x100','0x104'],'runtime_predicate':PRED}]}
        return inv,candidates
    def test_supported_machine_wait_uses_two_independent_event_proofs(self):
        inv,candidates=self.fixture()
        result=api.classify_inventory(inv,candidates,[trace(),trace()])
        self.assertEqual(result['filter_instruction_pcs'],['0x100','0x104'])
        self.assertEqual(result['loops'][0]['type'],'WAIT')
    def test_one_run_or_self_write_is_not_filter(self):
        inv,candidates=self.fixture()
        for runs in [[trace()],[trace(),[{**e,'thread_id':'consumer'} if e['event']=='POLL_WRITE' else e for e in trace()]]]:
            with self.subTest(runs=len(runs)):
                result=api.classify_inventory(inv,candidates,runs)
                self.assertEqual(result['filter_instruction_pcs'],[])
                self.assertEqual(result['loops'][0]['decision'],'KEEP')
    def test_body_or_binary_mismatch_rejected(self):
        inv,candidates=self.fixture();candidates['candidates'][0]['instruction_pcs'].append('0x108')
        with self.assertRaises(ValueError):api.classify_inventory(inv,candidates,[trace(),trace()])
        candidates['binary_sha256']='b'*64
        with self.assertRaises(ValueError):api.classify_inventory(inv,candidates,[trace(),trace()])

if __name__=='__main__':unittest.main()
