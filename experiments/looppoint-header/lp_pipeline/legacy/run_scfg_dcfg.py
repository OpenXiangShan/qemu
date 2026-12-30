#!/usr/bin/env python3
"""Run isolated SCFG-aligned QEMU DCFG without applying any filter map."""
from lp_pipeline.paths import ROOT
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import hashlib
import json
from pathlib import Path
import subprocess

HERE=ROOT
BASE=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch')
QEMU=BASE/'looppoint-experiments/20261118-matrix-openmp-full/build/qemu-system-riscv64'


def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def dump(p,d):Path(p).write_text(json.dumps(d,indent=2)+'\n')


def run(root,prior,w,rep,stage="dcfg-ir",plugin_name="libdcfg-ir.so",probe_request=None,qemu=None):
    qemu=Path(qemu) if qemu else QEMU
    if not qemu.is_file():raise FileNotFoundError('QEMU executable missing; pass --qemu with an explicit current build: '+str(qemu))
    out=root/stage/w/f'rep-{rep:03d}';out.mkdir(parents=True,exist_ok=False)
    scfg=json.loads((root/'scfg'/w/'scfg.json').read_text());image=json.loads((prior/'images'/w/'image.json').read_text())
    if scfg['binary_sha256']!=image['binary_sha256'] or sha(image['binary'])!=scfg['binary_sha256']:
        raise ValueError('SCFG/image/ELF identity mismatch')
    firmware=prior/'images'/w/'firmware.bin'
    if sha(firmware)!=image['firmware_sha256']:raise ValueError('firmware changed')
    mapping=json.loads((prior/'static-v3'/w/'map-summary.json').read_text())
    candidates=json.loads((prior/'custom-poll-candidates'/f'{w}.json').read_text())
    if candidates['binary_sha256']!=scfg['binary_sha256']:raise ValueError('candidate hash mismatch')
    if stage=='dcfg-ir' and candidates.get('candidate_backend')!='gcc_gimple_api':
        raise ValueError('default DCFG stage requires compiler-API candidates; legacy evidence needs an explicit legacy stage')
    polls=out/'poll-pcs.tsv'
    polls.write_text(''.join(f'{pc}\t{i+1}\n' for i,c in enumerate(candidates['candidates']) for pc in c['instruction_pcs']))
    dump(out/'poll-candidates.json',{**candidates,'candidates':[{**x,'runtime_loop_id':i+1} for i,x in enumerate(candidates['candidates'])]})
    plugin=root/'tools'/plugin_name
    opts=f"{plugin},blocks={root/'scfg'/w/'blocks.tsv'},polls={polls},out={out/'profile'},binary-hash={scfg['binary_sha256']},roi-begin={mapping['roi_begin']},roi-end={mapping['roi_end']}"
    request=None
    if probe_request:
        from lp_pipeline.validation.probe import prepare_request
        from lp_pipeline.validation.probe_selection import select_observations,selection_table
        request=json.loads(Path(probe_request).read_text())
        probe_table=out/'probe-pcs.tsv';probe_table.write_text(prepare_request(request,scfg))
        dump(out/'probe-request.json',request)
        text=subprocess.check_output(['riscv64-linux-gnu-objdump','-d',image['binary']],text=True)
        selection=select_observations(request,text);dump(out/'probe-selection.json',selection)
        load_table=out/'probe-load-pcs.tsv';load_table.write_text(selection_table(selection,'load_pcs'))
        test_table=out/'probe-test-pcs.tsv';test_table.write_text(selection_table(selection,'branch_pcs'))
        opts+=f",probe-pcs={probe_table},probe-events-limit=1000000,probe-state-limit=16384,probe-address-limit=64,probe-load-pcs={load_table},probe-test-pcs={test_table}"
    command=[str(qemu),'-M','nemu','-m','512M','-smp','2','-cpu','rv64,v=false,h=false,smstateen=true,sv48=false,sv57=false','-nographic','-monitor','none','-accel','tcg,thread=single','-bios',str(firmware),'-plugin',opts,'-serial','file:'+str(out/'uart.log')]
    dump(out/'identity.json',{'binary_sha256':scfg['binary_sha256'],'scfg_sha256':sha(root/'scfg'/w/'scfg.json'),'firmware_sha256':sha(firmware),'plugin_sha256':sha(plugin),'qemu_sha256':sha(qemu),'qemu':str(qemu.resolve()),'poll_candidates_sha256':sha(out/'poll-candidates.json'),'argv':image['argv'],'harts':2,'filter_mode':'audit_unfiltered','semantic_classification':'not performed by collector','probe_request_sha256':sha(out/'probe-request.json') if request else None,'probe_request_source':str(Path(probe_request).resolve()) if probe_request else None})
    dump(out/'command.json',command)
    with (out/'stdout.log').open('w') as o,(out/'stderr.log').open('w') as e:
        child=subprocess.Popen(command,stdout=o,stderr=e,cwd=out,start_new_session=True);(out/'qemu.pid').write_text(str(child.pid)+'\n');rc=child.wait()
    d=json.loads((out/'profile/dcfg.json').read_text());uart=(out/'uart.log').read_text(errors='replace')
    result={'workload':w,'rep':rep,'returncode':rc,'roi_complete':d['complete'],'missing_registers':d['missing_registers'],'edge_records':len(d['edges']),'call_stack_diagnostics':d['call_stack_diagnostics'],
       'status':'PASS' if rc==0 and d['complete'] and not d['missing_registers'] and not d['call_stack_diagnostics'] and f'SPLASH_EXIT workload={w} wait_status=0' in uart else 'FAIL'}
    result['capture_status']=result['status']
    result['semantic_coverage_complete']=False
    result['instruction_count_population']=d.get('instruction_count_semantics','NOT_COLLECTED')
    if request:
        from lp_pipeline.validation.probe import iter_events,validate_capture
        try:
            with (out/'profile/poll-events.jsonl').open('rb') as stream:
                assessment=validate_capture(iter_events(stream),request)
            dump(out/'probe-validation.json',assessment)
            result['probe_capture_status']=assessment['status']
        except ValueError as error:
            result['probe_capture_status']='FAIL';result['probe_error']=str(error);result['status']='FAIL'
    dump(out/'result.json',result);return result


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--prior-root',type=Path,required=True);p.add_argument('--workloads',nargs='+',default=['cholesky','volrend']);p.add_argument('--workers',type=int,default=None,help='explicit concurrency cap; default starts all runs concurrently');p.add_argument('--repetitions',type=int,default=2);p.add_argument('--stage',default='dcfg-ir');p.add_argument('--plugin-name',default='libdcfg-ir.so');p.add_argument('--probe-request',type=Path);p.add_argument('--qemu',type=Path);a=p.parse_args()
    if a.repetitions < 1 or (a.workers is not None and a.workers < 1):
        p.error('repetitions and an explicit workers cap must be positive')
    if a.probe_request and len(a.workloads)!=1:p.error('a probe request belongs to exactly one workload')
    task_count=len(a.workloads)*a.repetitions
    workers=task_count if a.workers is None else min(a.workers,task_count)
    scheduling={'total_tasks':task_count,'workers':workers,
        'policy':'all_ready_tasks' if a.workers is None else 'explicit_cap'}
    dump(a.root/(a.stage+'-scheduling.json'),scheduling)
    print(json.dumps({'scheduling':scheduling}),flush=True)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fs=[pool.submit(run,a.root,a.prior_root,w,i,a.stage,a.plugin_name,*([a.probe_request,a.qemu] if a.probe_request or a.qemu else [])) for w in a.workloads for i in range(a.repetitions)]
        rs=[]
        for f in as_completed(fs):
            try:d=f.result()
            except Exception as e:d={'status':'FAIL','error':repr(e)}
            rs.append(d);print(json.dumps(d),flush=True)
    dump(a.root/(a.stage+'-summary.json'),{'results':rs,'status':'PASS' if all(x['status']=='PASS' for x in rs) else 'FAIL'})
    if any(x['status']=='FAIL' for x in rs):raise SystemExit(1)
if __name__=='__main__':main()
