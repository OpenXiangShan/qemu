"""Isolated repeated-QEMU discovery, bounded regions, and checkpoint validation."""
from lp_pipeline.paths import ROOT
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

HERE = ROOT
BASE = Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch')
PIPE = BASE/'looppoint-experiments/20261118-splash2-riscv-test'
sys.path.insert(0, str(PIPE))
sys.path.insert(0, str(BASE/'minjie-playground-looppoint/scripts/checkpoint'))
from splash2_pipeline import qemu_profile_command, workload_specs, qemu_checkpoint_command, qemu_restore_command
from looppoint_middle import run_middle_stage
from looppoint_metadata import validate_complete_profile
from lp_pipeline.maps.stability import classify_candidate_tiles
from lp_pipeline.source.barriers import audit as audit_barriers
from lp_pipeline.legacy import prepare_wse as prepare_wse
import validate_representatives as validator

QEMU = BASE/'looppoint-experiments/20261118-matrix-openmp-full/build/qemu-system-riscv64'
RESTORER = BASE/'looppoint-experiments/20261120-splash2-loop-header-all/boot/restorer-fpstate-msip.bin'
MAPS = BASE/'looppoint-experiments/20261124-effective-work-run/library/maps'
SIMPOINT = BASE/'simpoint-looppoint-validation/bin/simpoint'
LOCK = threading.RLock()
STATE = {}
QEMU_SLOTS = None


def sha(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1<<20),b''):digest.update(block)
    return digest.hexdigest()


def dump(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,indent=2,allow_nan=False)+'\n')
    temporary.replace(path)


def jsonl(path):
    with Path(path).open() as stream:
        for line in stream:
            if line.strip():yield json.loads(line)


def status(root,key,stage,**extra):
    with LOCK:
        STATE[key]={'stage':stage,'updated_at':time.time(),**extra}
        dump(root/'batch-status.json',{'status':'RUNNING','controller_pid':os.getpid(),
             'updated_at':time.time(),'workloads':STATE,'scope':'QEMU_ONLY_NO_EMU_LAUNCH'})
    print(key,stage,json.dumps(extra),flush=True)


def command_run(cmd,out,prefix):
    dump(out/(prefix+'.command.json'),cmd)
    env=os.environ.copy();env.pop('LD_PRELOAD',None);env.pop('PYTHONPATH',None)
    started=time.time()
    if QEMU_SLOTS is not None:QEMU_SLOTS.acquire()
    with (out/(prefix+'.out')).open('w') as stdout,(out/(prefix+'.err')).open('w') as stderr:
        proc=subprocess.Popen(cmd,cwd=out,env=env,stdout=stdout,stderr=stderr,start_new_session=True)
        dump(out/(prefix+'.process.json'),{'pid':proc.pid,'started_at':started})
        try:code=proc.wait()
        finally:
            if QEMU_SLOTS is not None:QEMU_SLOTS.release()
    return code,time.time()-started


def prepare_inputs(root,spec):
    mp=root/'maps'/spec.name
    if not mp.exists():
        mp.mkdir(parents=True)
        for name in ['map-summary.json','static-blocks.tsv','sync-ranges.tsv','symbols.nm','disassembly.txt','loop-headers.txt']:
            source=MAPS/spec.name/name
            if source.exists():shutil.copyfile(source,mp/name)
    summary=json.loads((mp/'map-summary.json').read_text())
    if sha(summary['binary'])!=summary['binary_sha256']:raise ValueError('ELF/map hash mismatch')
    audit_dir=root/'barriers'/spec.name
    if not (audit_dir/'barrier-audit.json').exists():
        report=audit_barriers(summary['binary'],PIPE/'source'/spec.name,audit_dir)
        exclusions=[]
        for line in (mp/'sync-ranges.tsv').read_text().splitlines():
            if line.strip():exclusions.append(tuple(int(x,16) for x in line.split()[:2]))
        allowed=[];removed=[]
        for row in report['markers']:
            pc=int(row['return_pc'],16)
            if any(a<=pc<b for a,b in exclusions):removed.append(row)
            else:allowed.append(row)
        report['excluded_return_sites']=removed;report['usable_marker_count']=len(allowed)
        dump(audit_dir/'barrier-audit.json',report)
        (audit_dir/'barrier-markers.txt').write_text(''.join(r['return_pc']+'\n' for r in allowed))
    return mp


