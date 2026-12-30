#!/usr/bin/env python3
"""Independent all-loop dynamic coverage and residual-work review.

Variation requests evidence, never grants FILTER. Static poll admission is not
used to choose which loops are inventoried or compared.
"""
from collections import Counter,defaultdict
from itertools import combinations
import json
import subprocess
import re
from pathlib import Path
from lp_pipeline.files import sha
from lp_pipeline.graphs.dcfg import analyze_dcfg,FLOW_KINDS


def _counts(scfg,run,allow_visit_proxy):
    nodes={n['id']:n for n in scfg['nodes']};result=Counter()
    if 'instruction_counts' in run:
        source=run['instruction_counts'];proxy=False
        if run.get('instruction_count_semantics')!='user_target_instruction_callbacks':
            raise ValueError('unknown instruction count semantics')
    elif allow_visit_proxy and 'visits' in run:source=run['visits'];proxy=True
    else:raise ValueError('all-loop instruction counts missing; visit proxy needs explicit opt-in')
    seen=set()
    for row in source:
        block=row['block'];count=row['count'];key=(row.get('thread_id'),block)
        if block not in nodes or not key[0] or key in seen or type(count) is not int or count<0:
            raise ValueError('invalid or duplicate per-thread block count')
        seen.add(key)
        result[block]+=count*len(nodes[block]['instruction_pcs']) if proxy else count
    return result,'visit_weighted_instruction_PROXY' if proxy else 'raw_user_instruction_callbacks'


