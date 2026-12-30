#!/usr/bin/env python3
"""Launch prepared ROI cycle experiments using an explicitly admitted backend."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import subprocess
import time

from batch_resources import capacity_slot
from roi_performance import (artifact, check_artifact, evaluate, load,
                             prepare, validate_backend, write_json)


def run_suite(plan, launch, out, workers=None):
    out = Path(out).resolve()
    backend = launch['backend']
    cases = plan['cases']
    if not cases:
        raise ValueError('empty experiment plan')
    if workers is not None and (type(workers) is not int or workers <= 0):
        raise ValueError('workers must be positive')
    argv = launch['argv']
    extra = launch['checkpoint_args']
    environment = launch.get('environment', {})
    if (not isinstance(argv, list) or not argv or not isinstance(extra, list)
            or not all(isinstance(s, str) for s in argv+extra)
            or not isinstance(environment, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in environment.items())):
        raise ValueError('launch argv/environment must be structured strings')
    # All admission and integrity checks happen before files or child processes.
    verified = set()
    for item in plan['artifacts']:
        check_artifact(item, verified)
    commands = {}
    for case in cases:
        validate_backend(backend, plan, case, verified)
        check_artifact(case['config'], verified)
        directory = Path(case['config']['path']).parent
        if any((directory/name).exists() for name in
               ['command.json', 'environment.json', 'stdout.log', 'stderr.log', 'region-end.json']):
            raise FileExistsError(f'case has prior execution evidence: {directory}')
        substitutions = {k: backend[k]['path'] for k in ['emu', 'nemu', 'restorer', 'target_config']}
        substitutions.update(image=case['image'], config=case['config']['path'], case_dir=str(directory))
        command = [word.format_map(substitutions) for word in argv]
        if case['arm'] == 'checkpoint':
            command += [word.format_map(substitutions) for word in extra]
        required = [backend['emu']['path'], backend['nemu']['path'], case['image']]
        if case['arm'] == 'checkpoint':
            required.append(backend['restorer']['path'])
        if not all(item in command for item in required):
            raise ValueError('launch command must explicitly bind image, EMU, NEMU and checkpoint restorer')
        commands[case['case_id']] = command
    out.mkdir(parents=True, exist_ok=False)
    write_json(out/'launch.json', launch)
    write_json(out/'plan.json', plan)
    results = []

    def one(case):
        directory = Path(case['config']['path']).parent
        command = commands[case['case_id']]
        actual_environment = {**environment, 'LP_REGION_CONFIG': case['config']['path']}
        write_json(directory/'command.json', command)
        write_json(directory/'environment.json', actual_environment)
        child_error = None
        with capacity_slot(os.environ.get('LP_EMU_SLOT_DIR'), int(os.environ.get('LP_EMU_SLOTS', '1'))):
            started = time.time()
            with (directory/'stdout.log').open('x') as stdout, (directory/'stderr.log').open('x') as stderr:
                try:
                    child = subprocess.Popen(command, cwd=directory,
                                             env={**os.environ, **actual_environment},
                                             stdout=stdout, stderr=stderr, start_new_session=True)
                    (directory/'target.pid').write_text(str(child.pid)+'\n')
                    returncode = child.wait()
                except OSError as exc:
                    returncode = -1
                    child_error = str(exc)
                    stderr.write(child_error+'\n')
        record = {'case_id': case['case_id'], 'backend': backend, 'returncode': returncode,
                  'host_wall_seconds': time.time()-started,
                  'host_wall_time_is_target_time': False, 'launch_error': child_error}
        for key, filename in [('command', 'command.json'), ('environment', 'environment.json'),
                              ('stdout', 'stdout.log'), ('stderr', 'stderr.log')]:
            record[key] = artifact(directory/filename)
        if Path(case['expected_receipt']).is_file():
            record['receipt'] = artifact(case['expected_receipt'])
        else:
            record['measurement_error'] = 'target did not emit the planned v3 receipt'
        write_json(directory/'execution.json', record)
        return record

    with (out/'runs.jsonl').open('x') as journal:
        with ThreadPoolExecutor(max_workers=workers or len(cases)) as pool:
            futures = {pool.submit(one, case): case['case_id'] for case in cases}
            for future in as_completed(futures):
                try:
                    record = future.result()
                except Exception as exc:
                    record = {'case_id': futures[future], 'returncode': -1, 'launch_error': repr(exc)}
                results.append(record)
                journal.write(json.dumps(record, allow_nan=False)+'\n')
                journal.flush()
                print(json.dumps({'case_id': record['case_id'], 'returncode': record['returncode']}), flush=True)
    write_json(out/'runs.json', sorted(results, key=lambda r: r['case_id']))
    return results


def continue_workload(root, workload, backend_path=None):
    """Advance a new pipeline workload after QEMU checks, without a batch barrier."""
    destination = Path(root)/'roi-performance'/workload
    backend = load(backend_path) if backend_path is not None else None
    frequency = backend['backend']['frequency_hz'] if backend is not None else None
    plan = prepare(root, workload, destination, frequency_hz=frequency)
    if backend is None:
        result = evaluate(plan, [])
        result['status'] = 'BLOCKED_TARGET_BACKEND'
    else:
        records = run_suite(plan, backend, destination/'execution')
        result = evaluate(plan, records)
    result['plan'] = str(destination/'plan.json')
    write_json(destination/'comparison.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--backend', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--workers', type=int)
    args = parser.parse_args()
    plan = load(args.plan)
    records = run_suite(plan, load(args.backend), args.out, args.workers)
    try:
        result = evaluate(plan, records)
    except (ValueError, KeyError, OSError) as exc:
        result = {'status': 'FAIL', 'reason': str(exc), 'performance_accuracy_validated': False}
    result['plan'] = artifact(args.plan)
    result['launch_spec'] = artifact(args.backend)
    write_json(args.out/'comparison.json', result)
    if result['status'] in ['FAIL', 'BLOCKED']:
        raise SystemExit(2)


if __name__ == '__main__':
    main()
