import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.graphs.scfg import build_scfg
from lp_pipeline.graphs.inventory import discover_static
from lp_pipeline.validation.candidates import discover_machine
from lp_pipeline.validation.classify import classify_inventory
from lp_pipeline.maps.compose import generate_loop_maps
from test_compiler_poll_validation import trace

HASH = 'c'*64
RETRY = '''00000100 <lock>:
 100: 1404a7af lr.w.aq a5,(s1)
 104: 00079663 bnez a5,110 <lock+0x10>
 108: 18e4a6af sc.w a3,a4,(s1)
 10c: fe069ae3 bnez a3,100 <lock>
 110: 00008067 ret
'''
POLL = '''00000100 <poll>:
 100: 1405272f lr.w.aq a4,(a0)
 104: fe171ee3 bne a4,ra,100 <poll>
 108: 00008067 ret
'''
COND = '''00000100 <gate>:
 100: 00043383 ld t2,0(s0)
 104: 01339663 bne t2,s3,110 <gate+0x10>
 108: 0f8000ef jal 200 <pthread_cond_wait>
 10c: ff5ff06f j 100 <gate>
 110: 00008067 ret
00000200 <pthread_cond_wait>:
 200: 00008067 ret
'''
FUTEX = '''00000100 <wait>:
 100: 0ce7a72f amoswap.w.aq a4,a4,(a5)
 104: 06200893 li a7,98
 108: 00000073 ecall
 10c: fe051ae3 bnez a0,100 <wait>
 110: 00008067 ret
'''

def model(asm):
    graph = build_scfg(asm, HASH)
    inv = discover_static(graph)
    # The condition-variable fixtures explicitly opt in to the wait and signal sites.
    return graph, inv, discover_machine(inv, asm, sync_calls={'0x108','0x300'})

def stream(*events):
    return [dict(e,seq=i+1) for i,e in enumerate(events)] + [dict(event='COMPLETE',roi_end_seen=True,missing_registers=0)]

def event(kind, pc, a=0,b=0,c=0,thread='a'):
    return dict(event='BEHAVIOR',kind=kind,thread_id=thread,pc=pc,a=a,b=b,c=c)

class BehaviorTests(unittest.TestCase):
    def test_lr_poll_needs_external_publication(self):
        g,inv,c=model(POLL)
        good=classify_inventory(inv,c,[trace(),trace()]); loop=good['loops'][0]
        self.assertEqual(loop['behavior'],'ATOMIC_POLL_WAIT')
        self.assertEqual(good['filter_instruction_pcs'],['0x100','0x104'])
        bad=trace();bad[3]['thread_id']='consumer'
        self.assertFalse(classify_inventory(inv,c,[trace(),bad])['filter_instruction_pcs'])

    def test_atomic_rmw_never_unconditionally_filtered(self):
        _,inv,c=model(POLL.replace('1405272f lr.w.aq a4,','0ab5272f amoswap.w.aq a4,a1,'))
        self.assertFalse(classify_inventory(inv,c,[trace(),trace()])['filter_instruction_pcs'])

    def test_sc_failure_and_success_edges_are_distinct(self):
        _,inv,c=model(RETRY)
        run=stream(event('SC', '0x108', 2, 9, 0))
        result=classify_inventory(inv,c,[run,run]);loop=result['loops'][0]
        self.assertEqual(loop['behavior'],'ATOMIC_RETRY');self.assertEqual(loop['decision'],'KEEP')
        self.assertEqual(loop['behavior_evidence'][0]['failures'],2)
        self.assertEqual(loop['behavior_evidence'][0]['successes'],9)
        self.assertFalse(result['filter_instruction_pcs'])

    def test_cond_needs_peer_and_recheck_and_only_filters_call(self):
        g,inv,c=model(COND)
        events=[event('TEST','0x104',1,1),event('COND','0x108',123,456),
                event('SIGNAL','0x300',123,thread='b'),event('RETURN','0x108',0,123),event('TEST','0x104',2,1)]
        r=stream(*events);result=classify_inventory(inv,c,[r,r]);l=result['loops'][0]
        self.assertEqual(l['behavior'],'COND_WAIT');self.assertEqual(result['filter_instruction_pcs'],['0x108'])
        self.assertEqual(generate_loop_maps(g,result,{'binary_sha256':HASH,'candidates':[]},'')['filter_ranges'],[['0x108','0x10c']])
        for i in (0,1,2,3,4):
            bad=stream(*(events[:i]+events[i+1:]))
            self.assertFalse(classify_inventory(inv,c,[r,bad])['filter_instruction_pcs'])

    def test_futex_wake_and_errors_never_become_wait_filters(self):
        _,inv,c=model(FUTEX)
        def run(nr,op,rc):return stream(event('SYSCALL','0x108',nr,op,4096),event('RETURN','0x108',rc,4096))
        good=run(98,128,0);result=classify_inventory(inv,c,[good,good]);l=result['loops'][0]
        self.assertEqual(l['behavior'],'FUTEX_WAIT');self.assertEqual(result['filter_instruction_pcs'],['0x108'])
        for bad in (run(98,1,0),run(99,0,0),run(98,0,-11),stream(event('SYSCALL','0x108',98,0,4096))):
            self.assertFalse(classify_inventory(inv,c,[good,bad])['filter_instruction_pcs'])

if __name__=='__main__':unittest.main()
