#!/usr/bin/env python3
"""Four-layer maps -> audited regions -> clusters -> fresh QEMU checkpoints.

All map decisions are deterministic. The review stage emits an evidence bundle
for the assistant; it is not an independent AI certification.
"""
from lp_pipeline.paths import ROOT
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import gc
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

HERE=ROOT
BASE=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch')
PIPE=BASE/'looppoint-experiments/20261118-splash2-riscv-test'
from lp_pipeline.legacy.run_map_audit_profile import run_profile
from lp_pipeline.validation.profile import summarize_profile
from lp_pipeline.maps.audit import audit_dynamic_maps
from lp_pipeline.maps.finalize import finalize_maps, write_outputs
from lp_pipeline.maps.boundaries import build_boundary_inputs, write_boundary_inputs
QEMU=BASE/'looppoint-experiments/20261118-matrix-openmp-full/build/qemu-system-riscv64'
LOCK=threading.Lock()
STATE={}


def dump(p,x):
    p=Path(p);p.parent.mkdir(parents=True,exist_ok=True)
    tmp=p.with_name(p.name+'.tmp');tmp.write_text(json.dumps(x,indent=2)+'\n');tmp.replace(p)
def load(p):return json.loads(Path(p).read_text())
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def report(root,w,stage,**more):
    with LOCK:
        existing=root/'batch-progress.json'
        if existing.exists():
            STATE.update(load(existing).get('workloads',{}))
        STATE[w]={'stage':stage,'updated_at':time.time(),**more}
        dump(root/'batch-progress.json',{'workloads':STATE,'updated_at':time.time(),'controller_pid':__import__('os').getpid()})
    print(w,stage,json.dumps(more),flush=True)


def jsonl_rows(path):
    with Path(path).open() as stream:
        for line in stream:
            yield json.loads(line)


def operation_gate(profile_dir, *, applying, operations=None, disassembly=None, admitted_wait_manifest=None):
    proven_ranges=[];proven_calls=set();wait_pcs=set()
    if admitted_wait_manifest:
        manifest=load(admitted_wait_manifest)
        source=manifest['inputs']['classification']
        if sha(source['path'])!=source['sha256']:
            raise ValueError('admitted wait classification changed')
        classified=load(source['path'])
        identity_path=profile_dir.parent/'identity.json'
        if identity_path.exists() and load(identity_path)['binary_sha256']!=manifest['binary_sha256']:
            raise ValueError('admitted wait/profile ELF mismatch')
        if classified['binary_sha256']!=manifest['binary_sha256']:
            raise ValueError('admitted wait ELF mismatch')
        if sha(profile_dir.parent/'runtime-map/sync-ranges.tsv')!=manifest['filter_map_sha256']:
            raise ValueError('applied wait filter map changed')
        for loop in classified['loops']:
            if loop['type']!='WAIT' or loop['decision']!='FILTER':continue
            evidence=loop.get('runtime_evidence',{}).get('run_evidence',[])
            if len(evidence)<2 or any(e.get('proven_episodes',0)<1 or e.get('unproven_episodes',1) or e.get('malformed_events',1) for e in evidence):
                raise ValueError('admitted wait lacks complete independent run evidence')
            wait_pcs.update(int(pc,16) for pc in loop['instruction_pcs'])
        requested={int(pc,16) for pc in manifest['new_filter_instruction_pcs']}
        if requested!=wait_pcs:raise ValueError('admitted wait PCs differ from classification')
    if operations and disassembly:
        for line in Path(operations).read_text().splitlines():
            fields=line.split()
            if fields and not fields[0].startswith('#'):
                proven_ranges.append((int(fields[0],16),int(fields[1],16)))
        from lp_pipeline.source.marks import _parse_disassembly
        starts={a for a,b in proven_ranges}
        for ins in _parse_disassembly(Path(disassembly).read_text()):
            if ins['mnemonic'] in {'jal','j','call','tail','jalr','c.j'} and ins['target_pc'] in starts:
                proven_calls.add(ins['pc'])
    footer=None;counts=Counter();threads=set()
    for d in jsonl_rows(profile_dir/'sync-events.jsonl'):
        counts[d['event']]+=1
        if d.get('thread_tp'):threads.add(d['thread_tp'])
        if d['event']=='COMPLETE':footer=d
    if not footer or not footer['roi_end_seen']:raise ValueError('operation evidence did not finish ROI')
    if footer['missing_registers'] or footer['open_scopes_at_exit'] or footer.get('protocol_conflicts',0):
        raise ValueError('operation state-machine failure: '+str(footer))
    if footer['entries']!=footer['returns']:raise ValueError('unbalanced operation events')
    inside=kept=misfiltered=wait_filtered=0
    for d in jsonl_rows(profile_dir/'instruction-pcs.jsonl'):
        if d.get('type')!='pc':continue
        if not d.get('sync_context_observed'):raise ValueError('sync context NOT_COLLECTED')
        n=d['sync_context'];inside+=n
        if applying and n>d['roi_pc_filtered']:kept+=n-d['roi_pc_filtered']
        if applying and operations and disassembly and d['roi_pc_filtered']>n:
            pc=int(d['pc'],16)
            if pc in wait_pcs:
                wait_filtered+=d['roi_pc_filtered']-n
            elif pc not in proven_calls and not any(a<=pc<b for a,b in proven_ranges):
                misfiltered+=d['roi_pc_filtered']-n
    if kept:raise ValueError(f'known operation instruction dispatches left KEEP: {kept}')
    if misfiltered:raise ValueError(f'filtered dispatches outside proven operations/call entries: {misfiltered}')
    return {'status':'KNOWN_OPERATION_PATHS_PASS','events':dict(counts),'threads':len(threads),
            'known_sync_dispatches':inside,'known_sync_kept_lower_bound':kept,'outside_proven_operation_filtered':misfiltered,
            'admitted_wait_filtered':wait_filtered,
            'arbitrary_sync_completeness':'NOT_PROVEN',
            'signal_cancellation_paths':'NOT_VALIDATED'}


