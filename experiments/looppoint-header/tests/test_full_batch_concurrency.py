"""Independent ready tasks must all start unless a worker cap is explicit."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lp_pipeline.legacy import run_scfg_dcfg as run_scfg_dcfg
from lp_pipeline.legacy import refine_scfg_maps as refine_scfg_maps
class FullBatchConcurrencyTests(unittest.TestCase):
    def test_default_dcfg_starts_all_28_runs_before_any_finishes(self):
        workloads = [f'case-{i}' for i in range(14)]
        all_started = threading.Barrier(28, timeout=3)

        def run(root, prior, workload, rep, *unused):
            all_started.wait()
            return {'workload': workload, 'rep': rep, 'status': 'PASS'}

        with tempfile.TemporaryDirectory() as tmp:
            args = ['run_scfg_dcfg.py', '--root', tmp, '--prior-root', tmp,
                    '--workloads', *workloads]
            with patch.object(sys, 'argv', args), patch.object(run_scfg_dcfg, 'run', run), redirect_stdout(io.StringIO()):
                run_scfg_dcfg.main()
            report = json.loads((Path(tmp) / 'dcfg-ir-summary.json').read_text())
            scheduling = json.loads((Path(tmp) / 'dcfg-ir-scheduling.json').read_text())
            self.assertEqual(scheduling, {'total_tasks': 28, 'workers': 28, 'policy': 'all_ready_tasks'})
            self.assertEqual(report['status'], 'PASS')
            self.assertEqual(len(report['results']), 28)
            self.assertEqual({(x['workload'], x['rep']) for x in report['results']},
                             {(w, i) for w in workloads for i in range(2)})

    def test_default_refinement_starts_all_workloads_before_any_finishes(self):
        workloads = [f'case-{i}' for i in range(14)]
        all_started = threading.Barrier(14, timeout=3)

        def one(root, prior, workload, *unused):
            all_started.wait()
            return {'workload': workload, 'status': 'PASS'}

        with tempfile.TemporaryDirectory() as tmp:
            args = ['refine_scfg_maps.py', '--root', tmp, '--prior-root', tmp,
                    '--workloads', *workloads]
            with patch.object(sys, 'argv', args), patch.object(refine_scfg_maps, 'one', one), redirect_stdout(io.StringIO()):
                refine_scfg_maps.main()
            report = json.loads((Path(tmp) / 'refined-summary.json').read_text())
            scheduling = json.loads((Path(tmp) / 'refined-scheduling.json').read_text())
            self.assertEqual(scheduling, {'total_tasks': 14, 'workers': 14, 'policy': 'all_ready_tasks'})
            self.assertEqual({x['workload'] for x in report}, set(workloads))
            self.assertTrue(all(x['status'] == 'PASS' for x in report))

    def test_explicit_worker_limit_is_respected(self):
        running = peak = 0
        lock = threading.Lock()
        pairs = threading.Barrier(2, timeout=3)

        def run(root, prior, workload, rep, *unused):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            pairs.wait()
            with lock:
                running -= 1
            return {'workload': workload, 'rep': rep, 'status': 'PASS'}

        with tempfile.TemporaryDirectory() as tmp:
            args = ['run_scfg_dcfg.py', '--root', tmp, '--prior-root', tmp,
                    '--workloads', 'a', 'b', '--workers', '2']
            with patch.object(sys, 'argv', args), patch.object(run_scfg_dcfg, 'run', run), redirect_stdout(io.StringIO()):
                run_scfg_dcfg.main()
            scheduling = json.loads((Path(tmp) / 'dcfg-ir-scheduling.json').read_text())
            self.assertEqual(scheduling, {'total_tasks': 4, 'workers': 2, 'policy': 'explicit_cap'})
        self.assertEqual(peak, 2)


if __name__ == '__main__':
    unittest.main()
