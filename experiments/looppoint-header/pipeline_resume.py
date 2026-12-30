#!/usr/bin/env python3
"""Explicit-input LoopPoint continuation without historical Python dependencies.

Every workload advances as its own prerequisites finish. Raw capture, restore,
output-oracle and target-cycle validation remain separate states.
"""
import argparse
from lp_pipeline.files import sha, dump, load
from concurrent.futures import ThreadPoolExecutor,as_completed
from collections import Counter
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

HERE=Path(__file__).resolve().parent
CPU='rv64,v=false,h=false,smstateen=true,sv48=false,sv57=false'
LOCK=threading.Lock()



def rows(path):
    with Path(path).open() as stream:
        for line in stream:
            if line.strip():yield json.loads(line)


def common(qemu,tcg='multi'):
    return [str(qemu),'-m','512M','-smp','2','-cpu',CPU,'-nographic','-monitor','none','-accel','tcg,thread='+tcg]


def checkpoint_command(qemu,firmware,targets,output,workload,uart,tcg='single'):
    return common(qemu,tcg)+['-serial','file:'+str(uart),'-M',f'nemu,workload=splash2-{workload},output-base-dir={output},config-name=looppoint,checkpoint-mode=LoopPointCheckpoint,looppoint-targets={targets}','-bios',str(firmware)]


def restore_command(qemu,cp,restorer,uart,tcg):
    return common(qemu,tcg)+['-serial','file:'+str(uart),'-M',f'nemu,checkpoint={cp},gcpt-restore={restorer}']


def normalize_oracle(text):
    return [line.strip() for line in text.replace('\r','').splitlines()
            if re.search(r'PASSED: All keys in place\.|TEST PASSED|TEST FAILED|FAILED:|CHECKSUM\s*[:=]',line,re.I)]


def compare_oracle(reference,replay,workload):
    a=normalize_oracle(reference);b=normalize_oracle(replay)
    failed=bool(re.search(r'TEST FAILED|FAILED:',replay,re.I))
    status='FAIL' if failed or a and a!=b else 'PASS' if a and a==b else 'NOT_VALIDATED'
    return {'workload':workload,'numeric_correctness':status,'numeric_oracle_present':bool(a),
            'reference_oracle':a,'restored_oracle':b,
            'meaning':'Explicit benchmark self-check/checksum only; timings and normal exit are not numeric oracles.'}


def next_phase(state):
    for k,phase in [('profile','PROFILE'),('review','READ_ONLY_REVIEW'),('cluster','CLUSTER'),('checkpoint','CHECKPOINT'),('replay','REPLAY')]:
        if state.get(k)!='PASS':return phase
    return 'PERFORMANCE_PREFLIGHT'


def stage(root,w,name,**extra):
    with LOCK:
        path=root/'status'/f'{w}.json';old=load(path) if path.exists() else {}
        old.update(stage=name,updated_at=time.time(),**extra);dump(path,old)
    print(json.dumps({'workload':w,'stage':name,**extra}),flush=True)


def execute(command,out,label):
    out.mkdir(parents=True,exist_ok=True);dump(out/(label+'.command.json'),command)
    start=time.time()
    with (out/(label+'.stdout')).open('w') as o,(out/(label+'.stderr')).open('w') as e:
        child=subprocess.Popen(command,cwd=out,stdout=o,stderr=e,start_new_session=True)
        dump(out/(label+'.process.json'),{'pid':child.pid,'started_at':start,'status':'RUNNING'})
        code=child.wait()
    dump(out/(label+'.process.json'),{'pid':child.pid,'started_at':start,'returncode':code,'wall_seconds':time.time()-start,'status':'EXITED'})
    return code


def bbv_options(mapping,blocks,*,validation=False):
    if mapping.get('basic_block_source')=='qemu-tcg-tb':return ['bbv-source=tcg-tb']
    return [f'{"blocks" if validation else "static-blocks"}={blocks}']


