"""Classify canonical machine loops from independent raw runtime evidence."""
import copy
from collections import Counter
from lp_pipeline.validation.behavior import event_index, check_plan
from lp_pipeline.validation.predicates import validate_compiler_episodes


def classify_inventory(inventory, candidates, runs, *, edges=None, online_reports=None):
    if inventory.get('binary_sha256')!=candidates.get('binary_sha256'):
        raise ValueError('inventory/candidate binary mismatch')
    if candidates.get('candidate_backend')!='machine_loop_inventory':
        raise ValueError('unsupported machine candidate producer')
    if online_reports is not None and (runs or edges is not None):
        raise ValueError('cannot combine full and online evidence')
    if edges is None:edges=[None]*len(runs)
    if len(edges)!=len(runs):raise ValueError('missing validation graph')
    indexed=[event_index(events) for events in runs]
    result=copy.deepcopy(inventory);selected=set();summaries=[]
    byid={r['loop_id']:r for r in result['loops']}
    for loop in result['loops']:
        loop.update(header=loop['header_pc'],type='UNKNOWN',behavior='UNKNOWN',decision='KEEP',
                    filter_pcs=[],classification_reason='no complete supported behavior proof')
    seen=set()
    def identify(row,field):
        loop=byid.get(row['loop_id'])
        if loop is None or set(loop['body_instruction_pcs'])!=set(row[field]) or row['loop_id'] in seen:
            raise ValueError('candidate does not match exact loop body')
        seen.add(row['loop_id'])
        return loop
    for candidate in candidates['candidates']:
        loop=identify(candidate,'instruction_pcs');kind=candidate.get('behavior','PURE_POLL_WAIT')
        if kind not in ('PURE_POLL_WAIT','ATOMIC_POLL_WAIT'):raise ValueError('invalid polling kind')
        reports=([r[loop['loop_id']] for r in online_reports] if online_reports is not None else
                 [validate_compiler_episodes(events,candidate['runtime_loop_id'],candidate['runtime_predicate']) for events in runs])
        proven=len(reports)>=2 and all(r['proven_episodes']>0 and not r['malformed_events']
            and r['proven_episodes']+r['ready_on_entry_episodes']==r['observed_episodes'] for r in reports)
        if any(run[-1].get('probe_truncated') or run[-1].get('probe_dropped_events') for run in runs):proven=False
        summary={'loop_id':loop['loop_id'],'runtime_loop_id':candidate['runtime_loop_id'],
                 'decision':'FILTER' if proven else 'KEEP','run_evidence':reports}
        summaries.append(summary);loop.update(candidate_behavior=kind,runtime_evidence=summary)
        if proven:
            selected.update(candidate['instruction_pcs'])
            loop.update(type='WAIT',behavior=kind,decision='FILTER',instruction_pcs=candidate['instruction_pcs'],
                        filter_pcs=candidate['instruction_pcs'],classification_reason='peer write, predicate change and exit')
    for plan in candidates.get('behavior_plans',[]):
        loop=identify(plan,'body');kind=plan['kind'];pc=plan['pc']
        if pc not in plan['body']:raise ValueError('behavior site outside loop')
        if online_reports is not None:
            reports=[r[loop['loop_id']] for r in online_reports]
        else:
            reports=[check_plan(plan,r,e) for r,e in zip(indexed,edges)]
        loop.update(candidate_behavior=kind,behavior_evidence=reports,behavior_pc=pc)
        if len(reports)<2 or not all(r['verified'] for r in reports):continue
        loop.update(behavior=kind,type=kind,classification_reason='validated '+kind)
        if kind in ('COND_WAIT','FUTEX_WAIT'):
            # These protocols prove a site, not the absence of work in the rest of the body.
            selected.add(pc);loop.update(decision='FILTER_PATH',filter_pcs=[pc])
        elif kind=='ATOMIC_RETRY':
            loop.update(classification_reason='failed and successful SC share a PC; preserve the update',
                        update_source=plan['update_source'])
    for loop in result['loops']:
        if not loop['filter_pcs']:continue
        parent=loop.get('parent_loop_id');visited={loop['loop_id']}
        while parent:
            if parent in visited or parent not in byid:raise ValueError('invalid loop parent chain')
            visited.add(parent);p=byid[parent]
            if p['decision']=='KEEP':
                p.update(type='MIXED',behavior='MIXED',classification_reason='only proven child wait sites are excluded')
                p.setdefault('wait_children',[]).append(loop['loop_id'])
            parent=p.get('parent_loop_id')
    result.update(filter_instruction_pcs=sorted(selected,key=lambda p:int(p,16)),
        behavior_counts=dict(Counter(l['behavior'] for l in result['loops'])),
        candidate_validation=summaries,classification_mode='deterministic_rules_no_AI_input',
        completeness='supported RV64 loop patterns only; decisions are incremental to base filtering')
    return result
