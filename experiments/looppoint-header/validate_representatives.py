"""QEMU-side replay screening. Without --replay, audit existing evidence only."""
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

SRC=Path(__file__).resolve().parent
PIPE=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch/looppoint-experiments/20261118-splash2-riscv-test')
DEFAULT_POLICY={'minimum_replays':2,'max_effective_work_relative_error':0.01,
                'max_normalized_bbv_l1_distance':0.05}

def load(p):return json.loads(Path(p).read_text())
def sha(p):
    h=hashlib.sha256()
    with Path(p).open('rb') as f:
        for b in iter(lambda:f.read(1048576),b''):h.update(b)
    return h.hexdigest()

def dump(p,obj):
    p=Path(p);p.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=p.parent,prefix=p.name+'.',suffix='.tmp')
    try:
        with os.fdopen(fd,'w') as f:json.dump(obj,f,indent=2,allow_nan=False);f.write('\n')
        os.replace(tmp,p)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def canonical_config(cfg):
    return {k:(int(str(v),0) if k.endswith(('_pc','_count','_baseline','_target')) or k in ('version','region','app_begin','app_end','warmup_regions','cpu_frequency_hz','effective_diagnostics','expected_warmup_effective','expected_measurement_effective') else v)
            for k,v in cfg.items() if k!='output'}

def checked_policy(policy):
    p=dict(policy)
    if not isinstance(p.get('minimum_replays'),int) or p['minimum_replays']<2:raise ValueError('minimum_replays must be >=2')
    for k,limit in [('max_effective_work_relative_error',1),('max_normalized_bbv_l1_distance',2)]:
        v=p.get(k)
        if not isinstance(v,(int,float)) or not math.isfinite(v) or not 0<=v<=limit:raise ValueError('invalid screening policy '+k)
    return p

def normalized_distance(a,b):
    na=sum(a.values());nb=sum(b.values())
    if na<=0 or nb<=0:return None
    return sum(abs(a.get(k,0)/na-b.get(k,0)/nb) for k in a.keys()|b.keys())

def assess(runs,reference,policy):
    policy=checked_policy(policy);details=[]
    enough=len(runs)>=policy['minimum_replays']
    for run in runs:
        o=run.get('observation',{});normal=run.get('returncode')==0 and run.get('normal_exit') is True and run.get('good_trap') is True
        order=(o.get('start_hits')==1 and o.get('end_hits')==1 and o.get('order_error') is False
               and o.get('counts_valid') is True and o.get('user_privilege_available')==[True,True])
        work=o.get('work',[]);raw=o.get('raw_work',[]);vec=o.get('bbv',{});rawvec=o.get('raw_bbv',{})
        valid=(len(work)==len(raw)==2 and isinstance(vec,dict) and isinstance(rawvec,dict)
               and all(isinstance(v,int) and v>=0 for v in [*work,*raw,*vec.values(),*rawvec.values()])
               and all(raw[h]>=work[h] for h in (0,1)) and sum(vec.values())==sum(work)
               and sum(rawvec.values())==sum(raw) and o.get('unmapped_instructions')==0
               and all(v<=rawvec.get(k,0) for k,v in vec.items()))
        if valid:
            valid=all(sum(v for k,v in vec.items() if k.startswith(f'hart{h}:'))==work[h] and
                      sum(v for k,v in rawvec.items() if k.startswith(f'hart{h}:'))==raw[h] for h in (0,1))
        error=abs(sum(work)/sum(reference['work'])-1) if valid and sum(reference['work']) else None
        distance=normalized_distance(vec,reference['bbv']) if valid else None
        work_ok=(valid and error is not None and distance is not None and error<=policy['max_effective_work_relative_error'] and distance<=policy['max_normalized_bbv_l1_distance'])
        details.append({'normal_exit':normal,'endpoint_order':order,'work_screen':work_ok,
                        'effective_work_relative_error':error,'normalized_bbv_l1_distance':distance})
    # Pairwise check catches two replays on opposite sides of the reference tolerance.
    pair=[]
    for i,a in enumerate(runs):
        for b in runs[i+1:]:
            av=a.get('observation',{}).get('bbv',{});bv=b.get('observation',{}).get('bbv',{})
            dist=normalized_distance(av,bv)
            an=sum(a.get('observation',{}).get('work',[]));bn=sum(b.get('observation',{}).get('work',[]))
            err=abs(an/bn-1) if bn else None
            pair.append(dist is not None and dist<=policy['max_normalized_bbv_l1_distance'] and err is not None and err<=policy['max_effective_work_relative_error'])
    def stage(k):return 'PASS' if enough and all(x[k] for x in details) else 'FAIL'
    normal=stage('normal_exit');order=stage('endpoint_order');work='PASS' if enough and all(x['work_screen'] for x in details) and all(pair) else 'FAIL'
    return {'normal_exit':normal,'endpoint_order':order,'work_screen':work,
            'screening_status':'PASS' if normal==order=='PASS' else 'FAIL',
            'work_action':'WARN_ONLY',
            'work_warnings':[] if work=='PASS' else ['Effective work/BBV differs or is incomplete; counts are diagnostic and do not veto endpoint admission.'],
            'effective_work_diagnostics':[r.get('observation',{}).get('effective_work_diagnostics') for r in runs],
            'replays':len(runs),'details':details,'pairwise_work_screen':all(pair) if pair else False,
            'numeric_output_equivalence':'NOT_VALIDATED','performance_accuracy':'NOT_VALIDATED',
            'semantic_task_equivalence':'NOT_PROVEN','policy':policy}