def profile(a,w,rep,phase,boundary=None,extra_plugins=()):
    source=a.prior/'validation'/w
    out=a.root/phase/w/f'rep-{rep:03d}';out.mkdir(parents=True,exist_ok=False)
    static=source/'static-v3'/w;mapping=load(static/'map-summary.json')
    image_path=source/'images'/w/'image.json';image=load(image_path);firmware=Path(image['firmware'])
    if sha(mapping['binary'])!=mapping['binary_sha256'] or image['binary_sha256']!=mapping['binary_sha256'] or sha(firmware)!=image['firmware_sha256']:
        raise ValueError('ELF/firmware contract mismatch')
    maps=out/'runtime-map';maps.mkdir()
    if mapping.get('basic_block_source')!='qemu-tcg-tb':
        shutil.copy2(static/'static-blocks.tsv',maps/'static-blocks.tsv')
    active=source/'final'/w/'filter-ranges.tsv';shutil.copy2(active,maps/'sync-ranges.tsv')
    marks=load(static/'static-mark-map.json')
    if boundary:
        for name in ['stable-map.tsv','audit-markers.tsv','barrier-markers.txt','eligible-loop-headers.tsv']:shutil.copy2(boundary/name,maps/name)
    else:
        barriers=sorted({r['pc'] for r in marks['candidates'] if r['type']=='BARRIER_COMPLETE'},key=lambda x:int(x,16))
        (maps/'barrier-markers.txt').write_text(''.join(pc+'\n' for pc in barriers))
        (maps/'audit-markers.tsv').write_text(''.join(f"{r['pc']}\t{r['type']}\t{r['trigger']}\n" for r in marks['candidates'] if r['type'] in ['TEAM_FORK_BEGIN','TEAM_JOIN_COMPLETE']))
    plugin=a.root/'tools'/('libprofile-canonical.so' if boundary else 'libprofile-apply.so')
    opts=[str(plugin),f'target={out}/profile',f'workload=splash2-{w}','interval=10000000',
        f"app-begin={mapping['app_begin']}",f"app-end={mapping['app_end']}",f"marker-begin={mapping['app_begin']}",f"marker-end={mapping['app_end']}",
        'harts=2',f"roi-begin={mapping['roi_begin']}",f"roi-end={mapping['roi_end']}",f'sync-ranges={maps}/sync-ranges.tsv',
        'boundary-mode=gem5-backedge','tile-work=1000000',f'barrier-markers={maps}/barrier-markers.txt',f'audit-markers={maps}/audit-markers.tsv',
        f'sync-operations={static}/sync-operations.tsv','sync-context-apply=true']
    opts+=bbv_options(mapping,maps/'static-blocks.tsv')
    if boundary:opts += [f'stable-map={maps}/stable-map.tsv',f'eligible-loop-headers={maps}/eligible-loop-headers.tsv','region-tolerance-pct=3']
    command=common(a.qemu,a.tcg)+['-M','nemu','-bios',str(firmware),'-plugin',','.join(opts),'-serial','file:'+str(out/'uart.log')]
    for extra in extra_plugins:command+=['-plugin',extra]
    identity={'binary_sha256':mapping['binary_sha256'],'firmware_sha256':sha(firmware),'qemu':str(a.qemu),'qemu_sha256':sha(a.qemu),
        'plugin_sha256':sha(plugin),'harts':2,'tcg':a.tcg,'argv':image['argv'],'image_argv':image['argv'],'image_stdin':image.get('stdin'),
        'filter_map_sha256':sha(active),'candidate_filter_map_sha256':sha(static/'static-filter-ranges.tsv'),
        'sync_operations_sha256':sha(static/'sync-operations.tsv'),'sync_context_apply':True,'source':str(source),'binary':mapping['binary'],'extra_plugins':list(extra_plugins),'bbv_source':mapping.get('bbv_source','static'),'bbv_identity':'riscv-tcg-tb-v1-content-sha256-64' if mapping.get('basic_block_source')=='qemu-tcg-tb' else 'static-block-start-pc'}
    dump(out/'identity.json',identity)
    rc=execute(command,out,'qemu');uart=(out/'uart.log').read_text(errors='replace')
    region_path=out/'profile/looppoint-regions.jsonl';region_rows=[r for r in rows(region_path) if r.get('type')=='region'];footers=[r for r in rows(region_path) if r.get('type')=='complete']
    if rc or len(footers)!=1 or not footers[0]['roi_end_seen'] or f'SPLASH_EXIT workload={w} wait_status=0' not in uart:raise ValueError('profile incomplete')
    if mapping.get('basic_block_source')=='qemu-tcg-tb':
        if not (out/'profile/tb-features.jsonl').is_file() or footers[0].get('bbv_definition')!='hart_x_tcg_TB_instruction_weight':raise ValueError('TCG TB BBV receipt missing')
    if any(sum(r['work'])!=sum(r['bbv'].values()) or sum(r['work'])!=sum(r['global_bbv'].values()) for r in region_rows):raise ValueError('BBV accounting mismatch')
    dump(out/'result.json',{'status':'PASS','returncode':rc,'roi_complete':True,'regions':len(region_rows),'effective_work':sum(sum(r['work']) for r in region_rows)})
    if boundary:
        selections=list(rows(out/'profile/boundary-selections.jsonl'))
        if len(selections)!=len(region_rows)-1 or any(x['status']!='SELECTED' or abs(x['error_percent'])>3.000001 for x in selections):raise ValueError('region selection outside contract')
        dump(out/'profile/audit.json',{'status':'PASS','regions':len(region_rows),'meaning':'Structural accounting/window audit only'})
    # Verify operation scopes from streaming evidence, without historical runner imports.
    footer=None
    for event in rows(out/'profile/sync-events.jsonl'):
        if event['event']=='COMPLETE':footer=event
    if not footer or not footer['roi_end_seen'] or footer['entries']!=footer['returns'] or footer['missing_registers'] or footer['open_scopes_at_exit'] or footer.get('protocol_conflicts',0):raise ValueError('operation evidence incomplete')
    if boundary:return out
    from lp_pipeline.validation.profile import summarize_profile
    data=summarize_profile(run_id=f'apply-{rep}',binary=mapping['binary'],pc_audit=out/'profile/instruction-pcs.jsonl',
        regions=region_path,loops=out/'profile/looppoint-loops.jsonl',barriers=out/'profile/looppoint-barriers.jsonl',tile_work=1000000,
        static_mark_events=out/'profile/mark-events.jsonl',active_filter_map=maps/'sync-ranges.tsv',filter_mode='apply',
        candidate_filter_map_sha256=identity['candidate_filter_map_sha256'])
    dump(out/'dynamic-profile.json',data);return data


