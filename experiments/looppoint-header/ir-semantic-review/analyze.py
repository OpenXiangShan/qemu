"""Analyze every remaining IR record without writing production maps."""
from collections import Counter, defaultdict
from pathlib import Path
import csv
import hashlib
import json

from semantics import (SSA, call_contract, classify_features, intrinsic_work,
                       local_replay, traversal_evidence)

HERE = Path(__file__).resolve().parent
BASE = HERE.parent.parent
AUDIT = HERE.parent / '20261205-ir-source-coverage-audit-v1'
WORKLOADS = 'barnes cholesky fft fmm lu_cb lu_ncb ocean_cp ocean_ncp radiosity radix raytrace volrend water_nsquared water_spatial'.split()
KINDS = ['COMPUTE', 'SYNC_WAIT_CANDIDATE', 'MIXED', 'SYNC_PROTOCOL',
         'PROGRAM_CONTROL_IO', 'DATA_TRAVERSAL_SEARCH', 'LOCAL_NONPROGRESS', 'UNRESOLVED']


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def dump(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def cycle_phis(rows, ssa):
    return {s['def'] for s in rows if s['kind'] == 'gimple_phi'
            and s.get('def') is not None
            and s['def'] in ssa.ancestors(s.get('uses', []))}


def polling_evidence(record, function, ssa, rows):
    """A structural hypothesis, not an external-writer or synchronization proof."""
    body = set(record['blocks'])
    inside = {s['def'] for s in rows if s.get('def') is not None}
    if any(s.get('is_store') and not (
        s.get('lhs_kind') == 'var_decl' and s.get('declarations') and
        all(d['local'] and not d['parameter'] for d in s['declarations'])) for s in rows):
        return []
    if any(s['kind'] == 'gimple_call' for s in rows):
        return []
    result = []
    for block in function['blocks']:
        if block['index'] not in body or not any(e['target'] not in body for e in block['successors']):
            continue
        for condition in block['statements']:
            if condition['kind'] != 'gimple_cond':
                continue
            dependencies = ssa.ancestors(condition['uses'], True)
            for version in dependencies:
                load = ssa.defs.get(version)
                if not load or load not in rows or not load.get('is_load'):
                    continue
                if load.get('declarations') and all(d['local'] for d in load['declarations']):
                    continue
                # A pointer/list traversal or indexed search is not a fixed-address poll.
                if ssa.ancestors(load.get('value_uses', []), True) & inside:
                    continue
                result.append({'rule': 'INVARIANT_MEMORY_EXIT_PREDICATE_CANDIDATE',
                               'statement': load['id'], 'condition': condition['id'],
                               'obligations': ['external_writer', 'actual_repeated_wait',
                                               'no_useful_work_path', 'memory_aliases']})
    return result


def run(workload):
    old = json.loads((AUDIT / (workload + '.json')).read_text())
    manifest_path = HERE / 'full-ir-v4' / workload / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    assert manifest['status'] == 'OBSERVATION_OBJECT_EQUIVALENCE_PASS'
    functions, byname, by_ir, inputs = {}, defaultdict(list), {}, {}
    inputs[str(manifest_path)] = sha(manifest_path)
    inputs[str(AUDIT / (workload + '.json'))] = sha(AUDIT / (workload + '.json'))
    for artifact in manifest['artifacts']:
        assert sha(artifact['program']) == artifact['program_sha256']
        assert sha(artifact['source']) == artifact['source_sha256']
        assert sha(artifact['old_ir']) == artifact['old_ir_sha256']
        assert sha(artifact['original_object']) == artifact['original_object_sha256']
        assert sha(manifest['binary']) == manifest['binary_sha256']
        assert artifact['allocated_sections_relocations_symbols_equal']
        digest = artifact['old_ir_sha256']
        by_ir[digest] = artifact
        inputs[artifact['program']] = artifact['program_sha256']
        for line in Path(artifact['program']).read_text().splitlines():
            function = json.loads(line)
            key = digest + ':' + function['function']
            assert key not in functions
            rows = [s for b in function['blocks'] for s in b['statements']]
            assert len({s['id'] for s in rows}) == len(rows)
            ssa = SSA(rows)
            functions[key] = {'function': function, 'rows': rows, 'ssa': ssa,
                              'phis': cycle_phis(rows, ssa), 'digest': digest,
                              'program': artifact['program']}
            byname[function['function']].append(key)

    evidence, local, calls, summaries = {}, {}, {}, {}

    def add(key, kind, item):
        token = key + ':' + str(item['statement']) + ':' + kind + ':' + item['rule']
        evidence[token] = dict(item, function_key=key, feature=kind)
        local[key][kind].add(token)

    categories = ('work', 'wait', 'sync', 'io', 'unexplained')
    for key, facts in functions.items():
        local[key] = {k: set() for k in categories}
        calls[key] = []
        if facts['function']['function'].startswith('__lp_sync_barrier_') and any(
            r['function'] == facts['function']['function'] and
            r['known_generated_barrier_operation'] for r in old['records']):
            add(key, 'wait', {'rule': 'BUILD_LEDGER_BARRIER_PROTOCOL',
                             'statement': facts['rows'][0]['id']})
            add(key, 'sync', {'rule': 'BUILD_LEDGER_BARRIER_PROTOCOL',
                             'statement': facts['rows'][0]['id']})
            continue
        for item in intrinsic_work(facts['rows'], facts['ssa'], facts['phis']):
            add(key, 'work', item)
        for statement in facts['rows']:
            if statement['kind'] != 'gimple_call':
                continue
            contract = call_contract(statement)
            if contract == 'wait':
                add(key, 'wait', {'rule': 'KNOWN_WAIT_API', 'statement': statement['id']})
                add(key, 'sync', {'rule': 'KNOWN_WAIT_API', 'statement': statement['id']})
            elif contract == 'sync':
                add(key, 'sync', {'rule': 'KNOWN_SYNC_API', 'statement': statement['id']})
            elif contract in ('io', 'control'):
                add(key, 'io', {'rule': 'KNOWN_' + contract.upper() + '_API', 'statement': statement['id']})
            elif contract in ('math', 'memory'):
                pass
            else:
                name = statement.get('callee')
                same_tu = facts['digest'] + ':' + str(name)
                matches = [same_tu] if same_tu in functions else byname.get(name, [])
                if len(matches) == 1:
                    calls[key].append((statement['id'], matches[0]))
                else:
                    add(key, 'unexplained', {'rule': 'UNRESOLVED_CALL', 'statement': statement['id'],
                        'callee': name, 'expression': statement.get('call_expression'),
                        'internal_name': statement.get('internal_name'),
                        'matching_definitions': matches})

    loop_data = {}
    for record in old['records']:
        digest = record['ir_record_id'].split(':')[0]
        key = digest + ':' + record['function']
        facts = functions[key]
        body = set(record['blocks'])
        assert body <= {b['index'] for b in facts['function']['blocks']}
        rows = [s for b in facts['function']['blocks'] if b['index'] in body for s in b['statements']]
        replay = local_replay(rows, facts['ssa'])
        waits = [] if replay else polling_evidence(record, facts['function'], facts['ssa'], rows)
        if record['old_ir_poll_candidate']:
            waits.append({'rule': 'HISTORICAL_COMPILER_POLL_CANDIDATE', 'statement': rows[0]['id']})
        loop_data[record['ir_record_id']] = (key, rows, replay, waits)
        for item in waits:
            add(key, 'wait', item)
    # Monotone call-graph propagation. Origins remain available for inspection.
    summaries = {k: {c: set(v) for c, v in values.items()} for k, values in local.items()}
    rounds = 0
    while True:
        changed = False
        rounds += 1
        for key in functions:
            for _, target in calls[key]:
                for category in categories:
                    size = len(summaries[key][category])
                    summaries[key][category].update(summaries[target][category])
                    changed |= size != len(summaries[key][category])
        if not changed:
            break
        assert rounds < 1000

    output, excluded = [], []
    for record in old['records']:
        if record['old_ir_poll_candidate'] or record['known_generated_barrier_operation']:
            excluded.append({'ir_record_id': record['ir_record_id'],
                             'old_poll': record['old_ir_poll_candidate'],
                             'build_barrier': record['known_generated_barrier_operation']})
            continue
        key, rows, replay, waits = loop_data[record['ir_record_id']]
        facts = functions[key]
        ids = {s['id'] for s in rows}
        features = {c: set() for c in categories}
        # Intrinsic evidence is limited to this body; callee summaries are separately linked.
        for category in categories:
            for token in local[key][category]:
                if evidence[token]['statement'] in ids:
                    features[category].add(token)
        resolved_calls = []
        for statement, target in calls[key]:
            if statement in ids:
                resolved_calls.append({'statement': statement, 'target_function_key': target})
                for category in categories:
                    features[category].update(summaries[target][category])
        # Indexed-write evidence requires an induction phi within this loop body.
        features['work'] = {t for t in features['work'] if
            evidence[t]['function_key'] != key or
            evidence[t]['rule'] != 'ITERATION_INDEXED_DATA_WRITE' or
            set(evidence[t].get('index_phis', [])) & {s['def'] for s in rows if s['kind'] == 'gimple_phi'}}
        phis = facts['phis'] & {s['def'] for s in rows if s['kind'] == 'gimple_phi'}
        features['traversal'] = traversal_evidence(rows, facts['ssa'], phis)
        features['state_updates'] = [s['id'] for s in rows if s.get('is_store') and not (
            s.get('lhs_kind') == 'var_decl' and s.get('declarations') and
            all(d['local'] and not d['parameter'] for d in s['declarations']))]
        features['local_nonprogress'] = replay
        features['wait_is_protocol'] = any(evidence[t]['rule'] in (
            'KNOWN_WAIT_API', 'BUILD_LEDGER_BARRIER_PROTOCOL',
            'HISTORICAL_COMPILER_POLL_CANDIDATE') for t in features['wait'])
        decision = classify_features(features)
        no_work_wait = bool(features['wait']) and not features['work']
        if no_work_wait and decision['type'] == 'UNRESOLVED':
            review_reason = 'WAIT_EVIDENCE_BUT_UNRESOLVED_CALLEES'
        elif decision['type'] == 'UNRESOLVED' and not features['unexplained']:
            review_reason = 'CONTROL_OR_MEMORY_EFFECT_NEEDS_STRONGER_SEMANTICS'
        elif decision['type'] == 'UNRESOLVED':
            review_reason = 'UNRESOLVED_CALLEE_EFFECTS'
        else:
            review_reason = None
        output.append({
            'ir_record_id': record['ir_record_id'],
            'normalized_header_key': record['normalized_header_key'],
            'function_key': key, 'function': record['function'],
            'header_bb': record['header_bb'], 'latch_bb': record['latch_bb'],
            'blocks': record['blocks'], 'statement_ids': sorted(ids),
            'program': facts['program'], 'program_sha256': sha(facts['program']),
            **decision,
            'scope': 'STATIC_REVIEW_NOT_DYNAMIC_WAIT_PROOF',
            'evidence': {c: sorted(features[c]) for c in categories},
            'resolved_calls': resolved_calls, 'local_nonprogress': replay,
            'traversal_evidence': features['traversal'],
            'state_update_statements': features['state_updates'],
            'wait_is_protocol': features['wait_is_protocol'],
            'body_inventory': {k: [s['id'] for s in rows if predicate(s)] for k, predicate in (
                ('loads', lambda s: s.get('is_load')),
                ('stores', lambda s: s.get('is_store')),
                ('calls', lambda s: s['kind'] == 'gimple_call'),
                ('conditions', lambda s: s['kind'] == 'gimple_cond'),
                ('volatile_operations', lambda s: s.get('volatile')))},
            'unresolved_reason': review_reason,
            'source_locations': record['source_locations'],
            'old_rejections': record['rejections'],
            'related_machine_loops': record['related_machine_loops'],
            'machine_correspondence': 'SOURCE_OVERLAP_NAVIGATION_ONLY',
            'required_dynamic_checks': ['episode_and_path_capture', 'register_and_load_dependency',
                'own_and_peer_writes', 'result_side_effects', 'predicate_exit_causality']
                if features['wait'] or replay or review_reason else [],
        })
    filters = old['summary']['protected_final_filter']
    protected = {filters['path']: filters['sha256']}
    final = Path(filters['path']).parent
    for path in final.glob('*'):
        if path.is_file():
            protected[str(path)] = sha(path)
    counts = Counter(r['type'] for r in output)
    result = {'workload': workload, 'scope': 'STATIC_SEMANTIC_REVIEW_ONLY',
        'total': len(output), 'raw_backedge_records': True,
        'distinct_header_keys': len({r['normalized_header_key'] for r in output}),
        'counts': {k: counts[k] for k in KINDS},
        'feature_counts': {k: sum(r[k] for r in output) for k in (
            'has_work_evidence', 'has_wait_evidence', 'has_sync_evidence', 'has_io_evidence')},
        'unresolved_reasons': dict(Counter(r['unresolved_reason'] for r in output if r['unresolved_reason'])),
        'call_graph_fixed_point_rounds': rounds,
        'excluded': excluded, 'inputs': inputs, 'protected_files': protected,
        'records': output, 'evidence_index': evidence,
        'function_summaries': {k: {c: sorted(v) for c, v in values.items()} for k, values in summaries.items()}}
    dest = HERE / 'results'
    dest.mkdir(exist_ok=True)
    dump(dest / (workload + '.json'), result)
    print(json.dumps({'workload': workload, 'total': len(output), 'counts': result['counts']}), flush=True)
    return result


def main():
    results = [run(workload) for workload in WORKLOADS]
    totals = {kind: sum(r['counts'][kind] for r in results) for kind in KINDS}
    assert sum(totals.values()) == 1740
    summary = {'scope': 'STATIC_REVIEW_NOT_DYNAMIC_PROOF', 'total': 1740,
        'counts': totals, 'distinct_header_keys': sum(r['distinct_header_keys'] for r in results),
        'excluded_old_poll': sum(sum(e['old_poll'] for e in r['excluded']) for r in results),
        'excluded_build_barrier': sum(sum(e['build_barrier'] for e in r['excluded']) for r in results),
        'workloads': [{k: r[k] for k in ('workload', 'total', 'counts', 'feature_counts', 'unresolved_reasons')}
                      for r in results],
        'scripts': {p.name: sha(p) for p in [HERE / 'semantics.py', HERE / 'analyze.py', HERE / 'full_ir.cc', HERE / 'collect.py']},
        'results': {r['workload']: sha(HERE / 'results' / (r['workload'] + '.json')) for r in results}}
    dump(HERE / 'summary.json', summary)
    columns = ['workload', 'ir_record_id', 'function', 'header_bb', 'latch_bb', 'type',
               'has_work_evidence', 'has_wait_evidence', 'has_sync_evidence', 'unresolved_reason',
               'source_file', 'source_line', 'source_text', 'evidence_rules', 'unknown_calls']
    with (HERE / 'classification.tsv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, delimiter='\t', extrasaction='ignore')
        writer.writeheader()
        for result in results:
            for record in result['records']:
                row = dict(record, workload=result['workload'])
                source = next((s for s in row['source_locations'] if s.get('text', '').strip()), {})
                row.update(source_file=source.get('file'), source_line=source.get('line'),
                           source_text=source.get('text'))
                row['evidence_rules'] = ','.join(sorted({result['evidence_index'][t]['rule']
                    for category in row['evidence'].values() for t in category} |
                    {e['rule'] for e in row['traversal_evidence']}))
                row['unknown_calls'] = ','.join(sorted({str(result['evidence_index'][t].get('callee') or
                    result['evidence_index'][t].get('expression')) for t in row['evidence']['unexplained']}))
                writer.writerow(row)
    dump(HERE / 'review-queue.json', {'scope': 'NO_FILTER_AUTHORIZATION', 'records': [
        dict(r, workload=result['workload']) for result in results for r in result['records']
        if r['type'] in ('UNRESOLVED', 'LOCAL_NONPROGRESS', 'SYNC_WAIT_CANDIDATE', 'MIXED')
        or r['has_wait_evidence']]})
    print(json.dumps(totals), flush=True)


if __name__ == '__main__':
    main()