def reference_region(root,name,rid):
    with (root/'profiles'/name/'profile/looppoint-regions.jsonl').open() as stream:
        for line in stream:
            r=json.loads(line)
            if r.get('type')=='region' and str(r['index'])==str(rid):return r
    raise ValueError('reference profile region missing')

def identity(root,name,record,qemu,plugin,restorer):
    maps=root/'maps'/name;mp=load(maps/'map-summary.json');prof=load(root/'profiles'/name/'identity.json')
    image_root=root/'images' if (root/'images'/name/'image.json').exists() else PIPE/'images'
    image=load(image_root/name/'image.json')
    if sha(mp['binary'])!=mp['binary_sha256'] or mp['binary_sha256']!=prof['binary_sha256'] or image['binary_sha256']!=prof['binary_sha256']:raise ValueError('binary/map/profile identity mismatch')
    if image['argv']!=prof['argv'] or sha(image['firmware'])!=prof['firmware_sha256']:raise ValueError('input/firmware identity mismatch')
    if sha(qemu)!=prof['qemu_sha256']:raise ValueError('QEMU changed since profile')
    cfg=record['region_config'];cp=Path(record['checkpoint']);side=load(str(cp)+'.markers.json')['pc_counts']
    for label in ('start','end'):
        pc=cfg[label+'_pc'];count=int(str(cfg[label+'_count']),0);baseline=int(str(cfg[label+'_baseline']),0)
        if cfg[label+'_kind']!='pc' or int(side.get(pc,0))!=baseline:raise ValueError('PC marker baseline mismatch')
        if baseline>=count:raise ValueError('target already passed at checkpoint')
    if str(cfg['start_pc'])==str(cfg['end_pc']) and int(str(cfg['start_count']),0)>=int(str(cfg['end_count']),0):raise ValueError('same-PC markers not increasing')
    files={'checkpoint':cp,'sidecar':Path(str(cp)+'.markers.json'),'qemu':Path(qemu),'validation_plugin':Path(plugin),'restorer':Path(restorer),
           'map_summary':maps/'map-summary.json','static_blocks':maps/'static-blocks.tsv','sync_ranges':maps/'sync-ranges.tsv',
           'binary':Path(mp['binary']),'firmware':Path(image['firmware']),'profile_identity':root/'profiles'/name/'identity.json',
           'profile_vectors':root/'profiles'/name/'profile/looppoint-regions.jsonl','cluster_metadata':root/'clusters'/name/'looppoint.json'}
    return {'schema':1,'workload':name,'representative':str(record['representative']),
            'config':canonical_config(cfg),'W':record['W'],'S':record['S'],'E':record['E'],
            'multiplier':record['multiplier'],'cluster_weight':record['cluster_weight'],
            'replay_contract':{'harts':2,'ram':'512M','cpu':'rv64,v=false,h=false,smstateen=true,sv48=false,sv57=false','interval':'[S,E) before instruction callbacks'},
            'files':{k:{'path':str(p.resolve()),'sha256':sha(p)} for k,p in files.items()}}

