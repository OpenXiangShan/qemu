"""Continue the three-workload header batch; adopt existing stages without duplicates."""
from lp_pipeline.paths import ROOT
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import hashlib,json,os,socket,subprocess,sys,threading,time
from pathlib import Path

SRC=ROOT


def load(path):
    try:return json.loads(path.read_text())
    except (FileNotFoundError,json.JSONDecodeError):return None


def alive(pid):
    try:return Path('/proc',str(pid),'stat').read_text().split(') ',1)[1].split()[0]!='Z'
    except FileNotFoundError:return False


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--root',type=Path,required=True)
    p.add_argument('--validation-plugin',type=Path,required=True)
    p.add_argument('--validation-replays',type=int,default=2)
    args=p.parse_args();root=args.root.resolve()
    if args.validation_replays<2 or not args.validation_plugin.is_file():
        raise ValueError('QEMU validation plugin and >=2 replays required')
    lock=threading.Lock();states={name:{'workload':name,'stage':'PENDING'} for name in ('ocean_cp','radix','radiosity')}
    def update(name,**values):
        with lock:
            states[name].update(values)
            snapshot={'status':'RUNNING','updated_at':time.time(),'host':socket.getfqdn(),'controller_pid':os.getpid(),
                      'workloads':states,'boundary_mode':'loop-header','wall_timeout':None,
                      'emu':str(root.parent/'20261118-openmp-matrix-xs-emu/bin/emu-gsim-looppoint-wse'),
                      'performance_accuracy_validated':False}
            tmp=root/'batch-status.json.tmp';tmp.write_text(json.dumps(snapshot,indent=2)+'\n');tmp.replace(root/'batch-status.json')
    def execute(name,stage,script,extra=()):
        cmd=[sys.executable,str(SRC/script),'--root',str(root),'--workload',name,*extra]
        record={'command':cmd,'started_at':time.time()}
        (root/'logs'/f'{name}-{stage}.command.json').write_text(json.dumps(record,indent=2)+'\n')
        with (root/'logs'/f'{name}-{stage}.out').open('w') as out,(root/'logs'/f'{name}-{stage}.err').open('w') as err:
            proc=subprocess.Popen(cmd,cwd=SRC,stdout=out,stderr=err,start_new_session=True)
            update(name,stage=stage,pid=proc.pid)
            rc=proc.wait()
        if rc:raise RuntimeError(f'{stage} exited with {rc}; see logs/{name}-{stage}.err')
    def worker(name):
        profile=root/'profiles'/name/'result.json'
        while not profile.exists():
            launch=load(root/f'{name}-profile-launch.json')
            if not launch or not alive(launch['pid']):
                raise RuntimeError('profiling exited before producing audited completion')
            work=root/'profiles'/name/'profile/looppoint-regions.jsonl'
            count=0
            if work.exists():
                # Profile is small JSONL, not the potentially huge dynamic trace.
                with work.open() as f:count=sum('"type":"region"' in line for line in f)
            update(name,stage='PROFILE_RUNNING',pid=launch['pid'],profile_regions_so_far=count)
            time.sleep(5)
        obj=load(profile)
        if not obj or obj['status']!='PASS':raise RuntimeError('profile audit failed')
        update(name,profile_regions=obj['regions'])
        summary=root/'clusters'/name/'summary.json'
        if not summary.exists():execute(name,'CLUSTERING','cluster_pilot.py')
        obj=load(summary)
        if not obj or obj['status']!='PASS' or not obj.get('all_wse_plain_header_pc_count'):
            raise RuntimeError('cluster/header marker gate failed')
        update(name,representatives=obj['representatives'],expected_checkpoints=obj['unique_w_checkpoints'])
        cp_summary=root/'checkpoint-batches'/name/'summary.json'
        if name=='ocean_cp':cp_summary=root/'checkpoints/summary.json'  # reused source summary below
        if name=='ocean_cp':cp_obj=load(root.parent/'20261119-loop-header-ocean/checkpoints/summary.json')
        else:
            if not cp_summary.exists():
                execute(name,'CHECKPOINT_GENERATING','checkpoint_pilot.py',('--workers','4','--checkpoint-tcg','single',
                    '--restorer',str(root/'boot/restorer-fpstate-msip.bin')))
            cp_obj=load(cp_summary)
        if not cp_obj or cp_obj['status']!='NORMAL_EXIT_PASS':raise RuntimeError('checkpoint/normal-exit restore gate incomplete')
        update(name,checkpoints=cp_obj['unique_checkpoints'],restores_passed=cp_obj['normal_exit_passed'])
        restorer=root/'boot/restorer-fpstate-msip.bin'
        if not (root/'wse-configs'/name/'summary.json').exists():
            execute(name,'WSE_PREPARATION','prepare_wse.py')
        if not (root/'representative-validation'/name/'summary.json').exists():
            execute(name,'QEMU_REPLAY_VALIDATION','validate_representatives.py',
                ('--replay','--qemu',load(root/'profiles'/name/'identity.json')['qemu'],
                 '--plugin',str(args.validation_plugin.resolve()),'--restorer',str(restorer),
                 '--repetitions',str(args.validation_replays),'--workers','2'))
        execute(name,'QEMU_VALIDATION_ADMISSION','validate_representatives.py',('--restorer',str(restorer)))
        spec=root/'emu'/name
        if not spec.exists():execute(name,'EMU_RUNNING','run_emu.py',('--workers','8','--restorer',str(root/'boot/restorer-fpstate-msip.bin')))
        else:
            while not (spec/'batch-completion.json').exists():
                status=load(spec/'batch-status.json')
                if not status:
                    # preflight may still be running in an adopted launcher
                    update(name,stage='EMU_PREFLIGHT')
                else:
                    update(name,stage='EMU_RUNNING',emu_counts=status['counts'],emu_controller=status['controller_pid'])
                    if not alive(status['controller_pid']):raise RuntimeError('EMU controller exited without completion')
                time.sleep(5)
        result=load(spec/'batch-completion.json')
        if not result or result['status']!='PASS':
            raise RuntimeError('EMU batch incomplete; individual failures retained without automatic retry')
        update(name,stage='PASS',finished_at=time.time(),emu_counts={'REGION_END_REACHED':len(result['cases'])})
    (root/'controller.pid').write_text(str(os.getpid())+'\n')
    (root/'controller-command.json').write_text(json.dumps(sys.argv,indent=2)+'\n')
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures={pool.submit(worker,name):name for name in states}
        for future in as_completed(futures):
            name=futures[future]
            try:future.result()
            except Exception as exc:update(name,stage='FAILED',error=repr(exc),finished_at=time.time())
    final=load(root/'batch-status.json');final['status']='PASS' if all(s['stage']=='PASS' for s in states.values()) else 'INCOMPLETE'
    (root/'batch-completion.json').write_text(json.dumps(final,indent=2)+'\n')


if __name__=='__main__':main()
