#!/usr/bin/env python3
"""Read receipts and independently reconcile the current four-layer library."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
from collections import Counter


def load(p):return json.loads(Path(p).read_text())
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def summarize(root):
    workloads=[];rows=[];categories=['M/S','U_SYNC','U_KEEP_UNCLASSIFIED','U_OUTSIDE_APP','PRIVILEGE_UNKNOWN']
    for build in sorted((root/'build-evidence').glob('*/manifest.json')):
        w=build.parent.name;manifest=load(build)
        if sha(manifest['binary'])!=manifest['binary_sha256']:raise ValueError('ELF changed')
        image=load(root/'images'/w/'image.json')
        if image['binary_sha256']!=manifest['binary_sha256'] or sha(root/'images'/w/'firmware.bin')!=image['firmware_sha256']:
            raise ValueError('image contract mismatch')
        x={'workload':w,'source_barrier_operations':len(manifest['operations']),
           'unfiltered_complete':len(list((root/'dynamic'/w).glob('rep-*/result.json'))),
           'apply_complete':len(list((root/'apply'/w).glob('rep-*/result.json')))}
        cp_results=[]
        for p in (root/'checkpoints'/w).glob('*/restore-result.json'):
            d=load(p);cp=Path(d['checkpoint']);generation=load(p.parent/'generation-result.json')
            if not cp.is_file() or sha(cp)!=generation['checkpoint_sha256']:raise ValueError('checkpoint hash mismatch')
            uart=(p.parent/'restore.uart').read_text(errors='replace');stdout=(p.parent/'restore.out').read_text(errors='replace')
            passed=d['returncode']==0 and f'SPLASH_EXIT workload={w} wait_status=0' in uart and 'Hit GOOD TRAP' in stdout and 'Hit BAD TRAP' not in stdout
            cp_results.append(passed)
        x.update(checkpoints_restored=len(cp_results),restore_pass=sum(cp_results),restore_failed=len(cp_results)-sum(cp_results))
        cluster=root/'clusters'/w/'looppoint.json'
        profile=root/'canonical'/w/'rep-000/profile/looppoint-regions.jsonl'
        if cluster.exists() and profile.exists():
            meta=load(cluster);regions={}
            for l in profile.open():
                d=json.loads(l)
                if d.get('type')=='region':regions[d['index']]=d
            weights=sum(r['cluster_weight'] for r in meta.values())
            if abs(weights-1)>1e-8:raise ValueError('cluster weights do not reconcile')
            totals=Counter()
            for region in regions.values():
                d=region['instruction_distribution'];n=d['TOTAL_GUEST_CALLBACKS']
                if sum(d[k] for k in categories)!=n:raise ValueError('instruction categories do not reconcile')
                if sum(region['bbv'].values())!=sum(region['work']):raise ValueError('BBV/work mismatch')
                totals.update(d)
            for rid,m in meta.items():
                d=regions[m['profile_index']]['instruction_distribution'];n=d['TOTAL_GUEST_CALLBACKS']
                if d['APP_EFFECTIVE']!=m['representative_work']:raise ValueError('representative work mismatch')
                row={'workload':w,'representative':rid,'cluster_weight_pct':100*m['cluster_weight'],'multiplier':m['multiplier'],'total_guest_callbacks':n}
                for k in categories:row[k+'_count']=d[k];row[k+'_pct']=100*d[k]/n
                rows.append(row)
            x.update(regions=len(regions),representatives=len(meta),unique_checkpoints_expected=len({m['checkpoint_region'] for m in meta.values()}),
                roi_category_pct={k:100*totals[k]/totals['TOTAL_GUEST_CALLBACKS'] for k in categories})
            receipts=[];work_screens=Counter()
            for p in (root/'representative-validation-context'/w).glob('*/validation.json'):
                d=load(p)
                work_screens[d['assessment']['work_screen']]+=1
                for run in d['runs']:
                    paths=run['files'];obs=load(paths['observation']['path']);events=obs['events']
                    starts=[i for i,e in enumerate(events) if e['kind']=='S'];ends=[i for i,e in enumerate(events) if e['kind']=='E']
                    good=run['returncode']==0 and len(starts)==len(ends)==1 and starts[0]<ends[0]
                    good &= 'Hit GOOD TRAP' in Path(paths['stdout']['path']).read_text(errors='replace')
                    good &= f'SPLASH_EXIT workload={w} wait_status=0' in Path(paths['uart']['path']).read_text(errors='replace')
                    scope=Path(paths['observation']['path']).parent/'sync-events.jsonl'
                    last=None
                    for line in scope.open():last=json.loads(line)
                    good &= bool(last and last['event']=='COMPLETE' and last['missing_registers']==last['protocol_conflicts']==last['open_scopes_at_exit']==0)
                    receipts.append(good)
            x.update(context_endpoint_replays=len(receipts),context_endpoint_replays_pass=sum(receipts),representative_work_screen=dict(work_screens))
            x['stage']='QEMU_VALIDATED' if x['restore_pass']==x['unique_checkpoints_expected'] and len(receipts)==len(meta)*2 and all(receipts) else 'CLUSTERED_VALIDATION_RUNNING'
        else:x['stage']='MAP_PROFILES_RUNNING'
        workloads.append(x)
    summary={'status':'QEMU_RESTORE_AND_ENDPOINT_PASS' if len(workloads)==14 and all(x['stage']=='QEMU_VALIDATED' for x in workloads) else 'RUNNING',
        'workloads':workloads,'regions':sum(x.get('regions',0) for x in workloads),
        'representatives':sum(x.get('representatives',0) for x in workloads),
        'unique_checkpoints_expected':sum(x.get('unique_checkpoints_expected',0) for x in workloads),
        'restore_pass':sum(x['restore_pass'] for x in workloads),
        'context_endpoint_replays_pass':sum(x.get('context_endpoint_replays_pass',0) for x in workloads),
        'numeric_output_equivalence':'NOT_VALIDATED','target_performance_accuracy':'NOT_VALIDATED',
        'scope':'same-build source/compiler/ELF maps and QEMU restored endpoint checks; no universal sync completeness claim'}
    (root/'validation-summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    if rows:
        with (root/'representative-instruction-distribution.csv').open('w',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    return summary


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);a=p.parse_args();s=summarize(a.root)
    print(json.dumps({k:v for k,v in s.items() if k!='workloads'},indent=2))
    for w in s['workloads']:print(w['workload'],w['stage'],w['restore_pass'],w.get('context_endpoint_replays_pass',0))
if __name__=='__main__':main()
