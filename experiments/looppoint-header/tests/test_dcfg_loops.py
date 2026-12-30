import copy
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.graphs.dcfg import analyze_dcfg


def graph(edges, entries=None):
    ids=sorted({n for edge in edges for n in edge})
    return {'binary_sha256':'a'*64,'nodes':[{'id':n,'function':'f'} for n in ids],
            'entries':entries or {'f':ids[0]},'edges':[{'src':a,'dst':b} for a,b in edges]}


def runtime(edges):
    return {'binary_sha256':'a'*64,'complete':True,'edge_coverage':'all_control_flow',
            'edges':[{'src':a,'dst':b,'kind':'flow','thread_id':thread,'context':'f@root','count':count}
                     for a,b,thread,count in edges]}


class DCFGLoops(unittest.TestCase):
    def test_natural_loop_uses_per_thread_backedge_counts(self):
        static=graph([('entry','head'),('head','body'),('body','head'),('head','exit')],{'f':'entry'})
        result=analyze_dcfg(static,runtime([('body','head','t0',100),('body','head','t1',7)]))
        loop=result['loops'][0]
        self.assertEqual(loop['header'],'head')
        self.assertEqual(loop['body'],['body','head'])
        self.assertEqual(loop['backedge_count_by_thread'],{'t0':100,'t1':7})
        self.assertEqual(loop['exit_edges'],[{'src':'head','dst':'exit'}])
        self.assertEqual(loop['type'],'UNKNOWN')
        self.assertEqual(loop['decision'],'KEEP')

    def test_nested_loop_has_parent_and_own_blocks(self):
        static=graph([('entry','outer'),('outer','inner'),('inner','work'),('work','inner'),
                      ('inner','tail'),('tail','outer'),('outer','exit')],{'f':'entry'})
        result=analyze_dcfg(static,runtime([]))
        loops={x['header']:x for x in result['loops']}
        self.assertEqual(loops['inner']['parent'],loops['outer']['loop_id'])
        self.assertEqual(loops['outer']['own_blocks'],['outer','tail'])

    def test_unexecuted_static_entry_prevents_false_natural_loop(self):
        static=graph([('entry','head'),('entry','body'),('head','body'),('body','head'),('body','exit')],{'f':'entry'})
        result=analyze_dcfg(static,runtime([('body','head','t0',10)]))
        self.assertEqual(result['loops'],[])
        self.assertEqual(len(result['irreducible_cycles']),1)

    def test_same_address_self_loop_is_a_loop(self):
        static=graph([('entry','spin'),('spin','spin'),('spin','exit')],{'f':'entry'})
        loop=analyze_dcfg(static,runtime([]))['loops'][0]
        self.assertEqual(loop['header'],'spin')
        self.assertEqual(loop['body'],['spin'])

    def test_cross_function_call_return_is_not_a_loop(self):
        static={'binary_sha256':'a'*64,'nodes':[{'id':'a','function':'f'},{'id':'b','function':'g'}],
                'entries':{'f':'a','g':'b'},'edges':[]}
        dynamic=runtime([])
        dynamic['edges']=[{'src':'a','dst':'b','kind':'call','thread_id':'t0','context':'f','count':2},
                          {'src':'b','dst':'a','kind':'return','thread_id':'t0','context':'g','count':2}]
        self.assertEqual(analyze_dcfg(static,dynamic)['loops'],[])
        dynamic['edges'][0]['kind']='flow'
        with self.assertRaisesRegex(ValueError,'cross-function'):
            analyze_dcfg(static,dynamic)

    def test_hash_missing_thread_and_partial_coverage_are_rejected(self):
        static=graph([('entry','exit')],{'f':'entry'});dynamic=runtime([('entry','exit','t0',1)])
        bad=copy.deepcopy(dynamic);bad['binary_sha256']='b'*64
        with self.assertRaisesRegex(ValueError,'hash'):analyze_dcfg(static,bad)
        bad=copy.deepcopy(dynamic);del bad['edges'][0]['thread_id']
        with self.assertRaisesRegex(ValueError,'thread'):analyze_dcfg(static,bad)
        bad=copy.deepcopy(dynamic);bad['edge_coverage']='backedges_only'
        with self.assertRaisesRegex(ValueError,'coverage'):analyze_dcfg(static,bad)

    def test_nested_irreducible_region_is_reported(self):
        static=graph([('entry','outer'),('outer','left'),('outer','right'),('left','right'),
                      ('right','left'),('left','tail'),('right','tail'),('tail','outer'),('outer','exit')],{'f':'entry'})
        result=analyze_dcfg(static,runtime([]))
        self.assertTrue(any(set(x['body'])=={'left','right'} for x in result['irreducible_cycles']))

    def test_dynamic_edge_can_complete_a_static_unresolved_loop(self):
        static=graph([('entry','head'),('head','body'),('head','exit')],{'f':'entry'})
        static['unresolved']=[{'function':'f','kind':'indirect_target_unknown'}]
        self.assertEqual(analyze_dcfg(static,runtime([]))['loops'],[])
        result=analyze_dcfg(static,runtime([('body','head','t0',4)]))
        loop=result['loops'][0]
        self.assertEqual(loop['body'],['body','head'])
        self.assertEqual(loop['backedge_count_by_thread'],{'t0':4})
        self.assertEqual(loop['structure_status'],'UNRESOLVED_TRANSFERS_IN_FUNCTION')
        self.assertEqual((loop['type'],loop['decision']),('UNKNOWN','KEEP'))

    def test_dynamic_bypass_removes_static_dominance(self):
        static=graph([('entry','head'),('head','body'),('body','head'),('body','exit')],{'f':'entry'})
        self.assertEqual(len(analyze_dcfg(static,runtime([]))['loops']),1)
        result=analyze_dcfg(static,runtime([('entry','body','t0',1)]))
        self.assertEqual(result['loops'],[])
        self.assertEqual(result['irreducible_cycles'][0]['entries'],['body','head'])

    def test_duplicate_dynamic_edges_accumulate_counts_not_structure(self):
        static=graph([('entry','head'),('head','body'),('body','head'),('head','exit')],{'f':'entry'})
        loop=analyze_dcfg(static,runtime([('body','head','t0',2),('body','head','t0',3)]))['loops'][0]
        self.assertEqual(loop['latches'],['body'])
        self.assertEqual(loop['backedge_count_by_thread'],{'t0':5})
        self.assertEqual(loop['backedge_count_by_context'],{'t0|f@root':5})

if __name__=='__main__':unittest.main()
