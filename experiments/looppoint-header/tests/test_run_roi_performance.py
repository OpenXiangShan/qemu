import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from roi_performance import artifact, evaluate, prepare
from run_roi_performance import continue_workload, run_suite
from test_roi_performance import evidence_records, fixture_root, receipt


class RunRoiPerformanceTests(unittest.TestCase):
    def test_launches_three_arms_and_preserves_real_process_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            plan = prepare(fixture_root(base), 'demo', base/'seed')
            records = evidence_records(plan, base)
            backend = records[0]['backend']
            # A deliberately synthetic subprocess exercises launch/evidence plumbing.
            emu = base/'synthetic-emu'
            emu.write_text('''#!/usr/bin/env python3
import json, os
from pathlib import Path
cfg=dict(line.split() for line in Path(os.environ['LP_REGION_CONFIG']).read_text().splitlines())
r=json.loads(os.environ['SYNTHETIC_RECEIPT_JSON'])
for prefix in ['start','end']:
 r[prefix+'_pc']=cfg[prefix+'_pc'];r[prefix+'_count']=int(cfg[prefix+'_count'])
Path(cfg['output']).write_text(json.dumps(r))
print('synthetic launch plumbing test; not performance evidence')
''')
            emu.chmod(0o755)
            backend['emu'] = artifact(emu)
            preflight = Path(backend['preflight']['path'])
            data = json.loads(preflight.read_text())
            data['artifacts']['emu_sha256'] = backend['emu']['sha256']
            preflight.write_text(json.dumps(data)); backend['preflight'] = artifact(preflight)
            # Use a fresh suite so no old logs or receipts can be overwritten.
            fresh = prepare(base/'source', 'demo', base/'fresh')
            spec = {'backend': backend,
                    'argv': ['{emu}', '-i', '{image}', '--diff', '{nemu}'],
                    'checkpoint_args': ['-r', '{restorer}'],
                    'environment': {'SYNTHETIC_RECEIPT_JSON': json.dumps(receipt(fresh['cases'][0]))}}
            out = base/'launch'
            results = run_suite(fresh, spec, out, workers=2)
            self.assertEqual(len(results), 9)
            self.assertTrue(all(r['returncode'] == 0 for r in results))
            self.assertEqual(evaluate(fresh, results)['status'], 'MEASURED')
            self.assertEqual(len((out/'runs.jsonl').read_text().splitlines()), 9)
            with self.assertRaises(FileExistsError): run_suite(fresh, spec, out, workers=2)

    def test_pipeline_continues_to_prepared_blocker_without_fake_measurement(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d); root = fixture_root(base)
            result = continue_workload(root, 'demo')
            self.assertEqual(result['status'], 'BLOCKED_TARGET_BACKEND')
            self.assertEqual(result['required_cases'], 9)
            self.assertEqual(result['completed_cases'], 0)
            self.assertTrue(Path(result['plan']).is_file())
            self.assertFalse(result['performance_accuracy_validated'])

    def test_unknown_preflight_prevents_launch(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d); plan = prepare(fixture_root(base), 'demo', base/'suite')
            records = evidence_records(plan, base)
            backend = records[0]['backend']
            p = Path(backend['preflight']['path']); data = json.loads(p.read_text())
            data['status'] = 'UNKNOWN'; p.write_text(json.dumps(data)); backend['preflight'] = artifact(p)
            spec = {'backend': backend, 'argv': ['{emu}', '{image}', '{nemu}'],
                    'checkpoint_args': ['{restorer}'], 'environment': {}}
            with self.assertRaisesRegex(ValueError, 'preflight'):
                run_suite(plan, spec, base/'launch')
            self.assertFalse((base/'launch').exists())


if __name__ == '__main__': unittest.main()