def profile(root,w,stage,rep, *, boundary=False):
    out=root/stage/w/f'rep-{rep:03d}'
    plugin=root/('tools/liblooppoint-four-layer-v4.so' if boundary else 'tools/liblooppoint-four-layer-v3.so')
    if not (out/'result.json').exists():
        identity,receipt=run_profile(workload=w,static_root=root/'static-v3',qemu=QEMU,
            plugin=plugin,firmware=root/'images'/w/'firmware.bin',
            image_manifest=root/'images'/w/'image.json',output=out,filter_mode='audit_unfiltered' if stage=='dynamic' else 'apply',
            filter_map=root/'final'/w/'filter-ranges.tsv' if stage!='dynamic' else None,
            canonical_boundary_map=root/'boundaries'/w if boundary else None)
    else:
        identity=load(out/'identity.json');receipt=load(out/'result.json')
        if identity['plugin_sha256']!=sha(plugin):
            raise ValueError('existing profile plugin changed')
    if not receipt['roi_complete'] or receipt['returncode']!=0:raise ValueError('incomplete QEMU profile')
    wait_manifest=root/'final'/w/'manifest.json'
    admitted=wait_manifest if stage!='dynamic' and wait_manifest.exists() and 'new_filter_instruction_pcs' in load(wait_manifest) else None
    gate=operation_gate(out/'profile',applying=stage!='dynamic',operations=root/'static-v3'/w/'sync-operations.tsv',disassembly=root/'static-v3'/w/'static-inputs/disassembly.txt',admitted_wait_manifest=admitted);dump(out/'operation-audit.json',gate)
    summary=out/'dynamic-profile.json'
    if summary.exists():
        d=load(summary)
        if stage=='dynamic':
            new_hash=sha(root/'static-v3'/w/'static-filter-ranges.tsv')
            if d['candidate_filter_map_sha256']!=new_hash:
                d['reanalysis']={'original_candidate_filter_map_sha256':d['candidate_filter_map_sha256'],
                    'reason':'raw audit_unfiltered data; active filter empty; candidate rules corrected after review'}
                d['candidate_filter_map_sha256']=new_hash
                dump(out/'dynamic-profile.reanalysis.json',d)
        return d
    d=summarize_profile(run_id=f'{stage}-{rep}',binary=identity['binary'],pc_audit=out/'profile/instruction-pcs.jsonl',
        regions=out/'profile/looppoint-regions.jsonl',loops=out/'profile/looppoint-loops.jsonl',barriers=out/'profile/looppoint-barriers.jsonl',
        static_mark_events=out/'profile/mark-events.jsonl',tile_work=identity['tile_work'],
        active_filter_map=out/'runtime-map/sync-ranges.tsv',filter_mode=identity['filter_mode'],
        candidate_filter_map_sha256=identity['candidate_filter_map_sha256'])
    dump(summary,d);return d


