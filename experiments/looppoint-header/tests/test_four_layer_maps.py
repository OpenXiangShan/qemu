import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.legacy.source_rewrite import lower_barriers, compiler_functions, compiler_loop_records, operation_ranges
from lp_pipeline.source.filters import build_static_filter_map

BARRIER = '''{
 unsigned long Error, Cycle;
 int Cancel, Temp;
 Error = pthread_mutex_lock(&(global->bar).mutex);
 if (Error != 0) { printf("error"); exit(-1); }
 Cycle = (global->bar).cycle;
 if (++(global->bar).counter != (P)) {
  pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &Cancel);
  while (Cycle == (global->bar).cycle) {
   Error = pthread_cond_wait(&(global->bar).cv, &(global->bar).mutex);
   if (Error != 0) { break; }
  }
  pthread_setcancelstate(Cancel, &Temp);
 } else {
  (global->bar).cycle = !(global->bar).cycle;
  (global->bar).counter = 0;
  Error = pthread_cond_broadcast(&(global->bar).cv);
 }
 pthread_mutex_unlock(&(global->bar).mutex);
}'''

class FourLayers(unittest.TestCase):
    def test_barrier_lowering_preserves_compute_and_gives_each_operation_identity(self):
        text, header, sites = lower_barriers('void f(void) { calculate(); '+BARRIER+' calculate(); }', 'worker.c')
        self.assertEqual(len(sites), 1)
        self.assertEqual(text.count('calculate();'), 2)
        self.assertIn('__lp_sync_barrier_', text)
        self.assertIn('pthread_cond_wait', header)
        self.assertIn('noipa', header)
        self.assertEqual(sites[0]['object'], 'global->bar')
        self.assertNotIn('calculate', header)

    def test_barrier_with_application_compute_is_not_silently_filtered(self):
        altered = BARRIER.replace('Cycle =', 'calculate(); Cycle =', 1)
        with self.assertRaisesRegex(ValueError, 'contract'):
            lower_barriers(altered, 'bad.c')

    def test_m4_line_directives_do_not_hide_barrier(self):
        annotated = BARRIER.replace('\n', '\n#line 63\n')
        _, _, sites = lower_barriers(annotated, 'worker.c')
        self.assertEqual(len(sites), 1)

    def test_unknown_similar_block_is_not_lowered(self):
        text, _, sites = lower_barriers('while (ready == 0) { calculate(); }', 'a.c')
        self.assertEqual(sites, [])
        self.assertIn('calculate', text)

    def test_compiler_loop_records_are_scoped_by_function(self):
        text=';; Function compute (compute, funcdef_no=1)\n;; Loop 1\n;;  header 3, latch 4\n;;  depth 1, outer 0\n;; Function wait (wait, funcdef_no=2)\n;; Loop 1\n;;  header 6, latch 5\n;;  depth 1, outer 0\n'
        rows=compiler_loop_records(text)
        self.assertEqual([(x['function'],x['header_bb']) for x in rows], [('compute',3),('wait',6)])

    def test_compiler_operation_must_exist_in_same_build(self):
        funcs = compiler_functions(';; Function __lp_sync_barrier_abc (__lp_sync_barrier_abc, funcdef_no=1)\n;; Function worker (worker, funcdef_no=2)')
        self.assertIn('__lp_sync_barrier_abc', funcs)
        symbols = '00000100 00000008 t __lp_sync_barrier_abc\n00000200 00000008 T worker\n'
        rs = operation_ranges(symbols, funcs)
        self.assertEqual(rs[0]['begin'], '0x100')
        with self.assertRaisesRegex(ValueError, 'compiler'):
            operation_ranges(symbols, set())

    def test_address_comment_is_not_a_sync_call(self):
        rules={'schema_version':1,'policy_version':'test','pure_sync_symbols':['sync']}
        symbols='00000100 00000004 T sync\n00000200 00000008 T compute\n'
        asm='00000100 <sync>:\n 100: 0001 nop\n 102: 8082 ret\n00000200 <compute>:\n 200: 00f3b823 sd a5,16(t2) # 102 <sync+0x2>\n 204: 00008067 ret\n'
        result=build_static_filter_map(binary='test',binary_sha256='a'*64,rules=rules,symbols_text=symbols,disassembly_text=asm)
        self.assertNotIn(['0x200','0x204'], result['proposed_filter_ranges'])

    def test_known_tail_implementation_is_covered_but_compute_is_not(self):
        rules={'schema_version':1,'policy_version':'test','pure_sync_symbols':['pthread_mutex_unlock'],
               'implementation_symbols':['__pthread_mutex_unlock_usercnt']}
        symbols='00000100 00000002 T pthread_mutex_unlock\n00000200 00000004 t __pthread_mutex_unlock_usercnt\n00000300 00000004 T compute\n'
        asm='''00000100 <pthread_mutex_unlock>:
 100: a001 j 200 <__pthread_mutex_unlock_usercnt>
00000200 <__pthread_mutex_unlock_usercnt>:
 200: 0001 nop
 202: 8082 ret
00000300 <compute>:
 300: 0001 nop
 302: 8082 ret
'''
        result=build_static_filter_map(binary='test',binary_sha256='a'*64,rules=rules,symbols_text=symbols,disassembly_text=asm)
        self.assertIn(['0x200','0x204'], result['proposed_filter_ranges'])
        self.assertNotIn(['0x300','0x304'], result['proposed_filter_ranges'])
        self.assertTrue(any(x['kind']=='tail' for x in result['implementation_edges']))

if __name__ == '__main__': unittest.main()
