"""Historical source/IR predicate classification and SCFG-union validation."""
from collections import defaultdict
import copy
import re
from lp_pipeline.graphs.dcfg import analyze_dcfg
from lp_pipeline.validation.progress import progress_evidence, retry_evidence, integer_return_contracts

def predicate_kind(candidate):
    if 'compiler_evidence' in candidate:
        return 'COMPILER_PREDICATE' if candidate.get('runtime_predicate') else None
    conditions={x['condition'] for x in candidate.get('source_evidence',[])}
    if len(conditions)!=1:return None
    condition=re.sub(r'\s+','',next(iter(conditions)))
    # Restrict field syntax and boolean grammar. No calls, array index updates,
    # nonzero comparison constants, timeout tests or expression evaluation are guessed.
    field=r'[A-Za-z_]\w*(?:\[[A-Za-z_]\w*\])?(?:(?:->|\.)[A-Za-z_]\w*(?:\[[A-Za-z_]\w*\])?)*'
    if all(re.fullmatch('!'+field,part) for part in condition.split('&&')):
        return 'ANY_NONZERO'
    if re.fullmatch(field,condition):return 'ZERO'
    if re.fullmatch(r'(?:'+field+r'==0|0=='+field+r')',condition):return 'ANY_NONZERO'
    if re.fullmatch(r'(?:'+field+r'!=0|0!='+field+r')',condition):return 'ZERO'
    return None


def validate_poll_episodes(events,loop_id,predicate,load_pcs,*,runtime_predicate=None):
    if predicate=='COMPILER_PREDICATE':
        from lp_pipeline.validation.predicates import validate_compiler_episodes
        return validate_compiler_episodes(events,loop_id,runtime_predicate)
    groups={};publications={};footer=None;previous_seq=0;invalid=0
    for event in events:
        kind=event.get('event')
        if kind=='COMPLETE':
            if footer is not None:raise ValueError('duplicate dynamic completion')
            footer=event;continue
        seq=event.get('seq')
        if type(seq) is not int or seq<=previous_seq:raise ValueError('poll events sequence invalid')
        previous_seq=seq
        if kind=='POLL_WRITE':publications[seq]=event;continue
        if event.get('loop_id')!=loop_id:continue
        key=(event.get('thread_id'),event.get('episode'))
        if not key[0] or type(key[1]) is not int:raise ValueError('missing poll thread/episode')
        if kind=='POLL_ENTER':
            if key in groups:raise ValueError('duplicate poll entry')
            groups[key]={'entry':seq,'exit':None,'reads':[]}
        elif kind=='POLL_EXIT':
            if key not in groups:invalid+=1;continue
            groups[key]['exit']=seq
        elif kind=='POLL_READ':
            if key not in groups:invalid+=1;continue
            groups[key]['reads'].append(event)
    if not footer or not footer.get('roi_end_seen') or footer.get('missing_registers'):
        raise ValueError('incomplete poll memory evidence')
    proven=[];unproven=[];ready_entries=[]
    for (thread,episode),group in groups.items():
        values={};first_values={};addresses_by_pc=defaultdict(set);proof=None
        for event in group['reads']:
            if event['pc'] not in load_pcs:continue
            addresses_by_pc[event['pc']].add(event['address'])
            value=int(event['value'],16);old=values.get(event['address']);values[event['address']]=value
            first_values.setdefault(event['address'],value)
            publish=publications.get(event.get('writer_seq'))
            if old is None or old==value or not publish:continue
            matched=(publish['thread_id']!=thread and publish['address']==event['address'] and
                publish['value']==event['value'] and publish['size']==event['size'] and
                group['entry']<publish['seq']<event['seq'] and
                event.get('writer_thread_id')==publish['thread_id'] and
                event.get('writer_pc')==publish['pc'])
            exits=(predicate=='ANY_NONZERO' and old==0 and value!=0 or
                   predicate=='ZERO' and old!=0 and value==0)
            if matched and exits:proof={'address':event['address'],'read_pc':event['pc'],
                'writer_thread_id':publish['thread_id'],'writer_pc':publish['pc'],
                'writer_seq':publish['seq'],'observed_change_seq':event['seq']}
        invariant=all(len(v)==1 for v in addresses_by_pc.values())
        closed=group['exit'] is not None
        if proof and invariant and closed and proof['observed_change_seq']<group['exit']:
            proven.append({'thread_id':thread,'episode':episode,'exit_seq':group['exit'],**proof})
        elif closed and invariant and first_values and (
                predicate=='ZERO' and all(v==0 for v in first_values.values()) or
                predicate=='ANY_NONZERO' and any(v!=0 for v in first_values.values())):
            ready_entries.append({'thread_id':thread,'episode':episode,'reason':'ready predicate observed on first check; not a peer-publication proof'})
        else:unproven.append({'thread_id':thread,'episode':episode,'closed':closed,
                             'address_invariant':invariant,'reason':'no complete peer-publication -> predicate-change -> exit chain'})
    return {'loop_id':loop_id,'observed_episodes':len(groups),'proven_episodes':len(proven),
        'unproven_episodes':len(unproven),'ready_on_entry_episodes':len(ready_entries),'malformed_events':invalid,
        'proofs':proven,'ready_on_entry':ready_entries,'unproven':unproven,
        'scope':'observed executions only; no universal memory-ordering proof'}


