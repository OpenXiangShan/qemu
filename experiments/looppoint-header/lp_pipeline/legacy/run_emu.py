"""Run all representatives with header PC/count after the EMU core contract gate."""
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import hashlib,json,os,socket,subprocess,sys,threading,time
from pathlib import Path
from lp_pipeline.legacy.prepare_wse import prepare
from batch_resources import capacity_slot
from validate_representatives import require_validation

ART=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch/looppoint-experiments/20261118-openmp-matrix-xs-emu')
EMU=ART/'bin/emu-gsim-looppoint-wse'; NEMU=ART/'riscv64-nemu-interpreter-so'
RESTORER=ART.parent/'20261118-matrix-openmp-sv39/boot/restorer-fpstate.bin'
PREFLIGHT=Path('/nfs/home/zhengzhongqiang/.codex/skills/xiangshan/xiangshan-run/xiangshan-workflow-preflight/scripts/run_workflow_preflight.py')
POOL=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch/xs-env_v3_zj/spec-results/gsim-l3-nowriteback-pos-dual-20261113-r1/runner-source-park-20261117/perf_trigger/main.py')


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda:f.read(1048576),b''):h.update(b)
    return h.hexdigest()


def write(path,value):
    tmp=path.with_suffix(path.suffix+'.tmp');tmp.write_text(json.dumps(value,indent=2)+'\n');tmp.replace(path)


