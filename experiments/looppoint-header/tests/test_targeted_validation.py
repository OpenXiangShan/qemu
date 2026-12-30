import subprocess
import tempfile
import unittest
from pathlib import Path
from test_behavior import POLL, COND, RETRY, FUTEX, model
from lp_pipeline.validation.runtime import write_plan, read_summary
from lp_pipeline.validation.classify import classify_inventory
from lp_pipeline.files import load

COMPUTE = '''00000100 <store>:
 100: 00b52023 sw a1,0(a0)
 104: 00450513 addi a0,a0,4
 108: fec51ce3 bne a0,a2,100 <store>
 10c: 00008067 ret
'''
ROOT = Path(__file__).resolve().parents[1]


class TargetedValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        flags = subprocess.check_output(['pkg-config','--cflags','--libs','glib-2.0'],text=True).split()
        subprocess.run(['gcc','-std=c11','-Wall','-Wextra','-Werror','-ffunction-sections',
                        '-Wl,--gc-sections',f'-I{ROOT.parents[1]}/include/plugins',
                        str(ROOT/'tests/test_runtime.c'),'-o',str(cls.root/'test'),*flags],check=True)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def collect(self, asm, case):
        _,inv,c = model(asm)
        manifest = write_plan(self.root, inv, c, asm, set())
        self.assertEqual(manifest['plans'][0]['loop_id'],inv['loops'][0]['loop_id'])
        subprocess.run([str(self.root/'test'),str(self.root),case],check=True)
        doc = load(self.root/'loop-runtime-summary.json')
        self.assertFalse((self.root/'dcfg.json').exists())
        self.assertFalse((self.root/'poll-events.jsonl').exists())
        return inv,c,manifest,doc

    def classify(self, asm, case, n=2):
        inv,c,manifest,doc = self.collect(asm,case)
        return classify_inventory(inv,c,[],online_reports=[read_summary(doc,manifest)]*n)['loops'][0]

    def test_poll_peer_and_actual_exit_required(self):
        self.assertEqual(self.classify(POLL,'peer')['decision'],'FILTER')
        for case in ('self','wrong_address','wrong_edge','ready','unfinished','unobserved'):
            self.assertEqual(self.classify(POLL,case)['decision'],'KEEP',case)
        self.assertEqual(self.classify(POLL,'peer',1)['decision'],'KEEP')

    def test_cond_peer_and_futex_return(self):
        asm = COND+'00000300 <notify>:\n 300: 100000ef jal 400 <pthread_cond_signal>\n'
        self.assertEqual(self.classify(asm,'cond')['filter_pcs'],['0x108'])
        self.assertEqual(self.classify(asm,'no_signal')['filter_pcs'],[])
        self.assertEqual(self.classify(FUTEX,'futex')['filter_pcs'],['0x108'])
        self.assertEqual(self.classify(FUTEX,'wake')['filter_pcs'],[])

    def test_retry_preserves_update(self):
        loop = self.classify(RETRY,'retry')
        self.assertEqual(loop['behavior'],'ATOMIC_RETRY')
        self.assertEqual(loop['decision'],'KEEP')
        self.assertEqual(self.classify(RETRY,'bad_sc')['behavior'],'UNKNOWN')

    def test_compute_changes_are_local_to_one_thread_and_invocation(self):
        self.assertEqual(self.classify(COMPUTE,'progress')['behavior'],'COMPUTE')
        for case in ('thread','separate'):
            self.assertEqual(self.classify(COMPUTE,case)['behavior'],'UNKNOWN')

    def test_actual_edges_and_writer_frozen_at_load(self):
        inv,c,manifest,doc = self.collect(POLL,'late_self')
        self.assertEqual(doc['reports'][0]['example']['writer_thread_id'],'0x2')
        self.assertEqual({e['dst'] for e in doc['new_edges']},{'0x100','0x108'})
        doc['new_edges_dropped']=1
        conservative=read_summary(doc,manifest)
        self.assertFalse(classify_inventory(inv,c,[],online_reports=[conservative]*2)['filter_instruction_pcs'])

    def test_fail_closed(self):
        _,_,manifest,doc = self.collect(POLL,'peer')
        for change in [dict(complete=False),dict(plan_sha256='x'),dict(reports=[]),
                       dict(reports=doc['reports']*2),dict(missing_registers=1),dict(code_changes=1)]:
            with self.assertRaises(ValueError):read_summary({**doc,**change},manifest)
        doc['reports'][0]['proven_episodes']=-1
        with self.assertRaises(ValueError):read_summary(doc,manifest)