def checkpoint(a,w,rid,marker):
    out=a.root/'checkpoints'/w/rid;out.mkdir(parents=True,exist_ok=False)
    targets=out/'target.tsv';targets.write_text(f"{rid}\t{marker['pc']}\t{marker['count']}\tpc\n")
    firmware=a.prior/'validation'/w/'images'/w/'firmware.bin'
    command=checkpoint_command(a.qemu,firmware,targets,out/'generated',w,out/'generate.uart',a.tcg)
    rc=execute(command,out,'generate');cp=out/'generated/looppoint'/f'splash2-{w}'/rid/f'_{rid}_1.zstd'
    if rc or not cp.exists():raise ValueError('checkpoint generation failed')
    subprocess.run(['zstd','-t',str(cp)],check=True,capture_output=True)
    side=load(str(cp)+'.markers.json');counts=side['pc_counts']
    if int(counts.get(marker['pc'],0))!=int(marker['count'])-1:raise ValueError('pre-instruction save baseline mismatch')
    log=(out/'generate.stderr').read_text(errors='replace')
    if any(f'buffer {h} serialize success' not in log for h in range(2)):raise ValueError('all-hart serialization receipt missing')
    dump(out/'generation-result.json',{'status':'PASS','checkpoint':str(cp),'W':marker,'checkpoint_sha256':sha(cp),
        'firmware_sha256':sha(firmware),'qemu_sha256':sha(a.qemu),'restorer_sha256':sha(a.restorer),'harts':2,'tcg':a.tcg})
    rc=execute(restore_command(a.qemu,cp,a.restorer,out/'restore.uart',a.tcg),out,'restore')
    uart=(out/'restore.uart').read_text(errors='replace');stdout=(out/'restore.stdout').read_text(errors='replace')
    normal=rc==0 and f'SPLASH_EXIT workload={w} wait_status=0' in uart and 'Hit GOOD TRAP' in stdout and 'Hit BAD TRAP' not in stdout
    reference=(a.root/'canonical'/w/'rep-000/uart.log').read_text(errors='replace');oracle=compare_oracle(reference,uart,w)
    result={'status':'NORMAL_EXIT_PASS' if normal else 'FAIL','checkpoint':str(cp),'returncode':rc,'normal_exit':normal,**oracle,'performance_accuracy':'NOT_VALIDATED'}
    dump(out/'restore-result.json',result)
    if not normal or oracle['numeric_correctness']=='FAIL':raise ValueError('checkpoint restore failed')
    return cp


