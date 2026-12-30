import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from qemu_roi_compare import compare_weighted_roi

class QemuRoiCompareTests(unittest.TestCase):
    def test_uses_multipliers_not_weight_times_sample_work(self):
        meta={'0':{'multiplier':3,'cluster_weight':.6},'1':{'multiplier':2,'cluster_weight':.4}}
        samples=[{'representative':'0','rep':0,'effective_work':10},{'representative':'1','rep':0,'effective_work':10}]
        d=compare_weighted_roi([50],meta,samples)
        self.assertEqual(d['replay_estimates'][0]['estimated_roi_effective_work'],50)
        self.assertEqual(d['relative_error_vs_full_roi_mean'],0)
        self.assertFalse(d['target_cycle_performance_validated'])

    def test_missing_rep_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'missing'):
            compare_weighted_roi([30],{'0':{'multiplier':1},'1':{'multiplier':1}},[{'representative':'0','rep':0,'effective_work':10}])

if __name__=='__main__':unittest.main()
