#!/usr/bin/env python3
"""Prepare three-arm ROI experiments and audit original target-cycle receipts."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
from pathlib import Path
import statistics

INTERVAL = '(start-cycle complete retirement group, end-cycle complete retirement group] across both harts'


def load(path):
    return json.loads(Path(path).read_text())


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def artifact(path, expected=None):
    p = Path(path).resolve()
    digest = sha(p)
    if expected is not None and expected != digest:
        raise ValueError(f'artifact hash mismatch: {p}')
    return {'path': str(p), 'sha256': digest}


def check_artifact(item, verified=None):
    key = (item['path'], item['sha256'])
    if verified is not None and key in verified:
        return
    if artifact(item['path']) != item:
        raise ValueError(f'artifact hash mismatch: {item["path"]}')
    if verified is not None:
        verified.add(key)


def write_json(path, data):
    # Never replace old experiment evidence.
    with Path(path).open('x') as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write('\n')


def positive(value, label):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f'{label} must be positive and finite')
    return value


def integer(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f'{label} must be a nonnegative integer')
    return value


def stats(values):
    if len(values) < 3:
        raise ValueError('at least three independent repetitions required')
    for value in values:
        positive(value, 'cycles')
        integer(value, 'cycles')
    mean = statistics.mean(values)
    return {'count': len(values), 'values': values, 'mean': mean,
            'min': min(values), 'max': max(values),
            'coefficient_of_variation': statistics.stdev(values)/mean}


def error(estimate, reference):
    signed = 100*(estimate/reference-1)
    return {'signed_percent': signed, 'absolute_percent': abs(signed)}


def summarize_cycles(metadata, full_roi, in_place, checkpoint, frequency_hz=None, limits=None):
    if not metadata or set(in_place) != set(metadata) or set(checkpoint) != set(metadata):
        raise ValueError('missing or extra representative measurements')
    if frequency_hz is not None:
        positive(frequency_hz, 'target frequency')
    baseline = stats(full_roi)
    representatives = {}
    natural_total = restored_total = 0
    for rid, item in metadata.items():
        multiplier = positive(item['multiplier'], 'multiplier')
        natural, restored = stats(in_place[rid]), stats(checkpoint[rid])
        if natural['count'] != baseline['count'] or restored['count'] != baseline['count']:
            raise ValueError('repetition counts differ between arms')
        natural_total += multiplier*natural['mean']
        restored_total += multiplier*restored['mean']
        representatives[rid] = {'in_place_cycles': natural, 'checkpoint_cycles': restored,
                                'multiplier': multiplier,
                                'restore_error': error(restored['mean'], natural['mean'])}
    result = {'status': 'MEASURED', 'metric': 'shared target elapsed cycles',
              'full_roi_cycles': baseline, 'representatives': representatives,
              'in_place_estimated_roi_cycles': natural_total,
              'checkpoint_estimated_roi_cycles': restored_total,
              'selection_error': error(natural_total, baseline['mean']),
              'weighted_restore_error': error(restored_total, natural_total),
              'combined_error': error(restored_total, baseline['mean']),
              'frequency_hz': frequency_hz,
              'full_roi_seconds': baseline['mean']/frequency_hz if frequency_hz else None,
              'checkpoint_estimated_roi_seconds': restored_total/frequency_hz if frequency_hz else None,
              'performance_accuracy_validated': False,
              'numeric_correctness_validated': False,
              'note': 'Mean errors and repeat spread; no statistical equivalence claim. Host wall time is not target time.'}
    if limits is not None:
        if set(limits) != {'selection', 'restore', 'combined'}:
            raise ValueError('explicit selection, restore and combined thresholds required')
        for limit in limits.values():
            if type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0:
                raise ValueError('error thresholds must be finite nonnegative percentages')
        passed = (result['selection_error']['absolute_percent'] <= limits['selection'] and
                  result['combined_error']['absolute_percent'] <= limits['combined'] and
                  all(r['restore_error']['absolute_percent'] <= limits['restore']
                      for r in representatives.values()))
        result.update(status='PASS' if passed else 'FAIL', thresholds_percent=limits,
                      performance_accuracy_validated=passed)
    return result


def marker(value):
    if value.get('kind') != 'pc':
        raise ValueError('only plain PC/count markers supported by this experiment')
    pc, count = int(str(value['pc']), 0), int(str(value['count']), 0)
    if pc <= 0 or count <= 0:
        raise ValueError('invalid marker')
    return {'pc': hex(pc), 'count': str(count), 'kind': 'pc'}


def validate_receipt(receipt, case, harts):
    if (receipt.get('schema_version') != 3 or receipt.get('status') != 'REGION_END_REACHED'
            or receipt.get('final_group_difftest_passed') is not True
            or receipt.get('instruction_interval') != INTERVAL):
        raise ValueError('invalid v3 receipt or incompatible boundary semantics')
    for label, prefix in [('S', 'start'), ('E', 'end')]:
        observed = {'pc': receipt[prefix+'_pc'], 'count': str(receipt[prefix+'_count']), 'kind': 'pc'}
        if marker(observed) != case[label]:
            raise ValueError(f'{label} marker mismatch')
    cycles = positive(integer(receipt['measured_cycles'], 'cycles'), 'cycles')
    start = integer(receipt['measurement_start_cycle'], 'start cycle')
    end = integer(receipt['end_cycle'], 'end cycle')
    warmup = integer(receipt['warmup_cycles'], 'warmup cycles')
    origin = integer(receipt['restore_first_application_cycle'], 'first app cycle')
    if end-start != cycles or start-origin != warmup:
        raise ValueError('shared cycle subtraction mismatch')
    hs = receipt.get('measurement_harts', [])
    if len(hs) != harts or {h['hart'] for h in hs} != set(range(harts)):
        raise ValueError('missing or duplicate hart snapshots')
    totals = {'all': 0, 'application_range': 0}
    for hart in hs:
        for kind, snapshot in [('all', 'all'), ('application_range', 'application')]:
            a = integer(hart[f'start_{snapshot}_snapshot'], 'start snapshot')
            b = integer(hart[f'end_{snapshot}_snapshot'], 'end snapshot')
            measured = integer(hart['measured_retired_'+kind], 'retired count')
            if b-a != measured:
                raise ValueError('hart snapshot subtraction mismatch')
            totals[kind] += measured
        if hart['measured_retired_application_range'] > hart['measured_retired_all']:
            raise ValueError('application instructions exceed all instructions')
    for kind, total in totals.items():
        if receipt['measured_retired_instructions_'+kind] != total:
            raise ValueError('hart/global instruction sum mismatch')
    return {'cycles': cycles, 'warmup_cycles': warmup, 'retired_instructions': totals}


def prepare(root, workload, destination, repetitions=3, frequency_hz=None):
    root, destination = Path(root).resolve(), Path(destination).resolve()
    if type(repetitions) is not int or repetitions < 3:
        raise ValueError('at least three repetitions required')
    if frequency_hz is not None:
        positive(integer(frequency_hz, 'frequency'), 'frequency')
    if not workload or Path(workload).name != workload or workload in ('.', '..'):
        raise ValueError('invalid workload name')
    contract_path = root/'run-contract.json'
    contract = load(contract_path)
    profile_path = root/'canonical'/workload/'rep-000/profile/looppoint-regions.jsonl'
    rows = [json.loads(line) for line in profile_path.read_text().splitlines() if line.strip()]
    headers = [r for r in rows if r.get('type') == 'profile']
    regions = [r for r in rows if r.get('type') == 'region']
    complete = [r for r in rows if r.get('type') == 'complete']
    if (len(headers) != 1 or not regions or len(complete) != 1 or
            not complete[0]['roi_end_seen'] or complete[0]['work'] != sum(sum(r['work']) for r in regions)):
        raise ValueError('incomplete canonical ROI')
    header = headers[0]
    identity_path = profile_path.parent.parent/'identity.json'
    identity = load(identity_path)
    if identity['harts'] != 2 or header['harts'] != 2 or contract['harts'] != 2:
        raise ValueError('current metrics backend requires two harts')
    meta_path = root/'clusters'/workload/'looppoint.json'
    metadata = load(meta_path)
    if (not metadata or sum(m['cluster_work'] for m in metadata.values()) != complete[0]['work']
            or sum(m['cluster_region_count'] for m in metadata.values()) != len(regions)):
        raise ValueError('cluster population does not cover canonical ROI')
    for m in metadata.values():
        positive(m['multiplier'], 'multiplier')
        if not math.isclose(m['multiplier'], m['cluster_work']/positive(m['representative_work'], 'work'), rel_tol=1e-12):
            raise ValueError('multiplier differs from frozen work ratio')
    firmware = Path(contract['prior'])/'images'/workload/'firmware.bin'
    exclusions = profile_path.parent.parent/'runtime-map/sync-ranges.tsv'
    operations = Path(identity['source'])/'static-v3'/workload/'sync-operations.tsv'
    artifacts = [artifact(contract_path), artifact(profile_path), artifact(identity_path), artifact(meta_path),
                 artifact(identity['binary'], identity['binary_sha256']),
                 artifact(firmware, identity['firmware_sha256']),
                 artifact(exclusions, identity['filter_map_sha256']),
                 artifact(operations, identity['sync_operations_sha256'])]
    # Inspect all checkpoint targets before creating a partially prepared output.
    targets = {}
    for rid, m in metadata.items():
        cp_id = str(m['checkpoint_region'])
        if cp_id not in targets:
            generation_path = root/'checkpoints'/workload/cp_id/'generation-result.json'
            generation = load(generation_path)
            if generation.get('status') != 'PASS' or generation.get('harts') != 2 or generation['firmware_sha256'] != identity['firmware_sha256']:
                raise ValueError('checkpoint generation identity mismatch')
            cp = artifact(generation['checkpoint'], generation['checkpoint_sha256'])
            sidecar = artifact(cp['path']+'.markers.json')
            artifacts.extend([artifact(generation_path), cp, sidecar])
            counts = {int(k, 0): int(v) for k, v in load(sidecar['path'])['pc_counts'].items()}
            targets[cp_id] = (cp, counts, marker(generation['W']))
        cp, counts, saved_w = targets[cp_id]
        w = marker(m.get('warmup', {}).get('start', m['simulation']['start']))
        s, e = marker(m['simulation']['start']), marker(m['simulation']['end'])
        if w != saved_w or counts.get(int(w['pc'], 0), 0) != int(w['count'])-1:
            raise ValueError('checkpoint W marker/sidecar mismatch')
        for endpoint in (s, e):
            if counts.get(int(endpoint['pc'], 0), 0) >= int(endpoint['count']):
                raise ValueError('S/E already passed at checkpoint')
    destination.mkdir(parents=True, exist_ok=False)
    cases = []

    def add(arm, rid, rep, s, e, image, counts, warmup, w=None):
        case_id = f'{arm}/{rid if rid is not None else "roi"}/rep-{rep:03d}'
        case_dir = destination/case_id
        case_dir.mkdir(parents=True)
        config = {'version': 3, 'region': int(rid) if rid is not None else 0,
                  'app_begin': header['app_begin'], 'app_end': header['app_end'],
                  'warmup_regions': warmup, 'output': str(case_dir/'region-end.json')}
        for prefix, endpoint in [('start', s), ('end', e)]:
            config.update({prefix+'_pc': endpoint['pc'], prefix+'_count': endpoint['count'],
                           prefix+'_baseline': counts.get(int(endpoint['pc'], 0), 0),
                           prefix+'_target': '0x0', prefix+'_kind': 'pc'})
        if frequency_hz:
            config['cpu_frequency_hz'] = frequency_hz
        config_path = case_dir/'region.cfg'
        config_path.write_text(''.join(f'{k} {v}\n' for k, v in config.items()))
        cases.append({'case_id': case_id, 'arm': arm, 'representative': rid,
                      'repetition': rep, 'S': s, 'E': e, 'W': w, 'image': image,
                      'config': artifact(config_path), 'expected_receipt': config['output'],
                      'launch_mode': 'restore_checkpoint' if arm == 'checkpoint' else 'boot_original_image'})

    for rep in range(repetitions):
        add('full_roi', None, rep, marker(regions[0]['start']), marker(regions[-1]['end']),
            str(firmware.resolve()), {}, 0)
        for rid, m in sorted(metadata.items(), key=lambda kv: int(kv[0])):
            s, e = marker(m['simulation']['start']), marker(m['simulation']['end'])
            cp, counts, w = targets[str(m['checkpoint_region'])]
            add('in_place', rid, rep, s, e, str(firmware.resolve()), {}, 0)
            add('checkpoint', rid, rep, s, e, cp['path'], counts, m['warmup_region_count'], w)
    plan = {'schema_version': 1, 'workload': workload, 'source_root': str(root),
            'harts': 2, 'repetitions': repetitions, 'frequency_hz': frequency_hz,
            'interval': INTERVAL, 'metadata': metadata, 'artifacts': artifacts, 'cases': cases,
            'status': 'PREPARED_NOT_MEASURED',
            'required_backend': 'metrics v3 dual-hart target with verified configuration and common preflight',
            'measurement_note': 'in_place intervals are separate natural-prefix runs; no checkpoint restore. No instruction/time substitution.'}
    write_json(destination/'plan.json', plan)
    write_json(destination/'runs.json', [])
    return plan


def validate_backend(contract, plan, case, verified=None):
    if contract.get('kind') != 'emu' or contract.get('harts') != plan['harts'] or contract.get('interval') != INTERVAL:
        raise ValueError('unsupported backend or target interval mismatch')
    if contract.get('frequency_hz') != plan['frequency_hz']:
        raise ValueError('target frequency mismatch')
    for name in ['emu', 'nemu', 'target_config', 'restorer', 'preflight']:
        check_artifact(contract[name], verified)
    admission = load(contract['preflight']['path'])
    if (admission.get('status') != 'PASS' or admission.get('expected_cores') != plan['harts']
            or admission.get('emu_cores') != plan['harts']
            or admission.get('nemu_supported') is not True):
        raise ValueError('target common preflight not passed')
    evidence = admission.get('artifacts', {})
    if evidence.get('emu_sha256') != contract['emu']['sha256'] or evidence.get('nemu_sha256') != contract['nemu']['sha256']:
        raise ValueError('preflight backend hash mismatch')
    if case['arm'] == 'checkpoint':
        admitted = {str(Path(p).resolve()) for p in admission.get('resolved_images', [])}
        if str(Path(case['image']).resolve()) not in admitted:
            raise ValueError('checkpoint not covered by common preflight')
    return {k: contract[k] for k in ['kind', 'harts', 'interval', 'frequency_hz', 'emu', 'nemu', 'target_config', 'restorer']}


def evaluate(plan, runs, limits=None):
    cases = {c['case_id']: c for c in plan['cases']}
    ids = [r['case_id'] for r in runs]
    if len(set(ids)) != len(ids) or not set(ids) <= set(cases):
        raise ValueError('duplicate or unknown measurement case')
    verified = set()
    for item in plan['artifacts']:
        check_artifact(item, verified)
    for case in cases.values():
        check_artifact(case['config'], verified)
    missing = sorted(set(cases)-set(ids))
    collected = {'full_roi': [], 'in_place': defaultdict(list), 'checkpoint': defaultdict(list)}
    reference_contract = None
    receipt_paths = set()
    evidence = []
    measured = []
    for record in sorted(runs, key=lambda r: r['case_id']):
        case = cases[record['case_id']]
        if type(record.get('returncode')) is not int or record['returncode'] != 0:
            raise ValueError('target measurement process failed')
        target = validate_backend(record['backend'], plan, case, verified)
        if reference_contract is not None and target != reference_contract:
            raise ValueError('mixed target configurations')
        reference_contract = target
        for key in ['command', 'environment', 'stdout', 'stderr', 'receipt']:
            check_artifact(record[key]); evidence.append(record[key])
        command, environment = load(record['command']['path']), load(record['environment']['path'])
        if (not isinstance(command, list) or not all(isinstance(v, str) for v in command)
                or target['emu']['path'] not in command or target['nemu']['path'] not in command
                or case['image'] not in command
                or environment.get('LP_REGION_CONFIG') != case['config']['path']):
            raise ValueError('launch evidence does not bind planned image/config/backend')
        if case['arm'] == 'checkpoint' and target['restorer']['path'] not in command:
            raise ValueError('checkpoint command does not bind restorer')
        receipt_path = record['receipt']['path']
        if receipt_path != case['expected_receipt'] or receipt_path in receipt_paths:
            raise ValueError('reused or wrong receipt path')
        receipt_paths.add(receipt_path)
        raw = load(receipt_path)
        data = validate_receipt(raw, case, plan['harts'])
        if raw.get('cpu_frequency_hz', 0) != (plan['frequency_hz'] or 0):
            raise ValueError('receipt frequency mismatch')
        if case['arm'] == 'full_roi':
            collected['full_roi'].append(data['cycles'])
        else:
            collected[case['arm']][case['representative']].append(data['cycles'])
        measured.append({'case_id': case['case_id'], **data})
    if missing:
        result = {'status': 'BLOCKED', 'missing_cases': missing,
                  'performance_accuracy_validated': False, 'numeric_correctness_validated': False,
                  'reason': 'Missing target-cycle measurements; effective-work counts cannot substitute.'}
    else:
        result = summarize_cycles(plan['metadata'], collected['full_roi'], collected['in_place'],
                                  collected['checkpoint'], plan['frequency_hz'], limits)
    result.update(workload=plan['workload'], completed_cases=len(runs), required_cases=len(cases),
                  interval=INTERVAL, target_contract=reference_contract, measurements=measured,
                  evidence=evidence)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('prepare')
    p.add_argument('--root', type=Path, required=True)
    p.add_argument('--workloads', nargs='+', required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--repetitions', type=int, default=3)
    p.add_argument('--frequency-hz', type=int)
    p = sub.add_parser('evaluate')
    p.add_argument('--plan', type=Path, required=True)
    p.add_argument('--runs', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--selection-limit-percent', type=float)
    p.add_argument('--restore-limit-percent', type=float)
    p.add_argument('--combined-limit-percent', type=float)
    args = parser.parse_args()
    if args.command == 'prepare':
        if len(set(args.workloads)) != len(args.workloads):
            parser.error('duplicate workloads')
        args.out.mkdir(parents=True, exist_ok=False)
        def one(w):
            plan = prepare(args.root, w, args.out/w, args.repetitions, args.frequency_hz)
            result = evaluate(plan, [])
            write_json(args.out/w/'comparison.json', result)
            return {'workload': w, 'cases': len(plan['cases']), 'status': result['status']}
        with ThreadPoolExecutor(max_workers=len(args.workloads)) as pool:
            results = list(pool.map(one, args.workloads))
        write_json(args.out/'summary.json', {'status': 'PREPARED_NOT_MEASURED', 'workloads': results})
        for result in results:
            print(json.dumps(result))
    else:
        limits = {k: getattr(args, k+'_limit_percent') for k in ['selection', 'restore', 'combined']}
        if any(v is not None for v in limits.values()) and any(v is None for v in limits.values()):
            parser.error('supply all three thresholds, or omit all')
        result = evaluate(load(args.plan), load(args.runs), limits if limits['selection'] is not None else None)
        result['plan'] = artifact(args.plan)
        result['run_index'] = artifact(args.runs)
        write_json(args.out, result)
        print(json.dumps({k: result[k] for k in ['status', 'completed_cases', 'required_cases']}))
        if result['status'] in ('FAIL', 'BLOCKED'):
            raise SystemExit(2)


if __name__ == '__main__':
    main()
