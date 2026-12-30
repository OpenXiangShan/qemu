import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.graphs.scfg import build_scfg

class SCFGTests(unittest.TestCase):
    def test_address_comment_does_not_create_control_edge(self):
        asm='''00000100 <work>:
 100: 00f3b823 sd a5,16(t2) # 200 <sync>
 104: 00008067 ret
00000200 <sync>:
 200: 00008067 ret
'''
        d=build_scfg(asm,'a'*64)
        self.assertEqual(d['edges'],[])
        self.assertEqual(len(d['nodes']),2)

    def test_call_fallthrough_and_return_are_separate_from_loop_edges(self):
        asm='''00000100 <work>:
 100: 000000ef jal ra,200 <helper>
 104: 0001 nop
 106: 8082 ret
00000200 <helper>:
 200: 8082 ret
'''
        d=build_scfg(asm,'a'*64)
        self.assertEqual(d['edges'],[{'src':'0x100','dst':'0x104','kind':'call_return'}])
        self.assertTrue(any(x['kind']=='call' and x['target_pc']=='0x200' for x in d['transfers']))

    def test_conditional_loop_is_normalized(self):
        asm='''00000100 <work>:
 100: 0001 nop
 102: 02853303 ld t1,40(a0)
 106: fe030ee3 beqz t1,102 <work+0x2>
 10a: 8082 ret
'''
        d=build_scfg(asm,'a'*64)
        self.assertEqual([x['id'] for x in d['nodes']],['0x100','0x102','0x10a'])
        self.assertTrue({'src':'0x102','dst':'0x102','kind':'branch'} in d['edges'])

    def test_indirect_jump_is_reported(self):
        asm='''00000100 <work>:
 100: 00078067 jr a5
'''
        d=build_scfg(asm,'a'*64)
        self.assertEqual(len(d['unresolved']),1)
        self.assertEqual(d['edges'],[])

if __name__=='__main__':unittest.main()
