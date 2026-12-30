import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.source import analysis as run_static_maps
ASM='''00001000 <main>:
 1000: 100000ef jal 1100 <__parsec_roi_begin>
 1004: 00052303 lw t1,0(a0)
 1008: fe030ee3 beq t1,zero,1004 <main+0x4>
 100c: 1f4000ef jal 1200 <__parsec_roi_end>
 1010: 00008067 ret
00001100 <__parsec_roi_begin>:
 1100: 00008067 ret
00001200 <__parsec_roi_end>:
 1200: 00008067 ret
'''
NM='0000000000001000 0000000000000014 T main\n0000000000001100 0000000000000004 T __parsec_roi_begin\n0000000000001200 0000000000000004 T __parsec_roi_end\n'
class TCGBBV(unittest.TestCase):
    def test_tcg_runtime_metadata_does_not_build_or_export_static_blocks(self):
        with patch.object(run_static_maps,'build_scfg',side_effect=AssertionError('SCFG forbidden')):
            summary,blocks=run_static_maps.derive_runtime_artifacts('demo','/app','a'*64,NM,ASM,bbv_source='tcg-tb')
        self.assertEqual(summary['basic_block_source'],'qemu-tcg-tb')
        self.assertIsNone(summary['basic_block_count'])
        self.assertEqual(blocks,[])
        self.assertEqual(summary['roi_begin'],'0x1004')
        self.assertEqual(summary['roi_end'],'0x100c')
        self.assertEqual(summary['static_instruction_count'],7)
    def test_static_backend_preserved(self):
        summary,blocks=run_static_maps.derive_runtime_artifacts('demo','/app','a'*64,NM,ASM)
        self.assertEqual(summary['basic_block_source'],'scfg.build_scfg')
        self.assertTrue(blocks)
if __name__=='__main__':unittest.main()

class RuntimeModeOptions(unittest.TestCase):
    def test_tcg_profiler_and_validator_never_request_static_blocks(self):
        from pipeline_resume import bbv_options
        mapping={'basic_block_source':'qemu-tcg-tb'}
        self.assertEqual(bbv_options(mapping,Path('/absent')),['bbv-source=tcg-tb'])
        self.assertEqual(bbv_options(mapping,Path('/absent'),validation=True),['bbv-source=tcg-tb'])
    def test_static_mode_keeps_existing_option_names(self):
        from pipeline_resume import bbv_options
        self.assertEqual(bbv_options({},Path('/blocks')),['static-blocks=/blocks'])
        self.assertEqual(bbv_options({},Path('/blocks'),validation=True),['blocks=/blocks'])