def replay(a,w,key,record,rep,meta):
    out=a.root/'replay'/w/str(key)/f'rep-{rep:03d}';out.mkdir(parents=True,exist_ok=False)
    cp=Path(record['checkpoint']);side=load(str(cp)+'.markers.json')['pc_counts'];s=record['simulation']['start'];e=record['simulation']['end']
    cfg={'version':2,'region':int(key),'app_begin':meta['app_begin'],'app_end':meta['app_end'],
        'warmup_regions':record.get('warmup_region_count',0),'start_pc':s['pc'],'start_baseline':side.get(s['pc'],0),'start_count':s['count'],'start_target':0,'start_kind':'pc',
        'end_pc':e['pc'],'end_baseline':side.get(e['pc'],0),'end_count':e['count'],'end_target':0,'end_kind':'pc','output':str(out/'unused.json')}
    if int(cfg['start_baseline'])>=int(s['count']) or int(cfg['end_baseline'])>=int(e['count']):raise ValueError('checkpoint already passed S/E')
    config=out/'region.cfg';config.write_text(''.join(f'{k} {v}\n' for k,v in cfg.items()))
    static=a.prior/'validation'/w/'static-v3'/w
    block_options=','.join(bbv_options(meta,static/'static-blocks.tsv',validation=True))
    command=restore_command(a.qemu,cp,a.restorer,out/'uart.log',a.tcg)+['-plugin',
        f"{a.root}/tools/libvalidate.so,config={config},{block_options},exclude={a.prior}/validation/{w}/final/{w}/filter-ranges.tsv,roi-end={meta['roi_end']},out={out}/observation.json,sync-operations={static}/sync-operations.tsv"]
    rc=execute(command,out,'qemu');o=load(out/'observation.json');events=o['events']
    if meta.get('basic_block_source')=='qemu-tcg-tb' and (o.get('bbv_source')!='tcg-tb' or not (out/'observation.json.tb-features.jsonl').is_file()):raise ValueError('restore did not use TCG TB BBV')
    endpoint=len(events)==2 and [x['kind'] for x in events]==['S','E'] and [int(x['count']) for x in events]==[int(s['count']),int(e['count'])] and not o['order_error']
    uart=(out/'uart.log').read_text(errors='replace');normal=rc==0 and f'SPLASH_EXIT workload={w} wait_status=0' in uart
    reference=[x for x in rows(a.root/'canonical'/w/'rep-000/profile/looppoint-regions.jsonl') if x.get('type')=='region'][int(key)]
    from validate_representatives import normalized_distance
    glob=Counter()
    for k,v in o['bbv'].items():glob[k.split(':',1)[-1]]+=v
    count=sum(o['work']);expected=sum(reference['work']);oracle=compare_oracle((a.root/'canonical'/w/'rep-000/uart.log').read_text(errors='replace'),uart,w)
    result={'status':'ENDPOINT_EXIT_PASS' if endpoint and normal else 'FAIL','endpoint_order':endpoint,'normal_exit':normal,'representative':key,'rep':rep,
        'effective_work':count,'reference_effective_work':expected,'work_relative_error':abs(count/expected-1),
        'global_bbv_l1':normalized_distance(dict(glob),reference['global_bbv']),'hart_bbv_l1':normalized_distance(o['bbv'],reference['bbv']),
        'events':events,**oracle,'performance_accuracy':'NOT_VALIDATED'}
    dump(out/'result.json',result);return result


