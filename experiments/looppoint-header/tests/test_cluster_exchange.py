import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lp_pipeline.files import dump, load, sha
from lp_pipeline.regions.cluster import prepare_cluster


class ClusterExchange(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.profile = self.root/'profile.jsonl'
        self.cluster = self.root/'clusters/fft'
        self.inputs = self.root/'cluster-data/fft/inputs'
        self.results = self.inputs.parent/'simpoint'
        def mark(i): return dict(pc=hex(256+i*4), hart=0, count='1',kind='pc')
        self.records = [dict(type='region',index=i,work=[n,1],bbv={'hart0:0x100':n,'hart1:0x104':1},
                             start=mark(i),end=mark(i+1)) for i,n in enumerate([3,5,9])]
        self.records.append(dict(type='complete',roi_end_seen=True,regions=3,work=20,raw_work=20))
        self.write()

    def write(self):
        self.profile.write_text(''.join(json.dumps(r)+'\n' for r in self.records))

    def prepare(self, warmup=3):
        return prepare_cluster(self.root,'fft',self.profile,warmup)

    def simulate(self, labels='0 0\n0 0.1\n1 0\n'):
        self.results.mkdir()
        for name,data in [('simpoints0','0 0\n2 1\n'),('weights0','0.666667 0\n0.333333 1\n'),('labels0',labels)]:
            (self.results/name).write_text(data)
        dump(self.results/'receipt.json',dict(status='SIMPOINT_FINISHED',workload='fft',
             bbv_sha256=sha(self.inputs/'simpoint_bbv.gz'),
             input_sha256=sha(self.inputs/'receipt.json'),outputs={p.name:sha(p) for p in self.results.iterdir()}))

    def test_two_phase_weights_shared_w_and_resume(self):
        req=self.prepare()
        self.assertEqual(req['status'],'CLUSTER_INPUT_READY')
        self.assertEqual(req,self.prepare())
        with gzip.open(self.inputs/'simpoint_bbv.gz','rt') as f:self.assertEqual(len(f.readlines()),3)
        self.assertFalse(self.cluster.exists())
        self.simulate()
        self.assertIsNone(self.prepare())
        meta=load(self.cluster/'looppoint.json')
        self.assertEqual(meta['0']['cluster_weight'],0.5)
        self.assertEqual(meta['0']['multiplier'],2.5)
        self.assertEqual(meta['2']['checkpoint_region'],'0')
        self.assertEqual(meta['2']['simulation']['start']['pc'],'0x108')
        self.assertEqual((self.cluster/'looppoint.targets.tsv').read_text(),'0\t0x100\t1\tpc\n')
        self.assertIsNone(self.prepare())
        with self.assertRaises(ValueError):self.prepare(1)
        (self.cluster/'looppoint.json').write_text('{}')
        with self.assertRaises(ValueError):self.prepare()

    def test_invalid_labels_never_publish(self):
        self.prepare();self.simulate('0 0\n0 0\n')
        with self.assertRaises(ValueError):self.prepare()
        self.assertFalse((self.cluster/'looppoint.targets.tsv').exists())

    def test_changed_profile_or_simpoint_rejected(self):
        self.prepare();self.simulate()
        self.profile.write_text(self.profile.read_text()+'\n')
        with self.assertRaises(ValueError):self.prepare()
        self.write()
        (self.results/'weights0').write_text('1 0\n')
        with self.assertRaises(ValueError):self.prepare()

    def test_bad_profile_fails_before_export(self):
        for change in [{'roi_end_seen':False},{'work':21},{'unmapped_instructions':1}]:
            old=self.records[-1];self.records[-1]={**old,**change};self.write()
            with self.assertRaises(ValueError):self.prepare()
            self.records[-1]=old
        self.records[0]['bbv']['hart0:0x100']=4;self.write()
        with self.assertRaises(ValueError):self.prepare()
        self.assertFalse(self.inputs.exists())

    def test_single_region_does_not_request_simpoint(self):
        self.records=[self.records[0],dict(type='complete',regions=1,work=4,roi_end_seen=True)]
        self.write();self.assertIsNone(self.prepare())
        self.assertEqual(load(self.cluster/'looppoint.json')['0']['multiplier'],1)
        self.assertFalse(self.results.exists())
