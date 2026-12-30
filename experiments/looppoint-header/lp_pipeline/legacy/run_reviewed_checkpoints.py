#!/usr/bin/env python3
"""Generate and restore only workloads with actual read-only review receipts."""
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import json
import fcntl
from pathlib import Path
import shutil
import sys
import types
from lp_pipeline.legacy.run_four_layer_batch import QEMU,BASE,load,dump,sha
from lp_pipeline.legacy import checkpoint_pilot as checkpoint_pilot
from lp_pipeline.legacy import prepare_wse as prepare_wse
import validate_representatives
from splash2_pipeline import workload_specs, qemu_restore_command
checkpoint_pilot.gen.QEMU=QEMU
checkpoint_pilot.gen.RESTORER=BASE/'looppoint-experiments/20261120-splash2-loop-header-all/boot/restorer-fpstate-msip.bin'


def run_workload(root,w):
    locks=root/'checkpoint-locks';locks.mkdir(exist_ok=True)
    with (locks/f'{w}.lock').open('a+') as lease:
        fcntl.flock(lease.fileno(),fcntl.LOCK_EX)
        return _run_workload(root,w)


def _run_workload(root,w):
    review=load(root/'reviews'/f'{w}.json')
    if review['status']!='PASS_WITH_LIMITATIONS' or review['map_modified_by_review']:
        raise ValueError('read-only review gate not passed')
    cluster=load(root/'clusters'/w/'looppoint.json');targets={}
    for rep in cluster.values():
        marker=(rep.get('warmup') or {}).get('start',rep['simulation']['start'])
        targets[str(rep['checkpoint_region'])]=marker
    results=[]
    for rid,marker in targets.items():
        saved=root/'checkpoints'/w/rid/'restore-result.json'
        if saved.exists():result=load(saved)
        elif (root/'checkpoints'/w/rid/'generation-result.json').exists():
            work=root/'checkpoints'/w/rid
            cp=Path(load(work/'generation-result.json')['checkpoint'])
            cmd=qemu_restore_command(QEMU,cp,checkpoint_pilot.gen.RESTORER,work/'restore.uart',2)
            rc=checkpoint_pilot.run(cmd,work,'restore')
            uart=(work/'restore.uart').read_text(errors='replace');text=(work/'restore.out').read_text(errors='replace')
            good=rc==0 and f'SPLASH_EXIT workload={w} wait_status=0' in uart and 'Hit GOOD TRAP' in text and 'Hit BAD TRAP' not in text
            result={'status':'NORMAL_EXIT_PASS' if good else 'FAIL','checkpoint':str(cp),'returncode':rc,
                'normal_exit':good,'good_trap':good,'numeric_output_equivalence_validated':False,
                'restorer_sha256':sha(checkpoint_pilot.gen.RESTORER)}
            dump(saved,result)
        else:result=checkpoint_pilot.one(root,w,rid,marker,'single',root/'images')
        identity_path=root/'checkpoints'/w/rid/'identity.json';identity=load(identity_path)
        identity.update(restorer_sha256=sha(checkpoint_pilot.gen.RESTORER),binary_sha256=load(root/'images'/w/'image.json')['binary_sha256'],
          firmware_sha256=sha(root/'images'/w/'firmware.bin'),runtime_policy_sha256=sha(root/'final'/w/'runtime-policy.json'),
          cluster_metadata_sha256=sha(root/'clusters'/w/'looppoint.json'))
        dump(identity_path,identity);results.append(result)
    if any(x['status'] not in ['NORMAL_EXIT_PASS','OUTPUT_ORACLE_PASS'] for x in results):raise ValueError('restore failed')
    md=root/'maps'/w
    for name in ['static-blocks.tsv']:
        shutil.copy2(root/'static-v3'/w/name,md/name)
    shutil.copy2(root/'final'/w/'filter-ranges.tsv',md/'sync-ranges.tsv')
    shutil.copy2(root/'canonical'/w/'rep-000/identity.json',root/'profiles'/w/'identity.json')
    if not (root/'wse-configs'/w/'summary.json').exists():prepare_wse.prepare(root,w)
    records=load(root/'wse-configs'/w/'summary.json')['records'];validated=[]
    args=types.SimpleNamespace(qemu=QEMU,plugin=root/'tools/libvalidate-region-context.so',
        restorer=checkpoint_pilot.gen.RESTORER,repetitions=2,tcg='single',validation_subdir='representative-validation-context')
    for record in records:
        path=root/'representative-validation-context'/w/str(record['representative'])/'validation.json'
        if path.exists():assessment=load(path)['assessment']
        else:_,assessment=validate_representatives.validate_one(root,w,record,args)
        validated.append({'representative':record['representative'],'endpoint_order':assessment['endpoint_order'],
            'normal_exit':assessment['normal_exit'],'work_screen':assessment['work_screen'],
            'screening_status':assessment['screening_status']})
    summary={'workload':w,'unique_checkpoints':len(targets),'representatives':len(records),
        'status':'QEMU_RESTORE_AND_ENDPOINT_PASS' if all(x['screening_status']=='PASS' for x in validated) else 'FAIL',
        'representative_checks':validated,'numeric_equivalence':'NOT_VALIDATED',
        'performance_accuracy':'NOT_VALIDATED','context_filtered_work_replay':'MEASURED_WITH_SHARED_OPERATION_OBSERVER'}
    dump(root/'checkpoint-workloads'/f'{w}.json',summary);return summary


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--only',nargs='+',required=True);p.add_argument('--workers',type=int,default=14);a=p.parse_args()
    failed=False
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        jobs={ex.submit(run_workload,a.root,w):w for w in a.only}
        for f in as_completed(jobs):
            try:r=f.result()
            except Exception as e:r={'workload':jobs[f],'status':'FAIL','error':repr(e)};dump(a.root/'checkpoint-workloads'/f'{jobs[f]}.json',r)
            failed |= r.get('status')=='FAIL'
            print(json.dumps(r),flush=True)
    if failed:raise SystemExit(1)
if __name__=='__main__':main()