def complete_from_profiles(a,w,dirs,*,loop_audit=None,stop_after='performance'):
    source=a.prior/'validation'/w;static=source/'static-v3'/w
    from lp_pipeline.regions.cluster import prepare_cluster
    reference=dirs[0]/'profile/looppoint-regions.jsonl'
    cluster=a.root/'clusters'/w
    request=prepare_cluster(a.root,w,reference,getattr(a,'warmup_regions',3))
    if request:
        stage(a.root,w,request['status'],regions=request['regions'])
        return request
    count=load(cluster/'looppoint-profile-report.json')['profile_region_count']
    metadata=load(cluster/'looppoint.json');stage(a.root,w,'CLUSTER_COMPLETE',regions=count,representatives=len(metadata))
    if stop_after=='regions':return {'workload':w,'status':'REGIONS_CLUSTERED','regions':count,'representatives':len(metadata)}
    # Only a hash-bound prewritten read-only review may admit checkpoint targets.
    review=load(a.root/'reviews'/f'{w}.json')
    if review['blocking_findings'] or review['map_modified_by_review'] or (loop_audit is not None and loop_audit['counts']['requires_dynamic_review']):raise ValueError('review blocks checkpoints')
    for p,digest in review['input_sha256'].items():
        if sha(p)!=digest:raise ValueError('reviewed source changed')
    from lp_pipeline.maps.admission import check_sample_markers
    admission=check_sample_markers(metadata,load(static/'static-mark-map.json'),
        (a.prior/'validation'/w/'final'/w/'filter-ranges.tsv').read_text(),
        load(static/'map-summary.json')['roi_begin'],load(static/'map-summary.json')['roi_end'])
    dump(a.root/'clusters'/w/'marker-admission.json',admission)
    targets={}
    for record in metadata.values():
        marker=(record.get('warmup') or {}).get('start',record['simulation']['start']);rid=str(record['checkpoint_region'])
        if rid in targets and targets[rid]!=marker:raise ValueError('conflicting W')
        targets[rid]=marker
    stage(a.root,w,'CHECKPOINT_RUNNING',tasks=len(targets))
    checkpoints={}
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        fs={pool.submit(checkpoint,a,w,rid,marker):rid for rid,marker in targets.items()}
        for f in as_completed(fs):checkpoints[fs[f]]=f.result()
    stage(a.root,w,'CHECKPOINT_RESTORE_COMPLETE',checkpoints=len(checkpoints))
    for record in metadata.values():record['checkpoint']=str(checkpoints[str(record['checkpoint_region'])])
    mapping=load(static/'map-summary.json');jobs=[(key,record,i) for key,record in metadata.items() for i in range(2)]
    stage(a.root,w,'REPLAY_RUNNING',tasks=len(jobs))
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        results=[f.result() for f in as_completed([pool.submit(replay,a,w,key,record,i,mapping) for key,record,i in jobs])]
    dump(a.root/'replay'/w/'summary.json',{'results':results,'numeric_correctness':'PASS' if all(x['numeric_correctness']=='PASS' for x in results) else 'NOT_VALIDATED',
        'endpoint_exit_pass':all(x['status']=='ENDPOINT_EXIT_PASS' for x in results),'performance_accuracy':'NOT_VALIDATED'})
    if any(x['status']!='ENDPOINT_EXIT_PASS' for x in results):raise ValueError('fixed marker replay failed')
    from qemu_roi_compare import compare_workload
    compare_workload(a.root,w,canonical_repetitions=len(dirs))
    if stop_after=='checkpoints':return {'workload':w,'status':'CHECKPOINTS_RESTORED_REPLAYED','checkpoints':len(checkpoints),'replays':len(results)}
    from run_roi_performance import continue_workload
    performance=continue_workload(a.root,w,getattr(a,'performance_backend',None))
    readiness_path=a.root/'roi-performance'/w/'comparison.json'
    stage(a.root,w,'QEMU_REPLAY_PASS_PERFORMANCE_BLOCKED' if performance['status'].startswith('BLOCKED') else 'PERFORMANCE_MEASURED',
        representatives=len(metadata),checkpoints=len(checkpoints),replays=len(results),
        performance_status=performance['status'],performance_readiness=str(readiness_path),
        numeric_correctness='PASS' if all(x['numeric_correctness']=='PASS' for x in results) else 'NOT_VALIDATED')
    return {'workload':w,'status':'QEMU_STAGES_FINISHED','checkpoints':len(checkpoints),'replays':len(results)}


