import copy
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.graphs import inventory as api
from lp_pipeline.graphs.scfg import build_scfg

ASM = '''00001000 <wait>:
 1000: 00052303 lw t1,0(a0)
 1004: fe030ee3 beq t1,zero,1000 <wait>
 1008: 00008067 ret
'''
HASH = 'a' * 64

def capture():
    return {'binary_sha256': HASH, 'complete': True, 'edge_coverage': 'all_control_flow',
            'collection_mode': 'instruction', 'entry_nodes': ['0x1000'],
            'nodes': [{'id': hex(pc), 'begin': hex(pc), 'end': hex(pc+4),
                       'instruction_pcs': [hex(pc)], 'function': '0x1000',
                       'function_name': 'wait', 'terminator_pc': hex(pc)}
                      for pc in [0x1000, 0x1004, 0x1008]],
            'edges': [{'src': a, 'dst': b, 'kind': 'flow', 'thread_id': 't1',
                       'context': 'root', 'count': n}
                      for a,b,n in [('0x1000','0x1004',4),('0x1004','0x1000',3),('0x1004','0x1008',1)]]}

class InventoryTests(unittest.TestCase):
    def test_backends_share_pc_structure_and_id_without_shared_blocks(self):
        static = api.discover_static(build_scfg(ASM,HASH))
        observed = api.discover_observed(capture())
        a,b = static['loops'][0], observed['loops'][0]
        self.assertEqual(set(a),set(b))
        for key in ['loop_id','header_pc','latch_pcs','body_instruction_pcs','backedges','exit_edges']:
            self.assertEqual(a[key],b[key],key)
        self.assertIsNone(a['observed'])
        self.assertTrue(b['observed'])
        self.assertEqual(b['backedge_counts_by_thread'],{'t1':3})
        self.assertEqual(observed['discovery']['method'],'DCFG')
    def test_missing_entry_and_bad_capture_rejected(self):
        for field,value in [('complete',False),('missing_registers',1),('code_changes',1),('entry_nodes',[])]:
            data=capture();data[field]=value
            with self.assertRaises(ValueError):api.discover_observed(data)
    def test_observed_bypass_is_not_a_natural_loop(self):
        data=capture();data['entry_nodes'].append('0x1004')
        result=api.discover_observed(data)
        self.assertFalse(any(x['structure']=='NATURAL_LOOP' for x in result['loops']))
        self.assertTrue(any(x['structure']=='IRREDUCIBLE_REGION' for x in result['loops']))
    def test_unknown_edge_endpoint_rejected(self):
        data=capture();data['edges'][0]['dst']='0x9999'
        with self.assertRaises(ValueError):api.discover_observed(data)

if __name__=='__main__':unittest.main()