def audit_loops(scfg,runs,*,classification=None,candidates=None,work_vectors=None,
                min_variable_work=1000,min_residual_share=.05,min_total_work_share=.001,
                allow_visit_proxy=False,max_probe_instructions=256,max_probe_loops=8):
    if len(runs)<2:raise ValueError('at least two independent runs required')
    if min_variable_work<1 or not 0<=min_residual_share<=1 or not 0<=min_total_work_share<=1:
        raise ValueError('invalid review policy')
    if max_probe_instructions<1 or max_probe_loops<1:raise ValueError('invalid probe budget')
    nodes={n['id']:n for n in scfg['nodes']};binary=scfg['binary_sha256']
    all_edges=[]
    for run in runs:
        analyze_dcfg(scfg,run)  # Validate every independent capture before union.
        all_edges.extend(run['edges'])
    graph=analyze_dcfg(scfg,{'binary_sha256':binary,'complete':True,'edge_coverage':'all_control_flow','edges':all_edges})
    classified={}
    if classification:
        if classification['binary_sha256']!=binary:raise ValueError('classification/SCFG hash mismatch')
        classified={x['header']:x for x in classification['loops']}
    static_heads=set()
    if candidates:
        if candidates['binary_sha256']!=binary:raise ValueError('candidate/SCFG hash mismatch')
        static_heads={x['header_pc'] for x in candidates['candidates']}
    raw=[];populations=[]
    for run in runs:
        counts,population=_counts(scfg,run,allow_visit_proxy);raw.append(counts);populations.append(population)
    if work_vectors is not None:
        if len(work_vectors)!=len(runs):raise ValueError('profile/run count mismatch')
        vectors=[]
        for row in work_vectors:
            if any(k not in nodes or type(v) is not int or v<0 for k,v in row.items()):raise ValueError('invalid exact profile vector')
            vectors.append(Counter(row))
        population='filtered_profile_global_bbv'
    else:
        if len(set(populations))!=1:raise ValueError('different count populations across runs')
        vectors=raw;population=populations[0]
    # Give each instruction block a unique deepest owner. Non-nested overlaps
    # stay visible as ambiguity and cannot establish semantic coverage.
    membership=defaultdict(list)
    for loop in graph['loops']:
        for block in loop['body']:membership[block].append(loop)
    own=defaultdict(set);overlap=[]
    for block,loops in membership.items():
        loops=sorted(loops,key=lambda l:(len(l['body']),l['loop_id']))
        own[loops[0]['loop_id']].add(block)
        for a,b in combinations(loops,2):
            if not (set(a['body'])<=set(b['body']) or set(b['body'])<=set(a['body'])):
                overlap.append({'block':block,'loops':[a['loop_id'],b['loop_id']]})
    pair_totals={}
    for a,b in combinations(range(len(runs)),2):
        pair_totals[a,b]=sum(abs(vectors[a][k]-vectors[b][k]) for k in vectors[a].keys()|vectors[b].keys())
    incoming=[]
    for run in runs:
        indexed=defaultdict(list)
        for edge in run['edges']:
            if edge['kind'] in FLOW_KINDS:indexed[edge['dst']].append(edge)
        incoming.append(indexed)
    reports=[]
    for loop in graph['loops']:
        body=set(loop['body']);exclusive=own[loop['loop_id']];observations=[]
        for index,run in enumerate(runs):
            entered=backedges=0;contexts=Counter()
            for block in body:
                for e in incoming[index].get(block,[]):
                    if e['src'] not in body:entered+=e['count']
                    if e['src'] in loop['latches'] and e['dst']==loop['header']:backedges+=e['count']
                    contexts[str(e['context'])]+=e['count']
            observations.append({'run':index,'observed':any(raw[index][k] or vectors[index][k] for k in body),
                'entries':entered,'entry_count_scope':'intraprocedural body-entry edges; function-entry calls may be absent',
                'backedges':backedges,'own_instructions':sum(vectors[index][k] for k in exclusive),
                'inclusive_instructions':sum(vectors[index][k] for k in body),
                'own_work_per_observed_entry':sum(vectors[index][k] for k in exclusive)/entered if entered else None,
                'context_counts':dict(contexts),
                'entry_backedge_counts_same_execution_as_work':work_vectors is None})
        comparisons=[]
        for a,b in pair_totals:
            delta=sum(abs(vectors[a][k]-vectors[b][k]) for k in exclusive)
            comparisons.append({'runs':[a,b],'absolute_own_block_delta':delta,
                'own_net_work_delta':observations[a]['own_instructions']-observations[b]['own_instructions'],
                'residual_variation_share':delta/pair_totals[a,b] if pair_totals[a,b] else 0,
                'total_work_share':delta/max(sum(vectors[a].values()),sum(vectors[b].values()),1)})
        variation=max((x['absolute_own_block_delta'] for x in comparisons),default=0)
        share=max((x['residual_variation_share'] for x in comparisons),default=0)
        observed=any(x['observed'] for x in observations)
        material=any(x['absolute_own_block_delta']>=min_variable_work and
            (x['residual_variation_share']>=min_residual_share or x['total_work_share']>=min_total_work_share)
            for x in comparisons)
        prior=classified.get(loop['header'],{})
        if prior and (prior.get('loop_id')!=loop['loop_id'] or set(prior.get('body',loop['body']))!=body):
            raise ValueError('classification loop identity differs from dynamic graph')
        typ=prior.get('type','UNKNOWN');decision='KEEP';semantic_valid=False
        evidence=prior.get('runtime_evidence',{}).get('run_evidence',[])
        if not observed:status='NOT_EXECUTED'
        elif typ=='WAIT' and prior.get('decision')=='FILTER' and len(evidence)>=2 and all(
                e.get('proven_episodes',0)>0 and e.get('unproven_episodes')==0 and e.get('malformed_events')==0 for e in evidence):
            status='CONFIRMED_WAIT';decision='FILTER';semantic_valid=True
        elif typ=='COMPUTE':
            semantic_valid=True;status='COMPUTE_WORK_VARIATION' if material else 'CONFIRMED_COMPUTE'
        elif material:status='REQUIRES_DYNAMIC_REVIEW'
        elif typ=='WAIT':status='WAIT_EVIDENCE_INCOMPLETE'
        else:status='UNVALIDATED_NO_MATERIAL_VARIATION'
        pcs=sorted({pc for block in body for pc in nodes[block]['instruction_pcs']},key=lambda x:int(x,16))
        reports.append({'loop_id':loop['loop_id'],'header':loop['header'],'function':nodes[loop['header']].get('function_name',loop['function']),
            'structure_status':loop['structure_status'],'parent':loop['parent'],'children':loop['children'],
            'body':loop['body'],'own_blocks':sorted(exclusive),'instruction_pcs':pcs,
            'static_poll_status':'STATIC_POLL_CANDIDATE' if loop['header'] in static_heads else 'NOT_STATIC_POLL_CANDIDATE',
            'static_semantic_type':typ,'semantic_status':status,'semantic_evidence_validated':semantic_valid,
            'decision':decision,'observed':observed,'material_unexplained_variation':material and not semantic_valid,
            'runs':observations,'comparisons':comparisons,'max_absolute_own_work_delta':variation,
            'max_residual_variation_share':share,
            'reason':'Variation triggers evidence collection, never synchronization/compute classification.' if material and not semantic_valid else
                'Coverage is reported separately from instruction-accounting and control-flow capture.'})
    ranked=sorted([r for r in reports if r['semantic_status']=='REQUIRES_DYNAMIC_REVIEW'],
                  key=lambda x:(-x['max_residual_variation_share'],-x['max_absolute_own_work_delta'],x['loop_id']))
    requested=[];covered=set();deferred=[]
    for row in ranked:
        pcs=set(row['instruction_pcs'])
        reason='overlapping_probe_membership' if pcs&covered else 'loop_exceeds_probe_budget' if len(pcs)>max_probe_instructions else 'batch_probe_budget' if len(requested)>=max_probe_loops else None
        if reason:deferred.append({'loop_id':row['loop_id'],'header':row['header'],'reason':reason});continue
        requested.append({'probe_id':len(requested)+1,'loop_id':row['loop_id'],'header':row['header'],'function':row['function'],
            'instruction_pcs':row['instruction_pcs'],'reason':'material unexplained dynamic variation',
            'outside_static_poll_candidates':row['static_poll_status']=='NOT_STATIC_POLL_CANDIDATE','decision':'KEEP',
            'purpose':'collect memory/address/publication/exit observations; no automatic filtering'})
        covered.update(pcs)
    observed=[x for x in reports if x['observed']];statuses=Counter(x['semantic_status'] for x in reports)
    unresolved=[x for x in observed if not x['semantic_evidence_validated']]
    return {'schema_version':1,'binary_sha256':binary,'algorithm':'independent_all_dynamic_loops_v1',
        'status':'REQUIRES_DYNAMIC_REVIEW' if ranked else 'NO_MATERIAL_UNEXPLAINED_VARIATION',
        'structural_capture':'PASS','semantic_coverage_complete':not unresolved and not graph.get('irreducible_cycles') and not overlap,
        'work_population':population,'inventory_count_population':populations[0],
        'entry_backedge_counts_are_reference_only':work_vectors is not None,'identity_alignment':'aggregate guest-thread counts, not hart placement; whole-ROI input/config must match',
        'policy':{'min_variable_work':min_variable_work,'min_residual_share':min_residual_share,
                  'min_total_work_share':min_total_work_share,'max_probe_instructions':max_probe_instructions,'max_probe_loops':max_probe_loops},
        'counts':{'all_loops':len(reports),'observed_loops':len(observed),'unvalidated_observed_loops':len(unresolved),
                  'requires_dynamic_review':len(ranked),'semantic_status':dict(statuses)},
        'loops':reports,'irreducible_regions':graph.get('irreducible_cycles',[]),'ambiguous_ownership':overlap,
        'probe_request':{'schema_version':1,'binary_sha256':binary,'mode':'READ_ONLY_DYNAMIC_REVIEW',
                         'loops':requested,'deferred':deferred,'map_generation_allowed':False},
        'limits':['Unobserved/constant-count UNKNOWN loops are not proven compute.',
                  'Variation alone is not synchronization proof. Requested probes do not alter FILTER/KEEP.',
                  'No cross-run per-thread or per-phase semantic equivalence is asserted by whole-ROI aggregates.']}


