import json
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.legacy.run_four_layer_batch import operation_gate

class RuntimeGate(unittest.TestCase):
    def test_ordinary_application_store_filtered_outside_operation_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'sync-events.jsonl').write_text(json.dumps({'event':'COMPLETE','roi_end_seen':True,'entries':1,'returns':1,'missing_registers':0,'open_scopes_at_exit':0})+'\n')
            row={'type':'pc','pc':'0x200','sync_context_observed':True,'sync_context':0,'roi_pc_filtered':5,'roi_pc_kept':0}
            (root/'instruction-pcs.jsonl').write_text(json.dumps(row)+'\n')
            (root/'ops.tsv').write_text('0x100\t0x104\t1\n')
            (root/'asm.txt').write_text('00000200 <compute>:\n 200: 00f3b823 sd a5,16(t2) # 102 <sync+0x2>\n')
            with self.assertRaisesRegex(ValueError,'outside proven'):
                operation_gate(root,applying=True,operations=root/'ops.tsv',disassembly=root/'asm.txt')

    def test_hash_bound_admitted_wait_is_accepted_but_other_pcs_are_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            profile=root/'profile';profile.mkdir()
            (profile/'sync-events.jsonl').write_text(json.dumps({'event':'COMPLETE','roi_end_seen':True,'entries':0,'returns':0,'missing_registers':0,'open_scopes_at_exit':0})+'\n')
            row={'type':'pc','pc':'0x200','sync_context_observed':True,'sync_context':0,'roi_pc_filtered':5,'roi_pc_kept':0}
            (profile/'instruction-pcs.jsonl').write_text(json.dumps(row)+'\n')
            (root/'ops.tsv').write_text('0x100\t0x104\t1\n')
            (root/'asm.txt').write_text('00000200 <poll>:\n 200: 00033703 ld a4,0(t1)\n')
            runtime=root/'runtime-map';runtime.mkdir();(runtime/'sync-ranges.tsv').write_text('0x200\t0x204\n')
            classification=root/'classification.json'
            classification.write_text(json.dumps({'binary_sha256':'elf','loops':[{'type':'WAIT','decision':'FILTER','instruction_pcs':['0x200'],
                'runtime_evidence':{'run_evidence':[{'proven_episodes':1,'unproven_episodes':0,'malformed_events':0} for _ in range(2)]}}]}))
            digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
            manifest=root/'manifest.json'
            manifest.write_text(json.dumps({'binary_sha256':'elf','new_filter_instruction_pcs':['0x200'],
                'filter_map_sha256':digest(runtime/'sync-ranges.tsv'),
                'inputs':{'classification':{'path':str(classification),'sha256':digest(classification)}}}))
            kwargs=dict(applying=True,operations=root/'ops.tsv',disassembly=root/'asm.txt',admitted_wait_manifest=manifest)
            result=operation_gate(profile,**kwargs)
            self.assertEqual(result['admitted_wait_filtered'],5)
            row['pc']='0x204';(profile/'instruction-pcs.jsonl').write_text(json.dumps(row)+'\n')
            with self.assertRaisesRegex(ValueError,'outside proven'):
                operation_gate(profile,**kwargs)
            classification.write_text('{}')
            with self.assertRaisesRegex(ValueError,'classification.*changed'):
                operation_gate(profile,**kwargs)

if __name__=='__main__':unittest.main()