def workload(root,w):
    try:
        report(root,w,'DYNAMIC_UNFILTERED')
        profiles=[profile(root,w,'dynamic',rep) for rep in range(2)]
        static=root/'static-v3'/w;filters=load(static/'static-filter-candidates.json');marks=load(static/'static-mark-map.json')
        audit=audit_dynamic_maps(filters,marks,profiles,region_length=10_000_000,max_marker_drift=.03,max_evidence_records=32)
        dump(root/'audit'/w/'unfiltered.json',audit)
        final=finalize_maps(filters,audit,marks,load(static/'manifest.json'));write_outputs(final,root/'final'/w)
        shutil.copy2(static/'sync-operations.tsv',root/'final'/w/'sync-operations.tsv')
        dump(root/'final'/w/'runtime-policy.json',{'unconditional_ranges_sha256':sha(root/'final'/w/'filter-ranges.tsv'),
            'context_operations_sha256':sha(static/'sync-operations.tsv'),'context_apply':True,
            'policy':'FILTER in reviewed operation scope; KEEP outside unless unconditional range applies',
            'limitations':['no universal custom-spin completeness','signal/cancellation unwinding not admitted']})
        del profiles,audit,final;gc.collect()
        report(root,w,'APPLY_AND_MARK_REVALIDATION')
        applied=[profile(root,w,'apply',rep) for rep in range(2)]
        audit=audit_dynamic_maps(filters,marks,applied,region_length=10_000_000,max_marker_drift=.03,max_evidence_records=32)
        dump(root/'audit'/w/'applied.json',audit)
        boundary=build_boundary_inputs(marks,audit,applied);write_boundary_inputs(boundary,root/'boundaries'/w)
        review={'binary_sha256':load(static/'manifest.json')['binary_sha256'],
            'unfiltered_audit_sha256':sha(root/'audit'/w/'unfiltered.json'),
            'applied_audit_sha256':sha(root/'audit'/w/'applied.json'),
            'runtime_policy_sha256':sha(root/'final'/w/'runtime-policy.json'),
            'mark_counts':dict(Counter(x['status'] for x in audit['mark_audit'])),
            'new_sync_candidates':len(audit['new_sync_candidates']),
            'team_candidates_skipped_without_semantic_validation':len(boundary['skipped_team_marks']),
            'ai_review':'PENDING_READ_ONLY_REVIEW','map_generated_by':'deterministic scripts'}
        dump(root/'review-bundles'/f'{w}.json',review)
        del applied,audit,boundary;gc.collect()
        report(root,w,'CANONICAL_REGIONS')
        profile(root,w,'canonical',0,boundary=True)
        p=root/'canonical'/w/'rep-000/profile';rs=[]
        for line in (p/'looppoint-regions.jsonl').open():
            d=json.loads(line)
            if d.get('type')=='region':rs.append(d)
        selections=[json.loads(x) for x in (p/'boundary-selections.jsonl').open()]
        if len(selections)!=len(rs)-1 or any(x.get('status')!='SELECTED' or abs(x['error_percent'])>3.000001 for x in selections):
            raise ValueError('canonical boundary selection failure')
        for d in rs:
            if sum(d['bbv'].values())!=sum(d['work']):raise ValueError('BBV/work mismatch')
        dump(p/'audit.json',{'status':'PASS','regions':len(rs),'selection_sources':dict(Counter(x['source'] for x in selections)),
            'tolerance_pct':3,'known_operation_paths':load(root/'canonical'/w/'rep-000/operation-audit.json')})
        dest=root/'profiles'/w;dest.mkdir(parents=True,exist_ok=True)
        if not (dest/'profile').exists():(dest/'profile').symlink_to(p,target_is_directory=True)
        md=root/'maps'/w;md.mkdir(parents=True,exist_ok=True)
        summary=load(static/'map-summary.json');summary['loop_headers']=[{'header_pc':r['pc']} for r in marks['candidates'] if r['type']=='LOOP_HEAD']
        dump(md/'map-summary.json',summary)
        report(root,w,'CLUSTERING',regions=len(rs))
        clustered=cluster_audited(root,w)
        report(root,w,'REGIONS_AND_CLUSTERS_READY',regions=len(rs),representatives=clustered['representatives'],checkpoints=clustered['unique_w_checkpoints'])
        return {'workload':w,'status':'CLUSTERED','regions':len(rs),'representatives':clustered['representatives']}
    except Exception as e:
        report(root,w,'FAIL',error=repr(e));return {'workload':w,'status':'FAIL','error':repr(e)}


