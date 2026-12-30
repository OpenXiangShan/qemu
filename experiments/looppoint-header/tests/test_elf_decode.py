import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.graphs.elf import parse_disassembly, control
from lp_pipeline.graphs.scfg import build_scfg
from lp_pipeline.source.marks import discover_loop_headers


class DecoderTests(unittest.TestCase):
    def test_store_address_annotation_is_not_a_branch(self):
        ins = parse_disassembly('100 <work>:\n 100: 00f3b823 sd a5,16(t2) # 200 <sync>')[0]
        self.assertEqual(control(ins)[0], 'linear')

    def test_auipc_jalr_resolution(self):
        rows = parse_disassembly('100 <work>:\n 100: 00000297 auipc t0,0\n'
                                 ' 104: 01028067 jr 16(t0)')
        self.assertEqual(control(rows[1], rows[0]), ('indirect', 0x110))
        self.assertEqual(control(rows[1]), ('indirect', None))

    def test_returns_compressed_calls_and_traps(self):
        for encoding, kind in [('8082', 'return'), ('9282', 'call'),
                               ('9002', 'trap'), ('00008067', 'return'),
                               ('00000073', 'system'), ('00100073', 'trap')]:
            ins = parse_disassembly(f'100 <work>:\n 100: {encoding} whatever')[0]
            self.assertEqual(control(ins)[0], kind)

    def test_static_instruction_latch_and_scfg_block_latch_remain_distinct(self):
        asm = '''100 <work>:
 100: 0001 nop
 102: 02853303 ld t1,40(a0)
 106: fe030ee3 beqz t1,102 <work+0x2>
 10a: 8082 ret
'''
        headers, unresolved = discover_loop_headers(asm)
        self.assertEqual(unresolved, [])
        self.assertEqual(headers[0]['header_pc'], '0x102')
        self.assertEqual(headers[0]['backedge_sources'], ['0x106'])
        graph = build_scfg(asm, 'a' * 64)
        self.assertIn({'src': '0x102', 'dst': '0x102', 'kind': 'branch'}, graph['edges'])

    def test_unknown_indirect_rejects_entire_static_mark_function(self):
        asm = '''100 <work>:
 100: 0001 nop
 102: fe031fe3 bnez t1,100 <work>
 106: 00078067 jr a5
'''
        headers, unresolved = discover_loop_headers(asm)
        self.assertEqual(headers, [])
        self.assertEqual(unresolved[0]['kind'], 'CFG_INDIRECT_CONTROL_FLOW_UNRESOLVED')
        self.assertEqual(unresolved[0]['evidence']['pc'], '0x106')
        self.assertEqual(len(build_scfg(asm, 'a' * 64)['unresolved']), 1)


if __name__ == '__main__':
    unittest.main()