def attach_compiler_conclusions(report,scfg,manifest_path):
    """Retain static rejections as evidence, never as dynamic admission gates."""
    manifest_path=Path(manifest_path);manifest=json.loads(manifest_path.read_text())
    if manifest.get('binary_sha256')!=scfg['binary_sha256'] or manifest.get('status')!='COMPILER_IR_OBJECT_EQUIVALENCE_PASS':
        raise ValueError('static compiler conclusion/ELF mismatch')
    binary=scfg.get('binary')
    if not binary or sha(binary)!=scfg['binary_sha256']:raise ValueError('static compiler conclusion binary changed')
    indexed=defaultdict(list)
    for artifact in manifest['artifacts']:
        if sha(artifact['ir'])!=artifact['sha256']:raise ValueError('compiler conclusion artifact changed')
        source_dir=Path(artifact['source']).parent
        with Path(artifact['ir']).open() as stream:
            for index,line in enumerate(stream):
                row=json.loads(line);locations=set()
                for operation in row.get('loads',[])+row.get('predicates',[]):
                    location=operation.get('location',{});file=location.get('file');number=location.get('line')
                    if not file or not number:continue
                    file=Path(file);file=file if file.is_absolute() else source_dir/file
                    locations.add((str(file.resolve()),number))
                evidence={'artifact':artifact['ir'],'artifact_sha256':artifact['sha256'],'record_index':index,
                    'header_bb':row['header_bb'],'blocks':row['blocks'],'static_poll_candidate':row['candidate'],
                    'rejection_reasons':dict(Counter(row.get('rejections',[]))),
                    'association':'function and exact header source location; not a full compiler-to-machine loop-identity proof'}
                for location in locations:indexed[(row['function'],*location)].append(evidence)
    loops=report['loops']
    for start in range(0,len(loops),400):
        part=loops[start:start+400]
        locations=subprocess.check_output(['riscv64-linux-gnu-addr2line','-e',binary,*[l['header'] for l in part]],text=True).splitlines()
        for loop,text in zip(part,locations):
            match=re.match(r'(.+):(\d+)',text);found=[]
            if match:found=indexed.get((loop['function'],str(Path(match[1]).resolve()),int(match[2])),[])
            loop['static_compiler_conclusions']=found
            loop['static_conclusion']='COMPILER_LOOP_RECORDED' if found else 'NO_EXACT_HEADER_LOCATION_JOIN'
    report['static_compiler_manifest']={'path':str(manifest_path.resolve()),'sha256':sha(manifest_path)}
    return report