def profile(root,spec,args,out,stable_map=None):
    result_path=out/'result.json'
    if result_path.exists():
        previous=json.loads(result_path.read_text())
        if previous.get('status')=='PASS' and previous.get('audit_passed') is True:return previous
        raise ValueError('existing failed profile: '+str(out))
    out.mkdir(parents=True,exist_ok=False)
    mp=root/'maps'/spec.name
    firmware=PIPE/'images'/spec.name/'firmware.bin'
    cmd=qemu_profile_command(args.qemu,firmware,args.plugin,out/'profile',mp,spec,
                             interval=args.interval,boundary_mode='gem5-backedge')
    cmd[cmd.index('-accel')+1]='tcg,thread='+args.tcg
    p=cmd.index('-plugin')+1
    cmd[p]+=f',tile-work={args.tile_work},barrier-markers={root/"barriers"/spec.name/"barrier-markers.txt"}'
    if stable_map is not None:cmd[p]+=',stable-map='+str(stable_map)
    cmd+=['-serial','file:'+str(out/'uart.log')]
    ident={'workload':spec.name,'harts':2,'argv':list(spec.argv),'tcg':args.tcg,
           'qemu':str(args.qemu),'qemu_sha256':sha(args.qemu),
           'plugin':str(args.plugin),'plugin_sha256':sha(args.plugin),
           'binary_sha256':json.loads((mp/'map-summary.json').read_text())['binary_sha256'],
           'firmware_sha256':sha(firmware),'maps_sha256':sha(mp/'map-summary.json'),
           'sync_sha256':sha(mp/'sync-ranges.tsv'),'interval':args.interval,'tile_work':args.tile_work,
           'boundary_mode':'stable-backedge' if stable_map else 'backedge-discovery'}
    dump(out/'identity.json',ident);dump(out/'command.json',cmd)
    rc,wall=command_run(cmd,out,'qemu')
    uart=(out/'uart.log').read_text(errors='replace');qout=(out/'qemu.out').read_text(errors='replace')
    result={'returncode':rc,'wall_seconds':wall,'normal_exit':f'SPLASH_EXIT workload={spec.name} wait_status=0' in uart,
            'good_trap':'Hit GOOD TRAP' in qout and 'Hit BAD TRAP' not in qout,
            'roi_left':'[HOOKS] Leaving ROI' in uart}
    result['status']='PASS' if rc==0 and result['normal_exit'] and result['good_trap'] and result['roi_left'] else 'FAIL'
    dump(result_path,result)
    if result['status']!='PASS':raise ValueError('profile incomplete '+json.dumps(result))
    rows=validate_complete_profile(out/'profile/looppoint-regions.jsonl')
    for tile in jsonl(out/'profile/looppoint-tiles.jsonl'):
        if sum(tile['work'])!=tile['total_work'] or sum(tile['bbv'].values())!=tile['total_work']:
            raise ValueError('fixed-work tile BBV/work accounting failed')
    if stable_map is not None:
        selections=list(jsonl(out/'profile/boundary-selections.jsonl'))
        failed=[x for x in selections if x['status']!='SELECTED']
        if failed:raise ValueError('canonical boundary selection failed '+json.dumps(failed[0]))
        if len(selections)!=len(rows)-1:raise ValueError('canonical selection/region count mismatch')
        for index,row in enumerate(rows):
            if index and row['start']!=rows[index-1]['end']:raise ValueError('noncontiguous canonical regions')
            if sum(row['bbv'].values())!=sum(row['work']):raise ValueError('canonical work/BBV mismatch')
            if sum(row['raw_bbv'].values())!=sum(row['raw_work']):raise ValueError('canonical raw work/BBV mismatch')
            for hart in range(2):
                if sum(v for k,v in row['bbv'].items() if k.startswith(f'hart{hart}:'))!=row['work'][hart]:
                    raise ValueError('canonical per-hart BBV/work mismatch')
            if index<len(rows)-1 and abs(sum(row['work'])/args.interval-1)>0.0100000001:
                raise ValueError('nonterminal canonical region outside +/-1%')
        dump(out/'profile/audit.json',{'status':'PASS','regions':len(rows),
             'internal_region_max_error':0.01,'roi_tail_exception':True,
             'selected_sources':dict(Counter(x['source'] for x in selections))})
    result['audit_passed']=True
    dump(result_path,result)
    return result


