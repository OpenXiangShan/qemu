"""Independent validation must not inherit static polling exclusions."""
import copy
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.validation.audit import audit_loops

H='a'*64

def fixtures():
    nodes=[{'id':hex(p),'function':'0x100','function_name':'worker','instruction_pcs':[hex(p),hex(p+4)]} for p in [0x100,0x110,0x120,0x130]]
    edges=[('0x100','0x110'),('0x110','0x120'),('0x120','0x110'),('0x120','0x130')]
    scfg={'binary_sha256':H,'entries':{'0x100':'0x100'},'nodes':nodes,'edges':[{'src':a,'dst':b,'kind':'flow'} for a,b in edges]}
    runs=[]
    for index,n in enumerate([100,180]):
        de=[{'src':a,'dst':b,'kind':'flow','thread_id':str(index),'context':'ctx','count':n if a in ['0x110','0x120'] and b in ['0x110','0x120'] else 1} for a,b in edges]
        counts=[{'block':node['id'],'thread_id':str(index),'count':n*2 if node['id'] in ['0x110','0x120'] else 2} for node in nodes]
        runs.append({'binary_sha256':H,'complete':True,'edge_coverage':'all_control_flow','edges':de,'instruction_counts':counts,'instruction_count_semantics':'user_target_instruction_callbacks'})
    return scfg,runs

class IndependentLoopAudit(unittest.TestCase):
    def test_static_rejected_variable_loop_is_discovered_and_requested(self):
        scfg,runs=fixtures();report=audit_loops(scfg,runs,candidates={'binary_sha256':H,'candidates':[]},min_variable_work=10)
        loop=next(x for x in report['loops'] if x['header']=='0x110')
        self.assertEqual(loop['static_poll_status'],'NOT_STATIC_POLL_CANDIDATE')
        self.assertEqual(loop['semantic_status'],'REQUIRES_DYNAMIC_REVIEW')
        self.assertEqual(loop['decision'],'KEEP')
        self.assertEqual(loop['runs'][0]['own_instructions'],400)
        self.assertEqual(loop['max_absolute_own_work_delta'],320)
        self.assertEqual(loop['max_residual_variation_share'],1)
        self.assertFalse(report['semantic_coverage_complete'])
        self.assertEqual(report['probe_request']['loops'][0]['header'],'0x110')
        self.assertEqual(set(report['probe_request']['loops'][0]['instruction_pcs']),{'0x110','0x114','0x120','0x124'})

    def test_variable_compute_is_reviewed_but_never_filtered(self):
        scfg,runs=fixtures();baseline=audit_loops(scfg,runs,min_variable_work=10)
        loop=baseline['loops'][0]
        classification={'binary_sha256':H,'loops':[{'loop_id':loop['loop_id'],'header':loop['header'],'type':'COMPUTE','decision':'KEEP'}]}
        result=audit_loops(scfg,runs,classification=classification,min_variable_work=10)['loops'][0]
        self.assertEqual(result['semantic_status'],'COMPUTE_WORK_VARIATION')
        self.assertEqual(result['decision'],'KEEP')

    def test_constant_counts_do_not_make_unknown_loop_compute(self):
        scfg,runs=fixtures();runs[1]=copy.deepcopy(runs[0])
        report=audit_loops(scfg,runs,min_variable_work=10)
        self.assertEqual(report['loops'][0]['semantic_status'],'UNVALIDATED_NO_MATERIAL_VARIATION')
        self.assertEqual(report['loops'][0]['decision'],'KEEP')
        self.assertEqual(report['probe_request']['loops'],[])
        self.assertFalse(report['semantic_coverage_complete'])

    def test_exact_filtered_vectors_override_raw_sync_noise(self):
        scfg,runs=fixtures();vectors=[{'0x100':2,'0x110':5,'0x120':5,'0x130':2} for _ in runs]
        report=audit_loops(scfg,runs,work_vectors=vectors,min_variable_work=10)
        self.assertEqual(report['loops'][0]['max_absolute_own_work_delta'],0)
        self.assertEqual(report['work_population'],'filtered_profile_global_bbv')

    def test_irreducible_cycles_are_reported_without_false_complete_coverage(self):
        scfg,runs=fixtures()
        scfg['edges'].append({'src':'0x100','dst':'0x120','kind':'flow'})
        report=audit_loops(scfg,runs,min_variable_work=10)
        self.assertTrue(report['irreducible_regions'])
        self.assertFalse(report['semantic_coverage_complete'])

    def test_visit_counts_remain_explicit_proxies(self):
        scfg,runs=fixtures()
        for run in runs:
            run['visits']=[{**r,'count':r['count']//2} for r in run.pop('instruction_counts')]
            run.pop('instruction_count_semantics')
        report=audit_loops(scfg,runs,allow_visit_proxy=True,min_variable_work=10)
        self.assertEqual(report['work_population'],'visit_weighted_instruction_PROXY')
        self.assertEqual(report['loops'][0]['semantic_status'],'REQUIRES_DYNAMIC_REVIEW')

    def test_missing_counts_and_hash_conflict_are_rejected(self):
        scfg,runs=fixtures();bad=copy.deepcopy(runs);bad[0].pop('instruction_counts')
        with self.assertRaisesRegex(ValueError,'instruction counts'):
            audit_loops(scfg,bad,min_variable_work=10)
        bad=copy.deepcopy(runs);bad[0]['binary_sha256']='b'*64
        with self.assertRaisesRegex(ValueError,'hash mismatch'):
            audit_loops(scfg,bad)

    def test_nested_children_are_not_counted_against_parent(self):
        scfg,runs=fixtures()
        scfg['edges'] += [{'src':'0x130','dst':'0x100','kind':'flow'}]
        for run in runs:
            run['edges'].append({'src':'0x130','dst':'0x100','kind':'flow','thread_id':'t','context':'c','count':1})
        report=audit_loops(scfg,runs,min_variable_work=10)
        parent=next(x for x in report['loops'] if x['header']=='0x100')
        child=next(x for x in report['loops'] if x['header']=='0x110')
        self.assertEqual(parent['max_absolute_own_work_delta'],0)
        self.assertEqual(child['max_absolute_own_work_delta'],320)
        self.assertEqual(len(report['probe_request']['loops']),1)

if __name__=='__main__':unittest.main()
