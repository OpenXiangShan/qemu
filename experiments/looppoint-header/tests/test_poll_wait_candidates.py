import sys
import unittest
import tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.legacy.poll_candidates import empty_wait_conditions, source_wait_records
from lp_pipeline.validation.candidates import pure_poll_bodies

class PollWaitTests(unittest.TestCase):
    def test_empty_wait_has_source_evidence(self):
        rows=empty_wait_conditions('void f() {\n while (!q->head && !q->probe)\n ;\n}')
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['condition'],'!q->head && !q->probe')

    def test_braced_null_statements_and_comments_are_empty(self):
        source='while (b->ready == 0) {\n /* wait */; ;\n}'
        found=empty_wait_conditions(source)
        self.assertEqual(len(found),1)
        self.assertEqual(found[0]['condition'],'b->ready == 0')
        self.assertEqual(found[0]['line_end'],3)
        self.assertEqual(empty_wait_conditions('while (!q->head) { ; consume(); }'),[])

    def test_invariant_compare_operand_is_candidate_only(self):
        asm='''00000100 <wait>:
 100: 00453083 ld ra,4(a0)
 104: 00853303 ld t1,8(a0)
 108: fe131ee3 bne t1,ra,104 <wait+0x4>
 10c: 00008067 ret
'''
        headers=[{'pc':'0x104','evidence':{'function':'wait','dominates_latch':True,'backedge_sources':['0x108']}}]
        rows=pure_poll_bodies(asm,headers)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['invariant_predicate_registers'],['ra'])
        self.assertEqual(rows[0]['instruction_pcs'],['0x104','0x108'])

    def test_uppercase_source_named_by_dwarf_is_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'interactions.C').write_text('while (b->parent->ready != 0) { /* wait */; }')
            (root/'expanded.c').write_text('while (!b->ready) ;')
            found=source_wait_records(root)
            self.assertEqual(len(found[str((root/'interactions.C').resolve())]),1)
            self.assertEqual(len(found[str((root/'expanded.c').resolve())]),1)

    def test_search_and_condition_side_effects_are_not_empty_waits(self):
        self.assertEqual(empty_wait_conditions('while (!q->head) { consume(); }'),[])
        self.assertEqual(empty_wait_conditions('while (next_item()) ;'),[])
        self.assertEqual(empty_wait_conditions('while (i++ < n) ;'),[])

    def test_read_only_fixed_address_cycle_is_candidate(self):
        asm='''00000100 <wait>:
 100: 02853303 ld t1,40(a0)
 104: 00030a63 beqz t1,110 <wait+0x10>
 108: 00008067 ret
 110: 03853383 ld t2,56(a0)
 114: fe0386e3 beqz t2,100 <wait>
 118: 00008067 ret
'''
        headers=[{'pc':'0x100','evidence':{'function':'wait','dominates_latch':True,'backedge_sources':['0x114']}}]
        rows=pure_poll_bodies(asm,headers)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['instruction_pcs'],['0x100','0x104','0x110','0x114'])

    def test_memory_write_inside_cycle_is_rejected(self):
        asm='''00000100 <work>:
 100: 02853303 ld t1,40(a0)
 104: 02653423 sd t1,40(a0)
 108: fe030ce3 beqz t1,100 <work>
 10c: 00008067 ret
'''
        headers=[{'pc':'0x100','evidence':{'function':'work','dominates_latch':True,'backedge_sources':['0x108']}}]
        self.assertEqual(pure_poll_bodies(asm,headers),[])

if __name__=='__main__':unittest.main()
