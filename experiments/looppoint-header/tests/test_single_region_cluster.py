from pathlib import Path
import json,sys,tempfile,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from single_region_cluster import cluster_single_region

class SingleRegionCluster(unittest.TestCase):
    def test_one_region_preserves_boundaries_and_full_weight(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);p=root/'profile.jsonl'
            row={'type':'region','index':0,'start':{'hart':0,'pc':'0x100','count':'1','kind':'pc'},'end':{'hart':1,'pc':'0x200','count':'1','kind':'pc'},'work':[4,6],'raw_work':[5,7],'excluded_work':[1,1],'bbv':{'hart0:0x100':4,'hart1:0x104':6}}
            footer={'type':'complete','regions':1,'work':10,'raw_work':12,'total_work':12,'filtered_total_work':10,'roi_end_seen':True}
            p.write_text(json.dumps(row)+'\n'+json.dumps(footer)+'\n')
            result=cluster_single_region(p,root/'cluster','example')
            self.assertEqual(result['representatives'],1)
            meta=json.loads((root/'cluster/looppoint.json').read_text())['0']
            self.assertEqual(meta['cluster_weight'],1)
            self.assertEqual(meta['multiplier'],1)
            self.assertEqual(meta['simulation']['end']['pc'],'0x200')
            self.assertEqual((root/'cluster/looppoint.targets.tsv').read_text(),'0\t0x100\t1\tpc\n')

if __name__=='__main__':unittest.main()