def stability(root,spec,args):
    identities=[];runs=[]
    for index in range(args.repetitions):
        out=root/'discovery'/spec.name/f'rep-{index:03d}'
        identities.append(json.loads((out/'identity.json').read_text()))
        events=[]
        for event in jsonl(out/'profile/looppoint-loops.jsonl'):
            if event.get('record_type')!='edge_tile':raise ValueError('wrong discovery trace format')
            event['edge_id']=event['branch_pc']+'->'+event['target_pc'];events.append(event)
        runs.append({'events':events,'tiles':list(jsonl(out/'profile/looppoint-tiles.jsonl'))})
    if any(ident!=identities[0] for ident in identities[1:]):raise ValueError('mixed discovery identities')
    report=classify_candidate_tiles(runs,tile_work=args.tile_work,region_length=args.interval)
    out=root/'stability'/spec.name;out.mkdir(parents=True,exist_ok=True)
    dump(out/'candidate-stability.json',{'repetitions':args.repetitions,'records':report,
         'counts':dict(Counter(r['status'] for r in report)),
         'policy':{'joint_bbv_l1':0.05,'offset_fraction_of_region':0.01,
                   'tile_matching':'same ROI-anchored fixed-work tile; conservative; no semantic-equivalence claim'}})
    (out/'stable-contexts.txt').write_text(''.join(r['edge_id']+':'+str(r['tile_index'])+'\n'
                                    for r in report if r['status']=='STABLE_CANDIDATE'))
    return out/'stable-contexts.txt'


def cluster(root,spec,args):
    canonical=root/'profiles'/spec.name
    profile_path=canonical/'profile/looppoint-regions.jsonl'
    out=root/'clusters'/spec.name
    if (out/'looppoint.json').exists():return json.loads((out/'looppoint.json').read_text())
    meta=run_middle_stage(profile_path=profile_path,output_dir=out,simpoint_bin=str(SIMPOINT),warmup_regions=3)
    dump(out/'summary.json',{'status':'PASS','representatives':len(meta),
         'unique_w_checkpoints':len({x['checkpoint_region'] for x in meta.values()}),
         'profile':str(profile_path),'boundary_mode':'stable-backedge-header-pc',
         'weight_sum':sum(x['cluster_weight'] for x in meta.values()),
         'terminal_tail_is_variable_length':True})
    return meta


def generate_checkpoint(root,spec,args,rid,marker):
    out=root/'checkpoints'/spec.name/rid
    if (out/'restore-result.json').exists():return json.loads((out/'restore-result.json').read_text())
    out.mkdir(parents=True,exist_ok=False)
    target=out/'target.tsv';target.write_text(f"{rid}\t{marker['pc']}\t{marker['count']}\tpc\n")
    dump(out/'identity.json',{'W':marker,'tcg':args.tcg,'qemu_sha256':sha(args.qemu),'restorer_sha256':sha(args.restorer)})
    cmd=qemu_checkpoint_command(args.qemu,PIPE/'images'/spec.name/'firmware.bin',target,out/'generated',
                               'splash2-'+spec.name,'looppoint',out/'generate.uart',2)
    cmd[cmd.index('-accel')+1]='tcg,thread='+args.tcg
    rc,wall=command_run(cmd,out,'generate')
    cp=out/'generated/looppoint'/('splash2-'+spec.name)/rid/f'_{rid}_1.zstd'
    if rc or not cp.exists():raise ValueError(f'checkpoint generation failed {spec.name}/{rid} rc={rc}')
    side=Path(str(cp)+'.markers.json');counts=json.loads(side.read_text())['pc_counts']
    if int(counts.get(marker['pc'],0))!=int(marker['count'])-1:raise ValueError('W preinstruction baseline mismatch')
    subprocess.run(['zstd','-t',str(cp)],capture_output=True,check=True)
    dump(out/'generation-result.json',{'status':'PASS','W':marker,'checkpoint':str(cp),
         'checkpoint_sha256':sha(cp),'sidecar_baseline':counts[marker['pc']],'wall_seconds':wall})
    cmd=qemu_restore_command(args.qemu,cp,args.restorer,out/'restore.uart',2)
    cmd[cmd.index('-accel')+1]='tcg,thread='+args.tcg
    rc,wall=command_run(cmd,out,'restore')
    uart=(out/'restore.uart').read_text(errors='replace');qout=(out/'restore.out').read_text(errors='replace')
    normal=f'SPLASH_EXIT workload={spec.name} wait_status=0' in uart
    good='Hit GOOD TRAP' in qout and 'Hit BAD TRAP' not in qout
    result={'status':'NORMAL_EXIT_PASS' if rc==0 and normal and good else 'FAIL',
            'checkpoint_region':rid,'checkpoint':str(cp),'W':marker,'returncode':rc,'normal_exit':normal,'good_trap':good,
            'wall_seconds':wall,'numeric_output_equivalence_validated':False,'performance_accuracy_validated':False}
    dump(out/'restore-result.json',result)
    return result