def classify_paths(graph,scfg,candidates,runs,progress_by_header=None):
    if graph['binary_sha256']!=scfg['binary_sha256']:raise ValueError('loop/SCFG hash mismatch')
    result=copy.deepcopy(graph);nodes={n['id']:n for n in scfg['nodes']}
    loop_by_head={x['header']:x for x in result['loops']};filtered=set();summaries=[]
    for loop in result['loops']:
        loop.update(type='UNKNOWN',decision='KEEP',compute_mark_eligible=True,
            mark_status='UNKNOWN',classification_rule='unclassified_keep_v1')
    for loop in result['loops']:
        progress=(progress_by_header or {}).get(loop['header'])
        if progress and progress['type'] in {'COMPUTE','RETRY'}:
            loop.update(type=progress['type'],decision='KEEP',classification_rule=progress['rule'],
                        progress_evidence=progress)
    for candidate in candidates:
        loop=loop_by_head.get(candidate['header_pc']);pred=predicate_kind(candidate)
        pcs=set(candidate['instruction_pcs']);load_pcs={x['pc'] for x in candidate.get('loads',[])}
        reports=[validate_poll_episodes(events,candidate['runtime_loop_id'],pred,load_pcs,runtime_predicate=candidate.get('runtime_predicate')) for events in runs] if pred else []
        body_pcs={pc for block in loop['body'] for pc in nodes[block]['instruction_pcs']} if loop else set()
        supported=loop is not None and body_pcs==pcs and bool(load_pcs) and pred is not None and loop.get('structure_status','DIRECT_SCFG')=='DIRECT_SCFG'
        # Require all observed entries to be paired and proven, rather than
        # using one successful episode to label every occurrence unconditionally.
        validated=(supported and len(reports)>=2 and all(
            r['proven_episodes']>0 and r['proven_episodes']+r['ready_on_entry_episodes']==r['observed_episodes']
            and r['malformed_events']==0 for r in reports))
        summaries.append({'header_pc':candidate['header_pc'],'runtime_loop_id':candidate['runtime_loop_id'],
            'supported_predicate':pred,'exact_machine_body_match':body_pcs==pcs,
            'decision':'FILTER' if validated else 'KEEP','run_evidence':reports})
        if validated:
            filtered.update(pcs)
            loop.update(type='WAIT',decision='FILTER',compute_mark_eligible=False,
                classification_rule='empty_invariant_poll_peer_publication_exit_v1',
                classification_reason='Exact pure machine loop plus independent publication/predicate/exit proofs',
                instruction_pcs=sorted(pcs,key=lambda x:int(x,16)),runtime_evidence=summaries[-1])
    # Parent cycles include both a proven wait subset and retained paths. Do
    # not claim the retained paths are all confirmed computation.
    byid={x['loop_id']:x for x in result['loops']}
    for loop in sorted(result['loops'],key=lambda x:len(x['body'])):
        if loop['type']!='WAIT':continue
        parent=loop.get('parent')
        while parent:
            p=byid[parent]
            if p['type']!='WAIT':
                p.update(type='MIXED',decision='KEEP',classification_rule='contains_confirmed_wait_and_retained_paths_v1',
                         retained_paths_semantics='NOT_ALL_CONFIRMED_COMPUTE')
            parent=p.get('parent')
    result.update(filter_instruction_pcs=sorted(filtered,key=lambda x:int(x,16)),
        candidate_validation=summaries,classification_mode='deterministic_rules_no_AI_input',
        completeness='supported compiler or explicitly legacy polling rules only; other loops UNKNOWN/KEEP')
    return result
