import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.validation import candidates as api
from lp_pipeline.graphs.inventory import discover_static
from lp_pipeline.graphs.scfg import build_scfg
from test_loop_inventory import ASM, HASH

class MachineCandidates(unittest.TestCase):
    def discover(self,asm):
        return api.discover_machine(discover_static(build_scfg(asm,HASH)),asm)
    def test_no_ir_or_source_needed_and_runtime_predicate_is_explicit(self):
        d=self.discover(ASM)
        self.assertEqual(d['candidate_backend'],'machine_loop_inventory')
        self.assertEqual(len(d['candidates']),1)
        p=d['candidates'][0]['runtime_predicate']
        self.assertEqual((p['load_pc'],p['branch_pc'],p['exit_pc']),('0x1000','0x1004','0x1008'))
        self.assertEqual(p['continue_comparison'],'eq_expr')
        self.assertEqual(p['target_value'],0)
    def test_compute_side_effect_is_retained_with_reason(self):
        asm=ASM.replace(' 1004: fe030ee3 beq t1,zero,1000 <wait>',
            ' 1004: 00640433 add s0,s0,t1\n 1008: fe030ce3 beq t1,zero,1000 <wait>').replace(' 1008: 00008067 ret',' 100c: 00008067 ret')
        d=self.discover(asm)
        self.assertEqual(d['candidates'],[])
        self.assertEqual(len(d['rejected']),1)
        self.assertEqual(d['rejected'][0]['decision'],'KEEP')
    def test_register_target_requires_runtime_validation(self):
        d=self.discover(ASM.replace('t1,zero,1000','t1,a3,1000'))
        p=d['candidates'][0]['runtime_predicate']
        self.assertEqual(p['target_kind'],'loop_invariant')
        self.assertEqual(p['target_register'],'a3')
    def test_two_load_zero_conjunction_is_supported(self):
        asm="""00001000 <wait>:
 1000: 00052303 lw t1,0(a0)
 1004: 00031a63 bne t1,zero,1018 <wait+0x18>
 1008: 00452383 lw t2,4(a0)
 100c: fe038ae3 beq t2,zero,1000 <wait>
 1010: 00008067 ret
 1018: 00008067 ret
"""
        result=self.discover(asm)
        self.assertEqual(len(result['candidates']),1)
        pred=result['candidates'][0]['runtime_predicate']
        self.assertEqual(pred['combine'],'all')
        self.assertEqual({t['load_pc'] for t in pred['tests']},{'0x1000','0x1008'})

    def test_unresolved_structure_is_not_admitted(self):
        inventory=discover_static(build_scfg(ASM,HASH))
        inventory['loops'][0]['coverage']['unresolved']=['unknown branch']
        self.assertEqual(api.discover_machine(inventory,ASM)['candidates'],[])

if __name__=='__main__':unittest.main()