def prepare_records(root,spec,meta):
    """Prepare all valid WSE configs and retain each rejected combination."""
    out=root/'wse-configs'/spec.name
    if (out/'summary.json').exists():return json.loads((out/'summary.json').read_text())
    mapping=json.loads((root/'maps'/spec.name/'map-summary.json').read_text())
    rows=list(r for r in jsonl(root/'profiles'/spec.name/'profile/looppoint-regions.jsonl') if r.get('type')=='region')
    records=[];rejected=[]
    for rid,rep in meta.items():
        try:
            generation=json.loads((root/'checkpoints'/spec.name/str(rep['checkpoint_region'])/'generation-result.json').read_text())
            cp=Path(generation['checkpoint'])
            baseline=json.loads(Path(str(cp)+'.markers.json').read_text())['pc_counts']
            w=rep.get('warmup',{}).get('start',rep['simulation']['start'])
            start,end=rep['simulation']['start'],rep['simulation']['end']
            for label,marker in [('W',w),('S',start),('E',end)]:
                n=int(baseline.get(marker['pc'],0));target=int(marker['count'])
                if n>=target or (label=='W' and n!=target-1):raise ValueError(label+' target already passed or baseline mismatch')
            if start['pc']==end['pc'] and int(start['count'])>=int(end['count']):raise ValueError('same-PC end not increasing')
            cfg={'version':3,'region':int(rid),'app_begin':mapping['app_begin'],'app_end':mapping['app_end'],
                 'warmup_regions':rep['warmup_region_count'],
                 'start_pc':start['pc'],'start_count':start['count'],'start_baseline':baseline.get(start['pc'],0),
                 'start_target':'0x0','start_kind':'pc',
                 'end_pc':end['pc'],'end_count':end['count'],'end_baseline':baseline.get(end['pc'],0),
                 'end_target':'0x0','end_kind':'pc',
                 'effective_diagnostics':1,'effective_exclude_ranges':str(root/'maps'/spec.name/'sync-ranges.tsv'),
                 'output':str(out/rid/'region-end.json')}
            cfg.update(prepare_wse.profile_work_expectations(rows,w,start,end))
            case=out/rid;case.mkdir(parents=True,exist_ok=False)
            (case/'region.cfg').write_text(''.join(f'{k} {v}\n' for k,v in cfg.items()))
            record={'representative':rid,'checkpoint':str(cp),'W':w,'S':start,'E':end,
                    'multiplier':rep['multiplier'],'cluster_weight':rep['cluster_weight'],
                    'boundary_mode':'stable-backedge-header-pc','region_config':cfg}
            dump(case/'representative.json',record);records.append(record)
        except Exception as exc:
            rejected.append({'representative':rid,'screening_status':'FAIL','stage':'CONFIG_BASELINE','error':repr(exc)})
    summary={'records':records,'rejected':rejected,'representatives':len(meta)}
    dump(out/'summary.json',summary)
    return summary


