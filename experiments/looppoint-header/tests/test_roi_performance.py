import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from roi_performance import (INTERVAL, artifact, evaluate, prepare, summarize_cycles,
                             validate_receipt)


def marker(pc, count=1):
    return {'pc': hex(pc), 'count': str(count), 'kind': 'pc'}


def fixture_root(base):
    root = base / 'source'
    root.mkdir()
    prior = base / 'prior'
    image = prior / 'images/demo'
    image.mkdir(parents=True)
    (image / 'firmware.bin').write_bytes(b'firmware')
    binary = base / 'app.elf'
    binary.write_bytes(b'elf')
    import hashlib
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    contract = {'prior': str(prior), 'harts': 2}
    (root / 'run-contract.json').write_text(json.dumps(contract))
    profile = root / 'canonical/demo/rep-000/profile'
    profile.mkdir(parents=True)
    runtime = profile.parent / 'runtime-map'
    runtime.mkdir()
    (runtime / 'sync-ranges.tsv').write_text('0x180 0x184\n')
    source = base / 'analysis'
    static = source / 'static-v3/demo'
    static.mkdir(parents=True)
    (static / 'sync-operations.tsv').write_text('# operations\n')
    identity = {'source': str(source), 'binary': str(binary), 'harts': 2,
                'binary_sha256': sha(binary), 'firmware_sha256': sha(image / 'firmware.bin'),
                'filter_map_sha256': sha(runtime / 'sync-ranges.tsv'),
                'sync_operations_sha256': sha(static / 'sync-operations.tsv'),
                'argv': ['-p2'], 'image_stdin': None}
    (profile.parent / 'identity.json').write_text(json.dumps(identity))
    s, e = marker(0x100), marker(0x120)
    rows = [{'type': 'profile', 'app_begin': '0x100', 'app_end': '0x200', 'harts': 2},
            {'type': 'region', 'index': 0, 'start': s, 'end': e, 'work': [40, 60]},
            {'type': 'complete', 'roi_end_seen': True, 'work': 100}]
    (profile / 'looppoint-regions.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in rows))
    cluster = root / 'clusters/demo'
    cluster.mkdir(parents=True)
    metadata = {'0': {'simulation': {'start': s, 'end': e}, 'checkpoint_region': '0',
                      'representative_work': 100, 'cluster_work': 100,
                      'cluster_region_count': 1, 'warmup_region_count': 0, 'multiplier': 1.0}}
    (cluster / 'looppoint.json').write_text(json.dumps(metadata))
    cp_dir = root / 'checkpoints/demo/0'
    cp_dir.mkdir(parents=True)
    cp = cp_dir / 'checkpoint.zstd'
    cp.write_bytes(b'checkpoint')
    Path(str(cp)+'.markers.json').write_text(json.dumps({'pc_counts': {'0x100': 0, '0x120': 0}}))
    (cp_dir / 'generation-result.json').write_text(json.dumps({
        'status': 'PASS', 'checkpoint': str(cp), 'checkpoint_sha256': sha(cp),
        'harts': 2, 'firmware_sha256': identity['firmware_sha256'], 'W': s}))
    return root


def receipt(case, cycles=100):
    return {'schema_version': 3, 'status': 'REGION_END_REACHED',
            'region': int(case.get('representative') or 0),
            'start_pc': case['S']['pc'], 'start_count': int(case['S']['count']),
            'end_pc': case['E']['pc'], 'end_count': int(case['E']['count']),
            'final_group_difftest_passed': True, 'instruction_interval': INTERVAL,
            'measurement_start_cycle': 20, 'end_cycle': 20+cycles,
            'measured_cycles': cycles, 'warmup_cycles': 15,
            'restore_first_application_cycle': 5,
            'measured_retired_instructions_all': 30,
            'measured_retired_instructions_application_range': 20,
            'cpu_frequency_hz': 0, 'simulated_elapsed_ns': None,
            'measurement_harts': [
                {'hart': h, 'start_all_snapshot': 10, 'end_all_snapshot': 25,
                 'measured_retired_all': 15, 'start_application_snapshot': 4,
                 'end_application_snapshot': 14, 'measured_retired_application_range': 10}
                for h in range(2)]}


def evidence_records(plan, base):
    """Synthetic launch evidence for importer tests; never benchmark results."""
    backend = {'kind': 'emu', 'harts': 2, 'interval': INTERVAL, 'frequency_hz': None}
    for key in ['emu', 'nemu', 'target_config', 'restorer']:
        p = base/key
        p.write_text(key)
        backend[key] = artifact(p)
    preflight = base/'preflight.json'
    preflight.write_text(json.dumps({'status': 'PASS', 'expected_cores': 2, 'emu_cores': 2,
                                    'nemu_supported': True,
                                    'artifacts': {'emu_sha256': backend['emu']['sha256'],
                                                  'nemu_sha256': backend['nemu']['sha256']},
                                    'resolved_images': [c['image'] for c in plan['cases']
                                                        if c['arm'] == 'checkpoint']}))
    backend['preflight'] = artifact(preflight)
    records = []
    for case in plan['cases']:
        path = Path(case['config']['path']).parent
        command = [backend['emu']['path'], '-i', case['image'], '--diff', backend['nemu']['path']]
        if case['arm'] == 'checkpoint':
            command.extend(['-r', backend['restorer']['path']])
        (path/'command.json').write_text(json.dumps(command))
        (path/'environment.json').write_text(json.dumps({'LP_REGION_CONFIG': case['config']['path']}))
        (path/'stdout.log').write_text('synthetic unit test only\n')
        (path/'stderr.log').write_text('')
        r = receipt(case, 110 if case['arm'] == 'checkpoint' else 100)
        Path(case['expected_receipt']).write_text(json.dumps(r))
        record = {'case_id': case['case_id'], 'returncode': 0, 'backend': copy.deepcopy(backend)}
        for key, filename in [('command', 'command.json'), ('environment', 'environment.json'),
                              ('stdout', 'stdout.log'), ('stderr', 'stderr.log'),
                              ('receipt', 'region-end.json')]:
            record[key] = artifact(path/filename)
        records.append(record)
    return records


class RoiPerformanceTests(unittest.TestCase):
    def test_separates_selection_restore_and_combined_error(self):
        metadata = {'a': {'multiplier': 3}, 'b': {'multiplier': 2}}
        result = summarize_cycles(metadata, [1000]*3,
                                  {'a': [200]*3, 'b': [150]*3},
                                  {'a': [220]*3, 'b': [165]*3}, frequency_hz=1000)
        self.assertEqual(result['status'], 'MEASURED')
        self.assertAlmostEqual(result['selection_error']['signed_percent'], -10)
        self.assertAlmostEqual(result['weighted_restore_error']['signed_percent'], 10)
        self.assertAlmostEqual(result['combined_error']['signed_percent'], -1)
        self.assertAlmostEqual(result['checkpoint_estimated_roi_seconds'], .99)
        self.assertEqual(result['full_roi_cycles']['count'], 3)
        self.assertFalse(result['numeric_correctness_validated'])

    def test_thresholds_include_per_region_restore_not_only_mean(self):
        m = {'a': {'multiplier': 1}, 'b': {'multiplier': 1}}
        result = summarize_cycles(m, [200]*3, {'a': [100]*3, 'b': [100]*3},
                                  {'a': [120]*3, 'b': [80]*3},
                                  limits={'selection': 1, 'restore': 5, 'combined': 1})
        self.assertEqual(result['status'], 'FAIL')
        self.assertEqual(result['combined_error']['absolute_percent'], 0)
        self.assertAlmostEqual(result['representatives']['a']['restore_error']['absolute_percent'], 20)

    def test_rejects_missing_repetitions_bad_values_and_extra_representatives(self):
        for full, inplace, checkpoint in [([100], {'a': [100]*3}, {'a': [100]*3}),
             ([100]*3, {}, {'a': [100]*3}),
             ([100]*3, {'a': [100]*3}, {'a': [100]*3, 'x': [100]*3}),
             ([True]*3, {'a': [100]*3}, {'a': [100]*3}),
             ([100]*3, {'a': [0]*3}, {'a': [100]*3})]:
            with self.subTest(full=full, inplace=inplace):
                with self.assertRaises(ValueError):
                    summarize_cycles({'a': {'multiplier': 1}}, full, inplace, checkpoint)

    def test_receipt_checks_shared_cycles_and_snapshots(self):
        case = {'S': marker(0x100), 'E': marker(0x120), 'representative': '0'}
        self.assertEqual(validate_receipt(receipt(case), case, 2)['cycles'], 100)
        for mutate in [lambda x: x.update(measured_cycles=200),
                       lambda x: x.update(start_count=2),
                       lambda x: x.update(final_group_difftest_passed=False),
                       lambda x: x.update(instruction_interval='QEMU before-instruction'),
                       lambda x: x['measurement_harts'][0].update(end_all_snapshot=99)]:
            r = receipt(case); mutate(r)
            with self.assertRaises(ValueError):
                validate_receipt(r, case, 2)

    def test_prepares_three_arms_without_changing_markers(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d); root = fixture_root(base)
            plan = prepare(root, 'demo', base/'suite', repetitions=3)
            self.assertEqual(len(plan['cases']), 9)
            self.assertEqual({c['arm'] for c in plan['cases']}, {'full_roi', 'in_place', 'checkpoint'})
            for c in plan['cases']:
                text = Path(c['config']['path']).read_text()
                self.assertIn('version 3\n', text)
                self.assertIn('start_count 1\n', text)
            result = evaluate(plan, [])
            self.assertEqual(result['status'], 'BLOCKED')
            self.assertEqual(len(result['missing_cases']), 9)
            self.assertFalse(result['performance_accuracy_validated'])
            artifact = Path(plan['cases'][0]['config']['path'])
            artifact.write_text(artifact.read_text()+'changed 1\n')
            with self.assertRaisesRegex(ValueError, 'hash'):
                evaluate(plan, [])

    def test_duplicate_and_unknown_run_ids_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d); plan = prepare(fixture_root(base), 'demo', base/'suite')
            cid = plan['cases'][0]['case_id']
            for records in [[{'case_id': cid}, {'case_id': cid}], [{'case_id': 'unknown'}]]:
                with self.assertRaises(ValueError): evaluate(plan, records)

    def test_complete_evidence_import_and_partial_measurements(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d); plan = prepare(fixture_root(base), 'demo', base/'suite')
            records = evidence_records(plan, base)
            result = evaluate(plan, records)
            self.assertEqual(result['status'], 'MEASURED')
            self.assertAlmostEqual(result['combined_error']['signed_percent'], 10)
            self.assertEqual(result['completed_cases'], 9)
            self.assertEqual(evaluate(plan, records[:-1])['status'], 'BLOCKED')

    def test_rejects_target_change_launch_change_and_receipt_reuse(self):
        for change in ['target', 'launch', 'reuse', 'preflight']:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as d:
                base = Path(d); plan = prepare(fixture_root(base), 'demo', base/'suite')
                records = evidence_records(plan, base)
                if change == 'target':
                    p = base/'other-config'; p.write_text('different cache')
                    records[-1]['backend']['target_config'] = artifact(p)
                elif change == 'launch':
                    p = Path(records[0]['environment']['path'])
                    p.write_text(json.dumps({'LP_REGION_CONFIG': '/wrong/config'}))
                    records[0]['environment'] = artifact(p)
                elif change == 'reuse':
                    records[-1]['receipt'] = records[0]['receipt']
                else:
                    p = Path(records[0]['backend']['preflight']['path'])
                    data = json.loads(p.read_text()); data['status'] = 'UNKNOWN'
                    p.write_text(json.dumps(data))
                    for rec in records: rec['backend']['preflight'] = artifact(p)
                with self.assertRaises(ValueError): evaluate(plan, records)


if __name__ == '__main__':
    unittest.main()