def read_run(row,name,cfg):
    paths=row['files']
    for meta in paths.values():
        if sha(meta['path'])!=meta['sha256']:raise ValueError('validation evidence changed')
    if 'config' not in paths or canonical_config(dict(line.split(None,1) for line in Path(paths['config']['path']).read_text().splitlines()))!=canonical_config(cfg):
        raise ValueError('replay config does not match representative')
    o=load(paths['observation']['path'])
    # Do not trust a report's own order/count status. Recompute from events.
    events=o.get('events',[]);s=[e for e in events if e.get('kind')=='S'];e=[e for e in events if e.get('kind')=='E']
    matching=(int(o.get('start_pc',0))==int(str(cfg['start_pc']),0) and int(o.get('end_pc',0))==int(str(cfg['end_pc']),0) and
              int(o.get('start_target',0))==int(str(cfg['start_count']),0) and int(o.get('end_target',0))==int(str(cfg['end_count']),0))
    counts_ok=matching and all(x['count']==int(str(cfg['start_count' if x['kind']=='S' else 'end_count']),0) for x in s+e)
    o['start_hits']=len(s);o['end_hits']=len(e);o['counts_valid']=counts_ok
    o['order_error']=not(len(s)==len(e)==1 and events.index(s[0])<events.index(e[0]))
    stdout=Path(paths['stdout']['path']).read_text(errors='replace');uart=Path(paths['uart']['path']).read_text(errors='replace')
    return {'observation':o,'returncode':row['returncode'],
            'normal_exit':f'SPLASH_EXIT workload={name} wait_status=0' in uart,
            'good_trap':'Hit GOOD TRAP' in stdout and 'Hit BAD TRAP' not in stdout}

def require_validation(root,name,record,restorer):
    path=Path(root)/'representative-validation'/name/str(record['representative'])/'validation.json'
    if not path.exists():raise ValueError(f'QEMU representative validation missing: {path}')
    report=load(path);ident=report['identity'];files=ident['files']
    current=identity(Path(root),name,record,files['qemu']['path'],files['validation_plugin']['path'],restorer)
    if current!=ident:raise ValueError('QEMU validation is stale: checkpoint/config/maps/input changed')
    policy=checked_policy(report['policy'])
    if any(policy[k]>DEFAULT_POLICY[k] for k in ('max_effective_work_relative_error','max_normalized_bbv_l1_distance')):
        raise ValueError('validation policy weaker than EMU admission policy')
    runs=[read_run(x,name,record['region_config']) for x in report['runs']]
    result=assess(runs,reference_region(Path(root),name,record['representative']),report['policy'])
    if result['screening_status']!='PASS':raise ValueError(f'QEMU validation rejected representative {record["representative"]}: {result}')
    return result

