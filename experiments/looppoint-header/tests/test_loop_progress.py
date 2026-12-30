import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.validation.progress import progress_evidence

class LoopProgress(unittest.TestCase):
    def test_pointer_traversal_reads_new_input(self):
        asm='''00000100 <search>:
 100: 00053503 ld a0,0(a0)
 104: fe051ee3 bnez a0,100 <search>
 108: 00008067 ret
'''
        d=progress_evidence(asm,['0x100','0x104'],dynamic_load_addresses={'0x100':['0x900','0x908','0x910']},integer_return=True)
        self.assertEqual(d['type'],'COMPUTE')
        self.assertIn('pointer_traversal',d['features'])

    def test_register_reduction_with_return_value_is_compute(self):
        asm='''00000100 <sum>:
 100: 00b50533 add a0,a0,a1
 104: fff60613 addi a2,a2,-1
 108: fe061ce3 bnez a2,100 <sum>
 10c: 00008067 ret
'''
        d=progress_evidence(asm,['0x100','0x104','0x108'],integer_return=True)
        self.assertEqual(d['type'],'COMPUTE')
        self.assertIn('live_return_accumulator',d['features'])

    def test_pointer_self_poll_and_missing_return_contract_stay_unknown(self):
        asm='00000100 <search>:\n 100: 00053503 ld a0,0(a0)\n 104: fe051ee3 bnez a0,100 <search>\n 108: 00008067 ret\n'
        self.assertEqual(progress_evidence(asm,['0x100','0x104'],integer_return=True)['type'],'UNKNOWN')
        self.assertEqual(progress_evidence(asm,['0x100','0x104'],dynamic_load_addresses={'0x100':['0x900','0x900']},integer_return=True)['type'],'UNKNOWN')

    def test_pure_countdown_is_not_proven_computation(self):
        asm='''00000100 <delay>:
 100: fff60613 addi a2,a2,-1
 104: fe061ee3 bnez a2,100 <delay>
 108: 00008067 ret
'''
        self.assertEqual(progress_evidence(asm,['0x100','0x104'])['type'],'UNKNOWN')

    def test_store_or_atomic_does_not_alone_prove_compute(self):
        asm='''00000100 <work>:
 100: 00a5b023 sd a0,0(a1)
 104: fe061ee3 bnez a2,100 <work>
 108: 00008067 ret
'''
        self.assertEqual(progress_evidence(asm,['0x100','0x104'])['type'],'UNKNOWN')

    def test_unresolved_callee_or_other_update_prevents_supported_proof(self):
        asm='''00000100 <sum>:
 100: 00b50533 add a0,a0,a1
 104: 000000ef jal ra,200 <unknown>
 108: fe061ce3 bnez a2,100 <sum>
 10c: 00008067 ret
'''
        self.assertEqual(progress_evidence(asm,['0x100','0x104','0x108'])['type'],'UNKNOWN')

if __name__=='__main__':unittest.main()

class RetryProgress(unittest.TestCase):
    def test_lr_sc_failure_retry_is_kept(self):
        from lp_pipeline.validation.progress import retry_evidence
        asm='''00000100 <update>:
 100: 1005a52f lr.w a0,(a1)
 104: 00150513 addi a0,a0,1
 108: 18a5a62f sc.w a2,a0,(a1)
 10c: fe061ae3 bnez a2,100 <update>
 110: 00008067 ret
'''
        d=retry_evidence(asm,['0x100','0x104','0x108','0x10c'])
        self.assertEqual(d['type'],'RETRY')
        self.assertEqual(d['decision'],'KEEP')
