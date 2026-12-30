import sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.legacy.prepare_wse import apply_w_override, profile_work_expectations

class WarmupOverrideTests(unittest.TestCase):
    def test_override_changes_only_checkpoint_and_warmup_origin(self):
        rep={'checkpoint_region':'515','warmup':{'start':{'pc':'0xold','count':'10','kind':'pc'}},
             'simulation':{'start':{'pc':'0x100','count':'30','kind':'pc'},'end':{'pc':'0x200','count':'40','kind':'pc'}},
             'weight':0.5}
        override={'checkpoint_region':'510','checkpoint':'/tmp/cp','W':{'pc':'0x110','count':'20','kind':'pc'}}
        updated=apply_w_override(rep,override)
        self.assertEqual(updated['checkpoint_region'],'510')
        self.assertEqual(updated['warmup']['start'],override['W'])
        self.assertEqual(updated['simulation'],rep['simulation'])
        self.assertEqual(updated['weight'],0.5)

    def test_override_requires_plain_pc_marker(self):
        rep={'checkpoint_region':'515','simulation':{'start':{},'end':{}}}
        with self.assertRaisesRegex(ValueError,'plain PC/count'):
            apply_w_override(rep,{'checkpoint_region':'510','checkpoint':'/tmp/cp',
                                  'W':{'pc':'0x110','count':'20','kind':'taken'}})

class ExpectedWorkTests(unittest.TestCase):
    def test_warmup_uses_actual_override_origin_not_nominal_three(self):
        def m(n):return {'pc':'0x100','count':str(n),'kind':'pc'}
        rows=[{'start':m(i),'end':m(i+1),'work':[i+1,10]} for i in range(10)]
        result=profile_work_expectations(rows,m(0),m(8),m(9))
        self.assertEqual(result['expected_warmup_effective'],116)
        self.assertEqual(result['expected_measurement_effective'],19)
    def test_unmatched_w_is_unknown_not_zero(self):
        result=profile_work_expectations([],{'pc':'0x1','count':1},{'pc':'0x2','count':1},{'pc':'0x3','count':1})
        self.assertNotIn('expected_warmup_effective',result)

if __name__=='__main__':unittest.main()