def main():
    global RESTORER,EMU
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True);p.add_argument('--workload',required=True)
    p.add_argument('--workers',type=int,default=4)
    p.add_argument('--restorer',type=Path,default=RESTORER)
    p.add_argument('--emu',type=Path,default=EMU)
    p.add_argument('--build-manifest',type=Path,default=ART/'build-validation.json')
    args=p.parse_args();root=args.root.resolve();name=args.workload;RESTORER=args.restorer.resolve();EMU=args.emu.resolve()
    if not (root/'wse-configs'/name/'summary.json').exists():prepare(root,name)
    config_summary=json.loads((root/'wse-configs'/name/'summary.json').read_text())
    if config_summary['status']!='CONFIG_PASS':raise ValueError('WSE config gate failed')
    # Read-only admission before output creation or any simulator process.
    # Recompute from raw QEMU observations; a self-written PASS is insufficient.
    for record in config_summary['records']:
        require_validation(root,name,record,RESTORER)
    spec=root/'emu'/name;spec.mkdir(parents=True,exist_ok=False)
    home=root/'emu-checkpoints'/name;home.mkdir(parents=True,exist_ok=False)
    manifest=json.loads(args.build_manifest.read_text())
    write(spec/'build-validation.json',manifest)
    (spec/'riscv64-nemu-interpreter-so').symlink_to(NEMU)
    points={};evidence=[]
    for record in config_summary['records']:
        rid=record['representative'];cp=Path(record['checkpoint'])
        dest=home/name/rid;dest.mkdir(parents=True)
        (dest/f'_{rid}_1.zstd').symlink_to(cp)
        points[rid]=1
        # Require actual source save evidence that both hart registers were serialized.
        g=cp.parents[4]/'generate.err'
        # Source layout: <case>/generated/looppoint/<workload>/<rid>/<image>.
        if not g.exists():raise ValueError(f'checkpoint serialization log missing {g}')
        text=g.read_text(errors='replace')
        if 'buffer 0 serialize success' not in text or 'buffer 1 serialize success' not in text:
            raise ValueError('both-hart architectural state evidence missing')
        evidence.append({'representative':rid,'checkpoint':str(cp),'sha256':sha(cp),'hart_state_log':str(g),'hart_state_log_sha256':sha(g),'num_harts':2})
    write(spec/'checkpoint-testset.json',{name:{'points':points}})
    write(spec/'checkpoint-evidence.json',{'num_harts':2,'harts':[0,1],'checkpoints':evidence})
    write(spec/'checkpoint-profile-registry.json',{'schema_version':1,'profiles':[{'id':f'{name}-loop-header-20261119','checkpoint_home':str(home),'num_harts':2,'evidence':str(spec/'checkpoint-evidence.json')}]})
    command=['python3',str(PREFLIGHT),'--stage','pre-run','--spec-dir',str(spec),'--manifest',str(spec/'build-validation.json'),
             '--emu',str(EMU),'--nemu-so',str(NEMU),'--checkpoint-home',str(home),'--checkpoint-json',str(spec/'checkpoint-testset.json'),
             '--expected-cores','2','--expected-case-count',str(len(points)),'--profile-registry',str(spec/'checkpoint-profile-registry.json'),
             '--server-list',socket.gethostname().split('.')[0],'--server-list-source','automatic','--server-pool-main',str(POOL),
             '--dashboard-port','62930','--threads','1','--threads-source','automatic','--run-id',f'{name}-loop-header-20261119']
    write(spec/'preflight.command.json',command)
    pre=subprocess.run(command,stdout=(spec/'preflight.out').open('w'),stderr=(spec/'preflight.err').open('w'))
    if pre.returncode:raise ValueError('EMU preflight failed; inspect workflow-status.json')
    lock=threading.Lock();states={r['representative']:{'status':'PENDING','representative':r['representative']} for r in config_summary['records']}
    def snapshot():
        counts={s:sum(x['status']==s for x in states.values()) for s in ('PENDING','RUNNING','REGION_END_REACHED','FAILED')}
        write(spec/'batch-status.json',{'updated_at':time.time(),'controller_pid':os.getpid(),'host':socket.getfqdn(),
             'workload':name,'boundary_mode':'loop-header','workers':args.workers,'wall_timeout':None,'counts':counts,
             'performance_accuracy_validated':False,'cases':list(states.values())})
    def one(record):
        rid=record['representative'];work=spec/rid;work.mkdir();(work/'dramsim3').mkdir()
        config=record['region_config'].copy();config['output']=str(work/'region-end.json')
        (work/'region.cfg').write_text(''.join(f'{k} {v}\n' for k,v in config.items()))
        write(work/'representative.json',{**record,'region_config':config,'emu_sha256':sha(EMU),'nemu_sha256':sha(NEMU),'restorer_sha256':sha(RESTORER)})
        cmd=['stdbuf','-oL','-eL',str(EMU),'-i',record['checkpoint'],'-r',str(RESTORER),'--overwrite-auto=1','--diff',str(NEMU),
             '--ram-size=512MB','-C','100000000','-I','200000000','--dramsim3-ini=/nfs/home/share/ci-workloads/DRAMsim3/configs/XiangShan.ini',
             '--dramsim3-outdir='+str(work/'dramsim3')]
        write(work/'command.json',cmd);env=os.environ.copy();env['LP_REGION_CONFIG']=str(work/'region.cfg');env.pop('LP_TRACE_COMMITS',None)
        start=time.time()
        with capacity_slot(os.environ.get('LP_EMU_SLOT_DIR'),int(os.environ.get('LP_EMU_SLOTS','32'))):
            with (work/'simulator_out.txt').open('w') as out,(work/'simulator_err.txt').open('w') as err:
                child=subprocess.Popen(cmd,cwd=work,env=env,stdout=out,stderr=err,start_new_session=True)
                (work/'emu.pid').write_text(str(child.pid)+'\n')
                with lock:states[rid].update(status='RUNNING',pid=child.pid,started_at=start);snapshot()
                rc=child.wait()
        receipt_path=work/'region-end.json';receipt=json.loads(receipt_path.read_text()) if receipt_path.exists() else None
        valid=bool(rc==0 and receipt and receipt.get('status')=='REGION_END_REACHED' and receipt.get('final_group_difftest_passed') and
                   receipt['start_count']==int(config['start_count']) and receipt['end_count']==int(config['end_count']) and receipt['measured_cycles']>0 and
                   len(receipt.get('harts',[]))==2 and all(h['started'] and h['application_retired_including_warmup']>0 for h in receipt['harts']))
        errors=[]
        if not valid:
            for f in ('simulator_out.txt','simulator_err.txt'):
                errors.extend(s for s in (work/f).read_text(errors='replace').splitlines() if s.startswith('LOOPPOINT_ERROR:') or 'EXCEEDING CYCLE/INSTR LIMIT' in s)
        result={'status':'REGION_END_REACHED' if valid else 'FAILED','representative':rid,'workload':name,'returncode':rc,
                'wall_seconds':time.time()-start,'receipt':receipt,'errors':errors,'weight':record['cluster_weight'],
                'multiplier':record['multiplier'],'performance_accuracy_validated':False}
        write(work/'result.json',result)
        with lock:states[rid].update(result);snapshot()
        print(json.dumps({k:result[k] for k in ('workload','representative','status','wall_seconds')},indent=2),flush=True)
    snapshot()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures={pool.submit(one,r):r['representative'] for r in config_summary['records']}
        for f in as_completed(futures):
            try:f.result()
            except Exception as exc:
                with lock:states[futures[f]].update(status='FAILED',error=repr(exc));snapshot()
    write(spec/'batch-completion.json',{'status':'PASS' if all(s['status']=='REGION_END_REACHED' for s in states.values()) else 'INCOMPLETE',
          'cases':list(states.values()),'performance_accuracy_validated':False})


if __name__=='__main__':main()