def validate_one(root,name,record,args):
    rid=str(record['representative']);out=root/getattr(args,'validation_subdir','representative-validation')/name/rid
    out.mkdir(parents=True,exist_ok=True)
    # This manifest is only published after all requested replays; preserve old one.
    if (out/'validation.json').exists():raise ValueError('validation exists; use a fresh library/output root, do not overwrite evidence')
    ident=identity(root,name,record,args.qemu,args.plugin,args.restorer)
    attempt=out/('attempt-'+uuid.uuid4().hex[:12]);attempt.mkdir()
    runs=[];decoded=[]
    for index in range(args.repetitions):
        work=attempt/str(index);work.mkdir();cfg=dict(record['region_config']);cfg['output']=str(work/'unused-emu-output.json')
        config=work/'region.cfg';config.write_text(''.join(f'{k} {v}\n' for k,v in cfg.items()))
        obs=work/'observation.json';uart=work/'uart.txt';stdout=work/'qemu.out';stderr=work/'qemu.err'
        cmd=[str(args.qemu),'-m','512M','-smp','2','-cpu','rv64,v=false,h=false,smstateen=true,sv48=false,sv57=false','-nographic','-monitor','none',
             '-serial','file:'+str(uart),'-accel','tcg,thread='+args.tcg,
             '-M','nemu,checkpoint='+record['checkpoint']+',gcpt-restore='+str(args.restorer),
             '-plugin',str(args.plugin)+',config='+str(config)+',blocks='+str(root/'maps'/name/'static-blocks.tsv')+',exclude='+str(root/'maps'/name/'sync-ranges.tsv')+',roi-end='+load(root/'maps'/name/'map-summary.json')['roi_end']+',out='+str(obs)]
        operations=root/'static-v3'/name/'sync-operations.tsv'
        if operations.exists():cmd[-1]+= ',sync-operations='+str(operations)
        dump(work/'command.json',cmd)
        env=os.environ.copy();env.pop('LD_PRELOAD',None);env.pop('PYTHONPATH',None)
        start=time.time()
        with stdout.open('w') as o,stderr.open('w') as e:
            child=subprocess.Popen(cmd,cwd=work,env=env,stdout=o,stderr=e,start_new_session=True)
            dump(work/'status.json',{'status':'RUNNING','pid':child.pid,'started_at':start})
            rc=child.wait() # No host wall timeout.
        paths={'observation':obs,'config':config,'uart':uart,'stdout':stdout,'stderr':stderr,'command':work/'command.json'}
        if not all(p.exists() for p in paths.values()):raise ValueError(f'incomplete validation replay: {work}')
        row={'returncode':rc,'tcg':args.tcg,'wall_seconds':time.time()-start,'files':{k:{'path':str(p),'sha256':sha(p)} for k,p in paths.items()}}
        dump(work/'result.json',row);runs.append(row);decoded.append(read_run(row,name,cfg))
    # Detect inputs changing while replay was running.
    if ident!=identity(root,name,record,args.qemu,args.plugin,args.restorer):raise ValueError('inputs changed during QEMU validation')
    result=assess(decoded,reference_region(root,name,rid),DEFAULT_POLICY)
    if getattr(args,'validation_subdir','representative-validation') != 'representative-validation':
        result['validation_subdir']=args.validation_subdir
    result['effective_work_filter_contract']='unconditional ranges plus operation-context exclusions; same runtime observer as source profiling when sync-operations map is provided'
    result['profile_expected_effective']={phase:record['region_config'].get('expected_'+phase+'_effective') for phase in ('warmup','measurement')}
    dump(out/'validation.json',{'identity':ident,'policy':DEFAULT_POLICY,'runs':runs,'assessment':result,'updated_at':time.time(),
         'meaning':'replay screening only; no numerical/task/performance correctness proof'})
    if result['screening_status']!='PASS' or result['work_screen']!='PASS':
        from boundary_candidates import propose
        regions=[]
        with (root/'profiles'/name/'profile/looppoint-regions.jsonl').open() as stream:
            for line in stream:
                row=json.loads(line)
                if row.get('type')=='region' and abs(row['index']-int(rid))<8:regions.append(row)
        headers={r['header_pc'] for r in load(root/'maps'/name/'map-summary.json')['loop_headers']}
        candidates=propose(regions,int(rid),headers)
        dump(out/'boundary-candidates.json',{'original_representative':rid,'validated':False,
             'scope':'preview only; changes require new profiling/clustering/checkpoint identities',
             'candidates':candidates})
    return rid,result

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True);p.add_argument('--workload',required=True)
    p.add_argument('--replay',action='store_true',help='explicitly launch restored QEMU; absent means read-only evidence audit')
    p.add_argument('--representative',action='append');p.add_argument('--qemu',type=Path)
    p.add_argument('--plugin',type=Path);p.add_argument('--restorer',type=Path)
    p.add_argument('--workers',type=int,default=2);p.add_argument('--repetitions',type=int,default=2)
    p.add_argument('--tcg',choices=['single','multi'],default='multi')
    args=p.parse_args();root=args.root.resolve()
    args.restorer=(args.restorer or root/'boot/restorer-fpstate-msip.bin').resolve()
    records=load(root/'wse-configs'/args.workload/'summary.json')['records']
    if args.representative:
        wanted=set(args.representative);records=[r for r in records if str(r['representative']) in wanted]
        if len(records)!=len(wanted):raise ValueError('unknown or duplicate representative')
    if args.workers<1 or args.repetitions<2:raise ValueError('workers>=1 and repetitions>=2 required')
    if args.replay and (not args.qemu or not args.plugin):raise ValueError('--replay requires --qemu and --plugin')
    if args.qemu:args.qemu=args.qemu.resolve()
    if args.plugin:args.plugin=args.plugin.resolve()
    results=[]
    if args.replay:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures={pool.submit(validate_one,root,args.workload,r,args):r for r in records}
            for f in as_completed(futures):
                r=futures[f]
                try:rid,result=f.result();results.append({'representative':rid,**result})
                except Exception as exc:results.append({'representative':str(r['representative']),'screening_status':'FAIL','error':repr(exc)})
    else:
        for r in records:
            try:result=require_validation(root,args.workload,r,args.restorer);results.append({'representative':str(r['representative']),**result})
            except Exception as exc:results.append({'representative':str(r['representative']),'screening_status':'NOT_ADMITTED','error':str(exc)})
    report={'status':'PASS' if results and all(x['screening_status']=='PASS' for x in results) else 'INCOMPLETE','cases':results,'qemu_launched':args.replay}
    if args.replay:dump(root/'representative-validation'/args.workload/'summary.json',report)
    print(json.dumps(report,indent=2));return 0 if report['status']=='PASS' else 1

if __name__=='__main__':raise SystemExit(main())
