"""Generate fresh header W checkpoints and smoke-restore each to normal exit.

Run one W target per source replay: avoids coupling consecutive save rendezvous.
Does not change targets or insert application barriers. No wall-time limit.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import os
from batch_resources import capacity_slot
import json
from pathlib import Path
import subprocess
import sys
import time

PIPELINE=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch/looppoint-experiments/20261118-splash2-riscv-test')
sys.path.insert(0,str(PIPELINE))
from splash2_pipeline import qemu_checkpoint_command,qemu_restore_command
import generate_checkpoints_all as gen


def write(path,obj):
    path.write_text(json.dumps(obj,indent=2)+'\n')


def run(command,work,prefix):
    write(work/(prefix+'.command.json'),command)
    with (work/(prefix+'.out')).open('w') as out,(work/(prefix+'.err')).open('w') as err:
        proc=subprocess.Popen(command,cwd=work,stdout=out,stderr=err,start_new_session=True)
        (work/(prefix+'.pid')).write_text(str(proc.pid)+'\n')
        return proc.wait()


def one(root,workload,rid,marker,checkpoint_tcg='single',firmware_root=PIPELINE/'images'):
    work=root/'checkpoints'/workload/rid
    work.mkdir(parents=True,exist_ok=False)
    target=work/'target.tsv'
    target.write_text(f"{rid}\t{marker['pc']}\t{marker['count']}\tpc\n")
    write(work/'identity.json',{'checkpoint_region':rid,'W':marker,
        'boundary_mode':'loop-header','target_conversion':'none','checkpoint_tcg':checkpoint_tcg,
        'qemu_sha256':gen.sha256(gen.QEMU),'restorer_sha256':gen.sha256(gen.RESTORER)})
    start=time.time()
    cmd=qemu_checkpoint_command(gen.QEMU,Path(firmware_root)/workload/'firmware.bin',target,
                               work/'generated',f'splash2-{workload}','looppoint',work/'generate.uart',2)
    cmd=[f'tcg,thread={checkpoint_tcg}' if x=='tcg,thread=multi' else x for x in cmd]
    rc=run(cmd,work,'generate')
    cp=work/'generated/looppoint'/f'splash2-{workload}'/rid/f'_{rid}_1.zstd'
    if rc or not cp.is_file():
        raise ValueError(f'W checkpoint generation failed region={rid} rc={rc}')
    side=Path(str(cp)+'.markers.json')
    counts=json.loads(side.read_text())['pc_counts']
    if int(counts.get(marker['pc'],0))!=int(marker['count'])-1:
        raise ValueError('header sidecar baseline is not pre-instruction count')
    if f'LoopPoint checkpoint saved for region {rid}' not in (work/'generate.err').read_text():
        raise ValueError('save receipt missing')
    subprocess.run(['zstd','-t',str(cp)],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,check=True)
    write(work/'generation-result.json',{'status':'PASS','W':marker,'checkpoint':str(cp),
          'checkpoint_sha256':gen.sha256(cp),'sidecar_baseline':counts[marker['pc']],
          'wall_seconds':time.time()-start})
    cmd=qemu_restore_command(gen.QEMU,cp,gen.RESTORER,work/'restore.uart',2)
    rc=run(cmd,work,'restore')
    uart=(work/'restore.uart').read_text(errors='replace')
    qout=(work/'restore.out').read_text(errors='replace')
    normal=f'SPLASH_EXIT workload={workload} wait_status=0' in uart
    good='Hit GOOD TRAP' in qout and 'Hit BAD TRAP' not in qout
    output_oracle='PASSED: All keys in place.' in uart
    result={'status':'OUTPUT_ORACLE_PASS' if rc==0 and normal and good and output_oracle else 'NORMAL_EXIT_PASS' if rc==0 and normal and good else 'FAIL',
            'checkpoint_region':rid,'checkpoint':str(cp),'W':marker,'returncode':rc,
            'normal_exit':normal,'good_trap':good,'wall_seconds':time.time()-start,
            'numeric_output_equivalence_validated':output_oracle,'correctness_oracle_status':'PASS' if output_oracle else 'NOT_AVAILABLE','performance_accuracy_validated':False}
    write(work/'restore-result.json',result)
    print(json.dumps(result),flush=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--workers',type=int,default=2)
    p.add_argument('--workload',default='ocean_cp')
    p.add_argument('--restorer',type=Path,default=gen.RESTORER)
    p.add_argument('--checkpoint-tcg',choices=('single','multi'),default='single')
    p.add_argument('--firmware-root',type=Path,default=PIPELINE/'images',help='optional matching firmware tree for rebuilt workloads')
    args=p.parse_args();root=args.root.resolve();workload=args.workload;gen.RESTORER=args.restorer.resolve()
    summary=json.loads((root/'clusters'/workload/'summary.json').read_text())
    if not summary.get('all_wse_plain_header_pc_count'):
        raise ValueError('cluster markers not audited')
    meta=json.loads((root/'clusters'/workload/'looppoint.json').read_text())
    mapping=json.loads((root/'maps'/workload/'map-summary.json').read_text())
    headers={x['header_pc'] for x in mapping['loop_headers']}
    targets={}
    skipped=[]
    for key,rep in meta.items():
        marker=rep.get('warmup',{}).get('start',rep['simulation']['start'])
        rid=rep['checkpoint_region']
        if marker['pc'] not in headers and marker['pc']!=mapping['roi_begin']:

            # Never shift W/S or change weights to work around unsupported targets.
            skipped.append({'representative':key,'reason':'W is neither confirmed header nor ROI begin fence','W':marker})
            continue
        if rid in targets and targets[rid]!=marker:
            raise ValueError('shared W has conflicting markers')
        targets[rid]=marker
    out=root/'checkpoint-batches'/workload
    out.mkdir(parents=True,exist_ok=False)
    write(out/'manifest.json',{'targets':targets,'skipped':skipped,
          'workers':args.workers,'whole_machine_harts':2,'wall_timeout':None,'checkpoint_tcg':args.checkpoint_tcg,'roi_fence_targets_preserved':True,
          'source_cluster_sha256':gen.sha256(root/'clusters'/workload/'looppoint.json'),
          'binary_sha256':mapping['binary_sha256']})
    results=[]
    def limited_one(rid,marker):
        with capacity_slot(os.environ.get('LP_CHECKPOINT_SLOT_DIR'),int(os.environ.get('LP_CHECKPOINT_SLOTS','8'))):
            return one(root,workload,rid,marker,args.checkpoint_tcg,args.firmware_root)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures={pool.submit(limited_one,rid,m):rid for rid,m in targets.items()}
        for future in as_completed(futures):
            try: results.append(future.result())
            except Exception as exc:
                rid=futures[future]
                result={'status':'FAIL','checkpoint_region':rid,'error':repr(exc)}
                write(root/'checkpoints'/workload/rid/'failure.json',result)
                results.append(result);print(json.dumps(result),flush=True)
    result={'status':'NORMAL_EXIT_PASS' if not skipped and all(x['status']=='NORMAL_EXIT_PASS' for x in results) else 'INCOMPLETE',
            'representatives':len(meta),'unique_checkpoints':len(targets),
            'normal_exit_passed':sum(x['status']=='NORMAL_EXIT_PASS' for x in results),
            'results':results,'skipped':skipped,'numeric_output_equivalence_validated':False,
            'wse_measured':False,'performance_accuracy_validated':False}
    write(out/'summary.json',result)
    print(json.dumps({k:v for k,v in result.items() if k not in ('results','skipped')},indent=2),flush=True)


if __name__=='__main__':
    main()