def profile_vectors(paths,binary_hash):
    vectors=[];identities=[]
    for path in paths:
        path=Path(path);identity=path.parent.parent/'identity.json'
        meta=json.loads(identity.read_text())
        if meta['binary_sha256']!=binary_hash:raise ValueError('profile ELF hash mismatch')
        if any(k not in meta for k in ['binary_sha256','firmware_sha256','harts','argv','filter_map_sha256']):
            raise ValueError('profile input/filter identity incomplete')
        identities.append({k:meta.get(k) for k in ['binary_sha256','firmware_sha256','harts','argv','image_argv','image_stdin','filter_map_sha256','sync_operations_sha256','sync_context_apply']})
        footer=None;vector=Counter();work=0
        with path.open() as stream:
            for line in stream:
                d=json.loads(line)
                if d.get('type')=='complete':
                    if footer:raise ValueError('duplicate profile footer')
                    footer=d
                elif d.get('type')=='region':
                    if sum(d['global_bbv'].values())!=sum(d['work']):raise ValueError('profile work mismatch')
                    vector.update(d['global_bbv']);work+=sum(d['work'])
        if not footer or not footer.get('roi_end_seen') or footer['work']!=work:raise ValueError('incomplete profile vector')
        vectors.append(dict(vector))
    if any(meta!=identities[0] for meta in identities[1:]):raise ValueError('profile input/filter identity differs')
    return vectors