def cluster_audited(root,w):
    profile_path=root/'profiles'/w/'profile/looppoint-regions.jsonl'
    rows=[r for r in jsonl_rows(profile_path) if r.get('type')=='region']
    audit=load(profile_path.parent/'audit.json')
    if audit.get('status')!='PASS':raise ValueError('profile audit is not PASS')
    if len(rows)==1:
        from single_region_cluster import cluster_single_region
        return cluster_single_region(profile_path,root/'clusters'/w,w)
    sys.path.insert(0,str(PIPE))
    import cluster_profiles
    from splash2_pipeline import workload_specs
    return cluster_profiles.cluster_one(next(x for x in workload_specs(2) if x.name==w))


def checkpoints(root,workers):
    sys.path.insert(0,str(PIPE))
    from splash2_pipeline import workload_specs
    from lp_pipeline.legacy import checkpoint_pilot
    jobs=[]
    for spec in workload_specs(2):
        meta=load(root/'clusters'/spec.name/'looppoint.json');targets={}
        for rep in meta.values():
            m=(rep.get('warmup') or {}).get('start',rep['simulation']['start']);rid=str(rep['checkpoint_region'])
            if rid in targets and targets[rid]!=m:raise ValueError('conflicting W for shared checkpoint')
            targets[rid]=m
        jobs.extend((spec.name,rid,m) for rid,m in targets.items())
    checkpoint_pilot.gen.QEMU=QEMU
    checkpoint_pilot.gen.RESTORER=BASE/'looppoint-experiments/20261120-splash2-loop-header-all/boot/restorer-fpstate-msip.bin'
    rs=[]
    def one(job):
        w,rid,m=job
        try:
            result=checkpoint_pilot.one(root,w,rid,m,'single',root/'images')
            # Bind the new checkpoint to its exact new input and map identity.
            identity=load(root/'checkpoints'/w/rid/'identity.json')
            identity.update(firmware_sha256=sha(root/'images'/w/'firmware.bin'),
                binary_sha256=load(root/'images'/w/'image.json')['binary_sha256'],
                runtime_policy_sha256=sha(root/'final'/w/'runtime-policy.json'),
                cluster_metadata_sha256=sha(root/'clusters'/w/'looppoint.json'))
            dump(root/'checkpoints'/w/rid/'identity.json',identity)
            return {'workload':w,'checkpoint_region':rid,'status':result['status']}
        except Exception as e:return {'workload':w,'checkpoint_region':rid,'status':'FAIL','error':repr(e)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for f in as_completed([pool.submit(one,j) for j in jobs]):
            r=f.result();rs.append(r);dump(root/'checkpoint-progress.json',{'total':len(jobs),'completed':len(rs),'results':rs});print('CHECKPOINT',json.dumps(r),flush=True)
    result={'status':'QEMU_RESTORE_NORMAL_EXIT_PASS' if all(x['status'] in ['NORMAL_EXIT_PASS','OUTPUT_ORACLE_PASS'] for x in rs) else 'FAIL',
        'unique_checkpoints':len(jobs),'completed':len(rs),'results':rs,
        'numeric_equivalence_all_workloads':False,'performance_validated':False}
    dump(root/'checkpoint-summary.json',result)
    return result


def main():
    sys.path.insert(0,str(PIPE))
    import cluster_profiles
    from splash2_pipeline import workload_specs
    p=argparse.ArgumentParser();p.add_argument('--root',required=True,type=Path);p.add_argument('--workers',type=int,default=14);p.add_argument('--checkpoint-workers',type=int,default=14);a=p.parse_args()
    root=a.root.resolve();cluster_profiles.PROFILE_ROOT=root/'profiles';cluster_profiles.CLUSTER_ROOT=root/'clusters'
    for x in ['clusters','profiles','maps']:(root/x).mkdir(exist_ok=True)
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        rs=[f.result() for f in as_completed([pool.submit(workload,root,s.name) for s in workload_specs(2)])]
    dump(root/'region-cluster-summary.json',rs)
    if any(x['status']=='FAIL' for x in rs):raise SystemExit(1)
    missing=[s.name for s in workload_specs(2) if not (root/'reviews'/f'{s.name}.json').exists()]
    if missing:
        dump(root/'awaiting-review.json',{'status':'WAIT_READ_ONLY_AI_REVIEW','workloads':missing})
        print('WAIT_READ_ONLY_AI_REVIEW',missing,flush=True)
        return
    result=checkpoints(root,a.checkpoint_workers)
    if result['status']=='FAIL':raise SystemExit(1)
if __name__=='__main__':main()
