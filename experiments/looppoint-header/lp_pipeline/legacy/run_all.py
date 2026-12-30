"""Persistent full SPLASH-2 header-PC/count profiling, clustering and WSE batch."""
from lp_pipeline.paths import ROOT
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import hashlib,json,os,shutil,signal,socket,subprocess,sys,threading,time
from pathlib import Path
from batch_resources import SlotPool,compatible_metadata
from lp_pipeline.legacy.continue_batch import alive,load

SRC=ROOT
BASE=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch')
PIPE=BASE/'looppoint-experiments/20261118-splash2-riscv-test'
OLD=PIPE.parent/'20261119-splash2-loop-header-rerun'
sys.path.insert(0,str(PIPE))
from splash2_pipeline import workload_specs


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--profile-workers',type=int,default=6)
    parser.add_argument('--checkpoint-slots',type=int,default=8)
    parser.add_argument('--emu-slots',type=int,default=32)
    parser.add_argument('--validation-plugin',type=Path,required=True,help='passive QEMU WSE/work validation plugin')
    parser.add_argument('--validation-replays',type=int,default=2)
    args=parser.parse_args();root=args.root.resolve()
    if args.validation_replays<2 or not args.validation_plugin.is_file():
        raise ValueError('QEMU validation plugin and >=2 replays required')
    previous=(load(root/'batch-status.json') or {}).get('workloads',{}) if args.resume else {}
    for part in ('logs','maps','profiles','clusters','checkpoints','checkpoint-batches','boot'):(root/part).mkdir(parents=True,exist_ok=True)
    plugin=BASE/'worktrees/qemu-looppoint-gem5-backedge/build-loop-header/liblooppoint-header.so'
    restorer=root/'boot/restorer-fpstate-msip.bin'
    if not restorer.exists():shutil.copyfile(OLD/'boot/restorer-fpstate-msip.bin',restorer)
    specs=workload_specs(2);names=[spec.name for spec in specs]
    if len(names)!=14 or len(set(names))!=14:raise ValueError('full workload contract differs from 14 unique tests')
    # Only genuine header profiles are adopted. All clusters are new outputs.
    for name in ('ocean_cp','radix','radiosity'):
        for part in ('maps','profiles'):
            dest=root/part/name
            if not dest.exists():dest.symlink_to(OLD/part/name,target_is_directory=True)
        launch=OLD/f'{name}-profile-launch.json'
        if launch.exists():shutil.copyfile(launch,root/launch.name)
    states={name:{'workload':name,'stage':'PENDING','boundary_mode':'loop-header'} for name in names}
    lock=threading.Lock();profiles=threading.Semaphore(args.profile_workers)
    emu_pool=SlotPool(root/'slots/emu',args.emu_slots)
    # Reserve room for already-running jobs before starting any new process.
    adopted={};reservations={}
    for name in ('ocean_cp','radix'):
        status=load(OLD/'emu'/name/'batch-status.json')
        if status and alive(status['controller_pid']):
            count=status['counts'].get('RUNNING',0)
            reservations[name]=[emu_pool.acquire() for _ in range(count)]
            adopted[name]=str(OLD/'emu'/name)
    manifest={'schema_version':1,'workloads':names,'harts':2,'boundary_mode':'loop-header',
              'interval_effective_instructions':10000000,'warmup_regions':3,
              'profile_concurrency':args.profile_workers,'checkpoint_global_slots':args.checkpoint_slots,
              'emu_global_slots_including_adopted':args.emu_slots,'adopted_emu':adopted,
              'adopted_active_slots':{k:len(v) for k,v in reservations.items()},
              'wall_timeout':None,'plugin':str(plugin),'plugin_sha256':hashlib.sha256(plugin.read_bytes()).hexdigest(),
              'restorer':str(restorer),'restorer_sha256':hashlib.sha256(restorer.read_bytes()).hexdigest(),
              'all_clustering_outputs_new':True,'performance_accuracy_validated':False}
    (root/'run-contract.json').write_text(json.dumps(manifest,indent=2)+'\n')
    (root/'implementation.json').write_text(json.dumps({'sources':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in SRC.glob('*.py')}},indent=2)+'\n')
    def update(name,**fields):
        with lock:
            states[name].update(fields)
            status={'status':'RUNNING','controller_pid':os.getpid(),'updated_at':time.time(),'host':socket.getfqdn(),
                    'expected_workloads':14,'concurrency':{k:manifest[k] for k in ('profile_concurrency','checkpoint_global_slots','emu_global_slots_including_adopted')},
                    'workloads':states,'stage_counts':{},'performance_accuracy_validated':False}
            for state in states.values():status['stage_counts'][state['stage']]=status['stage_counts'].get(state['stage'],0)+1
            temp=root/'batch-status.json.tmp';temp.write_text(json.dumps(status,indent=2)+'\n');temp.replace(root/'batch-status.json')
    def progress(name,stage):
        fields={}
        if stage=='PROFILE_RUNNING':
            p=root/'profiles'/name/'profile/looppoint-regions.jsonl'
            if p.exists():
                with p.open() as f:fields['profile_regions_so_far']=sum('"type":"region"' in x for x in f)
        elif stage=='CHECKPOINT_GENERATING':
            fields['generated_so_far']=len(list((root/'checkpoints'/name).glob('*/generation-result.json')))
            fields['restored_so_far']=len(list((root/'checkpoints'/name).glob('*/restore-result.json')))
        elif stage=='EMU_RUNNING':
            x=load(root/'emu'/name/'batch-status.json')
            if x:fields['emu_counts']=x['counts']
        if fields:update(name,**fields)
    def execute(name,stage,script,extra=(),custom=None):
        cmd=custom or [sys.executable,str(SRC/script),'--root',str(root),'--workload',name,*extra]
        env=os.environ.copy();env.update(LP_CHECKPOINT_SLOT_DIR=str(root/'slots/checkpoint'),LP_CHECKPOINT_SLOTS=str(args.checkpoint_slots),LP_EMU_SLOT_DIR=str(root/'slots/emu'),LP_EMU_SLOTS=str(args.emu_slots))
        command_file=root/'logs'/f'{name}-{stage}.command.json'
        command_file.write_text(json.dumps({'command':cmd,'env_capacity':{k:env[k] for k in ('LP_CHECKPOINT_SLOT_DIR','LP_CHECKPOINT_SLOTS','LP_EMU_SLOT_DIR','LP_EMU_SLOTS')},'started_at':time.time()},indent=2)+'\n')
        prior=previous.get(name,{})
        adopted_pid=prior.get('pid') if prior.get('stage')==stage else None
        if adopted_pid and alive(adopted_pid):
            proc_cmd=Path('/proc',str(adopted_pid),'cmdline').read_bytes().replace(b'\0',b' ').decode(errors='replace')
            if str(root) not in proc_cmd or script not in proc_cmd:
                raise ValueError('cannot adopt unrelated stage process')
            update(name,stage=stage,pid=adopted_pid,stage_process_adopted=True)
            while alive(adopted_pid):progress(name,stage);time.sleep(5)
            rc=0  # Following stage-specific artifact gates prove completion.
        else:
            with (root/'logs'/f'{name}-{stage}.out').open('w') as out,(root/'logs'/f'{name}-{stage}.err').open('w') as err:
                proc=subprocess.Popen(cmd,cwd=SRC,env=env,stdout=out,stderr=err,start_new_session=True)
                update(name,stage=stage,pid=proc.pid)
                while proc.poll() is None:
                    progress(name,stage);time.sleep(5)
                rc=proc.returncode
        if rc:raise RuntimeError(f'{stage} exited {rc}; see {name}-{stage}.err')
    def worker(name):
        try:
            maps=root/'maps'/name
            if not maps.exists():
                execute(name,'MAP_PREPARATION','header_maps.py',custom=[sys.executable,str(SRC/'header_maps.py'),'--source',str(root/'input-maps'/name if (root/'input-maps'/name).exists() else PIPE/'maps-outer-compute'/name),'--output',str(maps)])
            mapping=load(maps/'map-summary.json')
            image=load(PIPE/'images'/name/'image.json')
            if not mapping or mapping.get('boundary_mode')!='loop-header' or mapping['binary_sha256']!=image['binary_sha256']:
                raise ValueError('map/image/header identity mismatch')
            update(name,header_candidates=mapping['loop_header_count'])
            profile=root/'profiles'/name/'result.json'
            if name=='radiosity':
                launch=load(root/f'{name}-profile-launch.json')
                while not profile.exists():
                    if not launch or not alive(launch['pid']):raise RuntimeError('adopted profile exited without completion')
                    update(name,stage='PROFILE_RUNNING',profile_adopted=True,pid=launch['pid']);progress(name,'PROFILE_RUNNING');time.sleep(5)
            elif not profile.exists():
                update(name,stage='PROFILE_QUEUED')
                with profiles:execute(name,'PROFILE_RUNNING','run_pilot.py',('--plugin',str(plugin)))
            obj=load(profile)
            if not obj or obj['status']!='PASS' or not obj['boundary_audit']['all_inner_markers_are_plain_header_pc_count']:
                raise ValueError('profile/header audit incomplete')
            update(name,profile_regions=obj['regions'])
            if not (root/'clusters'/name/'summary.json').exists():execute(name,'CLUSTERING','cluster_pilot.py')
            cluster=load(root/'clusters'/name/'summary.json')
            if not cluster or cluster['status']!='PASS' or not cluster.get('all_wse_plain_header_pc_count'):
                raise ValueError('clustering/header semantic gate failed')
            update(name,representatives=cluster['representatives'],expected_checkpoints=cluster['unique_w_checkpoints'])
            reused=name in adopted
            if reused:
                previous=load(OLD/'clusters'/name/'looppoint.json');current=load(root/'clusters'/name/'looppoint.json')
                if not compatible_metadata(previous,current):raise ValueError('new clustering differs; cannot adopt existing measurements')
                if not (root/'checkpoints'/name).exists():(root/'checkpoints'/name).symlink_to(OLD/'checkpoints'/name,target_is_directory=True)
                cp=load(OLD/'checkpoint-batches'/name/'summary.json') if name=='radix' else load(OLD.parent/'20261119-loop-header-ocean/checkpoints/summary.json')
                dest=root/'checkpoint-batches'/name;dest.mkdir(exist_ok=True);(dest/'summary.json').write_text(json.dumps(cp,indent=2)+'\n')
                (root/'emu').mkdir(exist_ok=True)
                if not (root/'emu'/name).exists():(root/'emu'/name).symlink_to(OLD/'emu'/name,target_is_directory=True)
                update(name,clustering_recomputed=True,representative_metadata_identical=True,existing_measurements_adopted=True)
            else:
                if not (root/'checkpoint-batches'/name/'summary.json').exists():
                    execute(name,'CHECKPOINT_GENERATING','checkpoint_pilot.py',('--workers','4','--checkpoint-tcg','single','--restorer',str(restorer)))
                cp=load(root/'checkpoint-batches'/name/'summary.json')
            if not cp or cp['status']!='NORMAL_EXIT_PASS':raise ValueError('not all W checkpoints restored to normal exit')
            update(name,checkpoints=cp['unique_checkpoints'],restores_passed=cp['normal_exit_passed'])
            if not (root/'wse-configs'/name/'summary.json').exists():
                execute(name,'WSE_PREPARATION','prepare_wse.py')
            validation=root/'representative-validation'/name/'summary.json'
            if not validation.exists():
                execute(name,'QEMU_REPLAY_VALIDATION','validate_representatives.py',
                    ('--replay','--qemu',load(root/'profiles'/name/'identity.json')['qemu'],
                     '--plugin',str(args.validation_plugin.resolve()),'--restorer',str(restorer),
                     '--repetitions',str(args.validation_replays),'--workers','2'))
            execute(name,'QEMU_VALIDATION_ADMISSION','validate_representatives.py',('--restorer',str(restorer)))
            if (root/'emu'/name).exists():
                spec=root/'emu'/name
                while not (spec/'batch-completion.json').exists():
                    status=load(spec/'batch-status.json')
                    if not status:
                        prior=previous.get(name,{})
                        if prior.get('pid') and alive(prior['pid']):time.sleep(5);continue
                        raise RuntimeError('EMU preflight did not produce batch state')
                    if not alive(status['controller_pid']):raise RuntimeError('adopted EMU controller exited without completion')
                    update(name,stage='EMU_RUNNING',emu_counts=status['counts'],emu_controller=status['controller_pid']);time.sleep(5)
            else:execute(name,'EMU_RUNNING','run_emu.py',('--workers','4','--restorer',str(restorer)))
            result=load(root/'emu'/name/'batch-completion.json')
            if not result or result['status']!='PASS':raise RuntimeError('EMU batch has failures; actual receipts retained')
            update(name,stage='PASS',finished_at=time.time(),emu_counts={'REGION_END_REACHED':len(result['cases'])})
        finally:
            for lease in reservations.pop(name,[]):lease.close()
    (root/'controller.pid').write_text(str(os.getpid())+'\n')
    update(names[0])
    # Launch long profiles early when historical durations are available.
    def prior_runtime(name):
        x=load(PIPE/'profiles-selected'/name/'result.json') or {}
        return float(x.get('wall_seconds',0))
    order=sorted(names,key=prior_runtime,reverse=True)
    (root/'dispatch-order.json').write_text(json.dumps({'profile_workload_order':order,'historical_profile_seconds':{n:prior_runtime(n) for n in names}},indent=2)+'\n')
    with ThreadPoolExecutor(max_workers=14) as pool:
        futures={pool.submit(worker,name):name for name in order}
        for future in as_completed(futures):
            name=futures[future]
            try:future.result()
            except Exception as exc:update(name,stage='FAILED',error=repr(exc),finished_at=time.time())
    final=load(root/'batch-status.json');final['status']='PASS' if all(x['stage']=='PASS' for x in states.values()) else 'INCOMPLETE'
    (root/'batch-completion.json').write_text(json.dumps(final,indent=2)+'\n')


if __name__=='__main__':main()