def workload(root,spec,args):
    try:
        prepare_inputs(root,spec)
        status(root,spec.name,'DISCOVERY',repetitions=args.repetitions)
        with ThreadPoolExecutor(max_workers=args.repetitions) as discovery_pool:
            futures=[discovery_pool.submit(profile,root,spec,args,
                     root/'discovery'/spec.name/f'rep-{rep:03d}') for rep in range(args.repetitions)]
            for future in as_completed(futures):future.result()
        status(root,spec.name,'STABILITY_ANALYSIS')
        stable_map=stability(root,spec,args)
        if args.stage=='discovery':return {'status':'DISCOVERY_PASS'}
        status(root,spec.name,'CANONICAL_PROFILE')
        profile(root,spec,args,root/'profiles'/spec.name,stable_map)
        if args.stage=='canonical':return {'status':'CANONICAL_PASS'}
        status(root,spec.name,'CLUSTERING')
        meta=cluster(root,spec,args)
        targets={}
        for rid,item in meta.items():
            targets[str(item['checkpoint_region'])]=item.get('warmup',{}).get('start',item['simulation']['start'])
        for rid,marker in targets.items():
            status(root,spec.name,'CHECKPOINT',checkpoint_region=rid)
            result=generate_checkpoint(root,spec,args,rid,marker)
            if result['status']!='NORMAL_EXIT_PASS':raise ValueError('checkpoint smoke restore failed '+rid)
        status(root,spec.name,'PREPARE_WSE')
        configs=prepare_records(root,spec,meta)
        records=configs['records']
        results=list(configs['rejected'])
        for record in records:
            status(root,spec.name,'REPRESENTATIVE_QEMU_REPLAY',representative=record['representative'])
            path=root/'representative-validation'/spec.name/str(record['representative'])/'validation.json'
            if path.exists():
                assessment=json.loads(path.read_text())['assessment'];rid=record['representative']
            else:
                replay_args=argparse.Namespace(qemu=args.qemu,plugin=args.validation_plugin,
                    restorer=args.restorer,repetitions=2,tcg=args.tcg,
                    minimum_replays=2,max_effective_work_relative_error=.01,max_normalized_bbv_l1_distance=.05)
                try:
                    with QEMU_SLOTS:
                        rid,assessment=validator.validate_one(root,spec.name,record,replay_args)
                except Exception as exc:
                    rid=record['representative']
                    assessment={'screening_status':'FAIL','error':repr(exc)}
            results.append({'representative':rid,**assessment})
        summary={'status':'PASS' if all(r['screening_status']=='PASS' for r in results) else 'INCOMPLETE',
                 'representatives':len(results),'unique_w':len(targets),'cases':results}
        dump(root/'representative-validation'/spec.name/'summary.json',summary)
        return summary
    except Exception as exc:
        result={'status':'FAIL','error':repr(exc)}
        dump(root/'failures'/spec.name/'failure.json',result)
        status(root,spec.name,'FAILED',error=repr(exc))
        return result


def main():
    global QEMU_SLOTS
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--plugin',type=Path,required=True)
    p.add_argument('--validation-plugin',type=Path,required=True)
    p.add_argument('--qemu',type=Path,default=QEMU)
    p.add_argument('--restorer',type=Path,default=RESTORER)
    p.add_argument('--repetitions',type=int,default=3)
    p.add_argument('--workers',type=int,default=3)
    p.add_argument('--interval',type=int,default=10_000_000)
    p.add_argument('--tile-work',type=int,default=1_000_000)
    p.add_argument('--tcg',choices=['single','multi'],default='multi')
    p.add_argument('--only',action='append',default=[])
    p.add_argument('--stage',choices=['discovery','canonical','all'],default='all')
    args=p.parse_args()
    if args.repetitions<2 or args.workers<1 or args.tile_work<1:raise ValueError('invalid repetition/concurrency/tile settings')
    for key in ['root','plugin','validation_plugin','qemu','restorer']:setattr(args,key,getattr(args,key).resolve())
    args.root.mkdir(parents=True,exist_ok=True)
    for path in [args.plugin,args.validation_plugin,args.qemu,args.restorer]:
        if not path.is_file():raise FileNotFoundError(path)
    dump(args.root/'run-contract.json',{k:str(v) if isinstance(v,Path) else v for k,v in vars(args).items()})
    QEMU_SLOTS=threading.BoundedSemaphore(args.workers)
    specs=[s for s in workload_specs(2) if not args.only or s.name in args.only]
    if not specs or set(args.only)-{s.name for s in specs}:raise ValueError('unknown workload')
    results={}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures={pool.submit(workload,args.root,s,args):s.name for s in specs}
        for future in as_completed(futures):
            name=futures[future];results[name]=future.result()
            status(args.root,name,results[name]['status'])
    dump(args.root/'batch-results.json',{'stage':args.stage,'workloads':results,
         'status':'PASS' if all(r['status'].endswith('PASS') for r in results.values()) else 'INCOMPLETE'})


if __name__=='__main__':main()
