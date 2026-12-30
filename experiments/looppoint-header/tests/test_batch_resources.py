import sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from batch_resources import SlotPool, compatible_metadata

class ResourceTests(unittest.TestCase):
    def test_slot_cannot_be_acquired_twice_and_releases(self):
        with tempfile.TemporaryDirectory() as d:
            a=SlotPool(Path(d),1);b=SlotPool(Path(d),1)
            lease=a.try_acquire();self.assertIsNotNone(lease)
            self.assertIsNone(b.try_acquire())
            lease.close();other=b.try_acquire();self.assertIsNotNone(other);other.close()
    def test_capacity_shared_by_independent_pools(self):
        with tempfile.TemporaryDirectory() as d:
            a=SlotPool(Path(d),2);b=SlotPool(Path(d),2)
            leases=[a.try_acquire(),b.try_acquire()]
            self.assertTrue(all(x is not None for x in leases))
            self.assertIsNone(a.try_acquire())
            for lease in leases:lease.close()
    def test_reuse_requires_equal_representative_and_wse_metadata(self):
        a={'0':{'simulation':{'start':{'pc':'0x100','count':'5','kind':'pc'}},'cluster_weight':1.0}}
        self.assertTrue(compatible_metadata(a,{'0':dict(a['0'])}))
        b={'0':{'simulation':{'start':{'pc':'0x100','count':'6','kind':'pc'}},'cluster_weight':1.0}}
        self.assertFalse(compatible_metadata(a,b))
        self.assertFalse(compatible_metadata(a,{}))

if __name__=='__main__':unittest.main()