def workload(a,w):
    try:
        source=a.prior/'validation'/w;static=source/'static-v3'/w
        stage(a.root,w,'APPLY_RUNNING',tasks=3)
        with ThreadPoolExecutor(max_workers=3) as pool:profiles=list(pool.map(lambda i:profile(a,w,i,'apply'),range(3)))
        from lp_pipeline.maps.audit import audit_dynamic_maps
        from lp_pipeline.maps.boundaries import build_boundary_inputs,write_boundary_inputs
        marks=load(static/'static-mark-map.json')
        audit=audit_dynamic_maps(load(static/'static-filter-candidates.json'),marks,profiles,region_length=10000000,max_marker_drift=.03,max_evidence_records=32)
        dump(a.root/'audit'/w/'applied.json',audit)
        boundary=a.root/'boundaries'/w;write_boundary_inputs(build_boundary_inputs(marks,audit,profiles),boundary)
        stage(a.root,w,'CANONICAL_RUNNING',tasks=3)
        with ThreadPoolExecutor(max_workers=3) as pool:dirs=list(pool.map(lambda i:profile(a,w,i,'canonical',boundary),range(3)))
        stage(a.root,w,'CANONICAL_COMPLETE')
        from lp_pipeline.validation.audit import audit_loops,profile_vectors,attach_compiler_conclusions
        scfg=load(a.prior/'scfg'/w/'scfg.json')
        graph_runs=[load(a.prior/'dcfg-ir'/w/f'rep-{i:03d}/profile/dcfg.json') for i in range(2)]
        loop_audit=audit_loops(scfg,[graph_runs[i%2] for i in range(3)],
            classification=load(a.prior/'compiler-final-reviewed'/w/'loop-classification.json'),
            candidates=load(a.prior/'candidates-v4'/f'{w}.json'),
            work_vectors=profile_vectors([d/'profile/looppoint-regions.jsonl' for d in dirs],scfg['binary_sha256']),allow_visit_proxy=True)
        attach_compiler_conclusions(loop_audit,scfg,a.prior/'evidence-v4'/w/'manifest.json')
        loop_audit['graph_reference_execution']='Historical same-ELF DCFG inventory only; current exact work comes from fresh profiles. Entries/backedges are reference-only.'
        dump(a.root/'dynamic-audit'/w/'audit.json',loop_audit)
        dump(a.root/'dynamic-audit'/w/'probe-request.json',loop_audit['probe_request'])
        return complete_from_profiles(a,w,dirs,loop_audit=loop_audit)
    except Exception as error:
        status='BLOCKED_LOOP_REVIEW' if str(error)=='review blocks checkpoints' else 'FAIL'
        stage(a.root,w,status,error=repr(error));return {'workload':w,'status':status,'error':repr(error)}


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--prior',type=Path,required=True)
    p.add_argument('--qemu',type=Path,required=True);p.add_argument('--restorer',type=Path,required=True);p.add_argument('--workloads',nargs='+',required=True)
    p.add_argument('--tcg',choices=['single','multi'],default='multi')
    p.add_argument('--performance-backend',type=Path,help='Explicit admitted backend launch descriptor; omit to prepare blocked measurement cases')
    a=p.parse_args()
    for name in ['root','prior','qemu','restorer']:setattr(a,name,getattr(a,name).resolve())
    if not a.qemu.is_file() or not a.restorer.is_file():raise FileNotFoundError('explicit QEMU/restorer required')
    dump(a.root/'run-contract.json',{'qemu':str(a.qemu),'qemu_sha256':sha(a.qemu),'restorer':str(a.restorer),'restorer_sha256':sha(a.restorer),
        'prior':str(a.prior),'workloads':a.workloads,'tcg':a.tcg,'harts':2,'policy':'all_ready_tasks; each workload advances immediately',
        'performance_backend':str(a.performance_backend.resolve()) if a.performance_backend else None,
        'performance_backend_sha256':sha(a.performance_backend) if a.performance_backend else None})
    with ThreadPoolExecutor(max_workers=len(a.workloads)) as pool:
        results=[f.result() for f in as_completed([pool.submit(workload,a,w) for w in a.workloads])]
    dump(a.root/'batch-result.json',{'results':results,'full_pipeline_complete':False,'performance_accuracy':'NOT_VALIDATED'})
    if any(x['status']=='FAIL' for x in results):raise SystemExit(1)
if __name__=='__main__':main()
