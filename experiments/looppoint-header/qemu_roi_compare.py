#!/usr/bin/env python3
"""Compare multiplier-extrapolated QEMU effective work with independent full ROI."""
import argparse
from collections import defaultdict
import hashlib,json,math
from pathlib import Path


def compare_weighted_roi(full_roi_work,metadata,samples):
    if not full_roi_work or any(type(n) is not int or n<=0 for n in full_roi_work):raise ValueError('positive complete ROI totals required')
    groups=defaultdict(dict)
    for row in samples:
        key=str(row['representative']);rep=row['rep'];n=row['effective_work']
        if key not in metadata or key in groups[rep] or type(n) is not int or n<=0:raise ValueError('invalid duplicate or unknown representative')
        groups[rep][key]=n
    if not groups:raise ValueError('missing representative replays')
    estimates=[]
    for rep,counts in sorted(groups.items()):
        if set(counts)!=set(metadata):raise ValueError('missing representative replay')
        total=0;parts=[]
        for key,m in metadata.items():
            multiplier=m['multiplier']
            if not isinstance(multiplier,(int,float)) or not math.isfinite(multiplier) or multiplier<=0:raise ValueError('invalid multiplier')
            weighted=counts[key]*multiplier;total+=weighted
            parts.append({'representative':key,'measured_effective_work':counts[key],'multiplier':multiplier,'extrapolated_work':weighted})
        estimates.append({'rep':rep,'estimated_roi_effective_work':total,'components':parts})
    full_mean=sum(full_roi_work)/len(full_roi_work);estimate_mean=sum(d['estimated_roi_effective_work'] for d in estimates)/len(estimates)
    return {'population':'QEMU user/application instruction callbacks minus admitted range/context exclusions',
        'full_roi_effective_work':full_roi_work,'full_roi_mean':full_mean,'replay_estimates':estimates,
        'estimated_roi_mean':estimate_mean,'relative_error_vs_full_roi_mean':estimate_mean/full_mean-1,
        'per_replay_relative_errors':[d['estimated_roi_effective_work']/full_mean-1 for d in estimates],
        'target_cycle_performance_validated':False,'numeric_correctness_validated':False,
        'formula':'sum(representative measured effective work × cluster multiplier); do not multiply cluster weight into this sum again'}


def compare_workload(root,w,*,canonical_repetitions=3):
    root=Path(root);meta_path=root/'clusters'/w/'looppoint.json';replay_path=root/'replay'/w/'summary.json'
    meta=json.loads(meta_path.read_text());replay=json.loads(replay_path.read_text())
    if not replay['endpoint_exit_pass']:raise ValueError('fixed endpoints not validated')
    totals=[];identities=[];inputs=[meta_path,replay_path]
    if canonical_repetitions<1:raise ValueError("positive canonical repetitions required")
    for i in range(canonical_repetitions):
        path=root/'canonical'/w/f'rep-{i:03d}/profile/looppoint-regions.jsonl';inputs.append(path)
        with path.open() as stream:ds=[json.loads(l) for l in stream if l.strip()]
        footers=[d for d in ds if d.get('type')=='complete']
        rs=[d for d in ds if d.get('type')=='region'];total=sum(sum(d['work']) for d in rs)
        if len(footers)!=1 or not footers[0]['roi_end_seen'] or footers[0]['work']!=total:raise ValueError('incomplete full ROI')
        totals.append(total);identities.append(json.loads((path.parent.parent/'identity.json').read_text()))
    fields=['qemu_sha256','firmware_sha256','binary_sha256','filter_map_sha256','sync_operations_sha256','harts','tcg','argv','image_stdin']
    if any({k:d.get(k) for k in fields}!={k:identities[0].get(k) for k in fields} for d in identities):raise ValueError('full ROI identities differ')
    contract=json.loads((root/'run-contract.json').read_text());qemu=Path(contract['qemu'])
    if hashlib.sha256(qemu.read_bytes()).hexdigest()!=identities[0]['qemu_sha256']:raise ValueError('QEMU executable changed')
    for row in replay['results']:
        command=root/'replay'/w/str(row['representative'])/f"rep-{row['rep']:03d}/qemu.command.json"
        if json.loads(command.read_text())[0]!=str(qemu):raise ValueError('replay QEMU differs')
        inputs.append(command)
    result=compare_weighted_roi(totals,meta,replay['results']);result['workload']=w
    result['contract']={k:identities[0].get(k) for k in fields}
    result['independent_full_roi_runs']=canonical_repetitions
    result['sampling_reduction_present']=any(m['multiplier']>1.000001 for m in meta.values())
    result['note']='All representatives currently selected with multiplier1 may cover every region; then this verifies checkpoint segmentation/reassembly, not sampling reduction.'
    result['inputs']={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs}
    output=root/'qemu-roi-comparison'/f'{w}.json';output.parent.mkdir(exist_ok=True);output.write_text(json.dumps(result,indent=2)+'\n')
    return result


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--workloads',nargs='+',required=True);a=p.parse_args()
    for w in a.workloads:
        d=compare_workload(a.root,w);print(json.dumps({'workload':w,'full_roi_mean':d['full_roi_mean'],'extrapolated_mean':d['estimated_roi_mean'],'relative_error':d['relative_error_vs_full_roi_mean'],'sampling_reduction':d['sampling_reduction_present']}))
if __name__=='__main__':main()
