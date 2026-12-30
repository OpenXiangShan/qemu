"""Isolated Ocean-CP header profiling pilot with evidence and endpoint audits."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from collections import Counter

PIPELINE=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch/looppoint-experiments/20261118-splash2-riscv-test')
sys.path.insert(0,str(PIPELINE))
import run_profiles
from splash2_pipeline import qemu_profile_command, workload_specs


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def audit_headers(profile,map_dir):
    header,regions,footer=run_profiles.parse_regions(profile/'looppoint-regions.jsonl')
    summary=json.loads((map_dir/'map-summary.json').read_text())
    headers={row['header_pc'] for row in summary['loop_headers']}
    if sha(summary['binary']) != summary['binary_sha256']:
        raise ValueError('ELF/map identity changed')
    events=[json.loads(line) for line in (profile/'looppoint-loops.jsonl').read_text().splitlines() if line.strip()]
    observed=Counter((x['hart'],x['boundary_pc'],int(x['boundary_count'])) for x in events)
    expected=Counter()
    for index,row in enumerate(regions):
        if row['boundary_mode'] != 'loop-header':
            raise ValueError('mixed boundary modes')
        if index and row['start'] != regions[index-1]['end']:
            raise ValueError('non-contiguous region boundary')
        for which in ('start','end'):
            point=row[which]
            if point['kind']!='pc' or int(point['branch_pc'],16)!=0 or int(point['branch_count'])!=0:
                raise ValueError('header was converted into branch/taken semantics')
            fence=(index==0 and which=='start' and point['pc']==summary['roi_begin']) or (
                index==len(regions)-1 and which=='end' and point['pc']==summary['roi_end'])
            if not fence and point['pc'] not in headers:
                raise ValueError(f'unknown header {point}')
            if not fence and point['header_pc']!=point['pc']:
                raise ValueError('boundary PC differs from header')
        if index<len(regions)-1:
            point=row['end']
            expected[(point['hart'],point['pc'],int(point['count']))]+=1
            if sum(row['work'])<header['interval']:
                raise ValueError('closed before effective-work target')
    if observed!=expected:
        raise ValueError('header boundary event trace mismatch')
    spec=next(x for x in workload_specs(2) if x.name==summary['workload'])
    run_profiles.MAP_ROOT=map_dir.parent
    audit=run_profiles.audit_profile(spec,profile,'loop-header')
    audit['header_boundary_audit']={
        'status':'PASS','static_header_count':len(headers),
        'natural_loop_evidence_count':len(summary['loop_headers']),
        'header_boundaries':sum(expected.values()),
        'roi_fences':2,'all_inner_markers_are_plain_header_pc_count':True,
        'map_sha256':sha(map_dir/'map-summary.json'),
        'dcfg_implemented':False,'timing_accuracy_validated':False}
    (profile/'audit.json').write_text(json.dumps(audit,indent=2)+'\n')
    return audit


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--plugin',type=Path,required=True)
    parser.add_argument('--audit-only',action='store_true')
    parser.add_argument('--workload',default='ocean_cp',choices=[x.name for x in workload_specs(2)])
    args=parser.parse_args()
    root=args.root.resolve(); map_dir=root/'maps'/args.workload
    work=root/'profiles'/args.workload
    if args.audit_only:
        print(json.dumps(audit_headers(work/'profile',map_dir)['header_boundary_audit'],indent=2))
        return
    work.mkdir(parents=True,exist_ok=False)
    spec=next(x for x in workload_specs(2) if x.name==args.workload)
    # Keep the established ROI/filter/build contract; replace only marker input.
    command=qemu_profile_command(run_profiles.QEMU,PIPELINE/'images'/args.workload/'firmware.bin',
                                args.plugin,work/'profile',map_dir,spec)
    command[-1]=command[-1].replace('loop-markers='+str(map_dir/'loop-markers.txt'),
                                  'loop-headers='+str(map_dir/'loop-headers.txt'))+',boundary-mode=loop-header'
    command+=['-serial','file:'+str(work/'uart.log')]
    identity={'qemu':str(run_profiles.QEMU),'qemu_sha256':sha(run_profiles.QEMU),
              'plugin':str(args.plugin.resolve()),'plugin_sha256':sha(args.plugin),
              'firmware_sha256':sha(PIPELINE/'images'/args.workload/'firmware.bin'),
              'binary_sha256':json.loads((map_dir/'map-summary.json').read_text())['binary_sha256'],
              'maps_sha256':sha(map_dir/'map-summary.json'),
              'boundary_mode':'loop-header','harts':2,'argv':list(spec.argv)}
    (work/'identity.json').write_text(json.dumps(identity,indent=2)+'\n')
    (work/'command.json').write_text(json.dumps(command,indent=2)+'\n')
    env=os.environ.copy(); env.pop('LD_PRELOAD',None); env.pop('PYTHONPATH',None)
    start=time.time()
    with (work/'qemu.out').open('w') as out,(work/'qemu.err').open('w') as err:
        proc=subprocess.Popen(command,cwd=work,env=env,stdout=out,stderr=err,start_new_session=True)
        (work/'qemu.pid').write_text(str(proc.pid)+'\n')
        rc=proc.wait()  # User explicitly requested no wall-time limit.
    uart=(work/'uart.log').read_text(errors='replace')
    if rc or f'SPLASH_EXIT workload={args.workload} wait_status=0' not in uart or '[HOOKS] Leaving ROI' not in uart:
        raise ValueError(f'incomplete profile or benchmark failure rc={rc}')
    audit=audit_headers(work/'profile',map_dir)
    result={'status':'PASS','returncode':rc,'wall_seconds':time.time()-start,
            'regions':audit['regions'],'effective_work':audit['effective_instructions_by_hart'],
            'boundary_audit':audit['header_boundary_audit'],'performance_accuracy_validated':False}
    (work/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2),flush=True)


if __name__=='__main__':
    main()
