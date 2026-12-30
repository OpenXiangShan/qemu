#!/usr/bin/env python3
"""Compose loop-classified U-mode filters and mark candidates by script only."""
import copy


def generate_loop_maps(scfg,classified,marks,base_filter_text):
    if len({scfg.get('binary_sha256'),classified.get('binary_sha256'),marks.get('binary_sha256')})!=1:
        raise ValueError('SCFG/classification/mark hash mismatch')
    if classified.get('classification_mode')!='deterministic_rules_no_AI_input':
        raise ValueError('unsupported classification producer')
    bounds={}
    for node in scfg['nodes']:
        pcs=[int(pc,16) for pc in node['instruction_pcs']];end=int(node['end'],16)
        for i,pc in enumerate(pcs):bounds[pc]=pcs[i+1] if i+1<len(pcs) else end
    ranges=[]
    for line in base_filter_text.splitlines():
        fields=line.split()
        if not fields or fields[0].startswith('#'):continue
        a,b=(int(x,16) for x in fields)
        if b<=a:raise ValueError('invalid base filter range')
        ranges.append((a,b))
    selected={int(pc,16) for pc in classified['filter_instruction_pcs']}
    for pc in selected:
        if pc not in bounds:raise ValueError('filter PC is not an instruction start')
        ranges.append((pc,bounds[pc]))
    wait_proven=set()
    for loop in classified['loops']:
        if loop.get('decision')=='FILTER_PATH':
            kind=loop.get('behavior');pc=loop.get('behavior_pc')
            proof=loop.get('behavior_evidence',[])
            if (kind not in ('COND_WAIT','FUTEX_WAIT') or pc not in loop['body_instruction_pcs']
                    or loop.get('filter_pcs')!=[pc] or len(proof)<2
                    or not all(r.get('verified') and r.get('calls',0)>0 and r.get('unresolved')==0 and
                               (r.get('matched_peer_rechecks')==r['calls'] if kind=='COND_WAIT' else
                                r.get('returns')=={'0':r['calls']}) for r in proof)):
                raise ValueError('invalid wait path proof')
            wait_proven.add(int(pc,16))
            continue
        if loop.get('type')!='WAIT' or loop.get('decision')!='FILTER':continue
        evidence=loop.get('runtime_evidence',{}).get('run_evidence',[])
        if len(evidence)<2 or any(r.get('proven_episodes',0)<1 or
                r.get('proven_episodes',0)+r.get('ready_on_entry_episodes',0)!=r.get('observed_episodes')
                or r.get('malformed_events',0) for r in evidence):
            continue
        wait_proven.update(int(pc,16) for pc in loop.get('instruction_pcs',[]))
    if selected!=wait_proven:raise ValueError('new filter PCs lack matching two-run WAIT evidence')
    merged=[]
    for a,b in sorted(set(ranges)):
        if merged and a<=merged[-1][1]:merged[-1]=(merged[-1][0],max(b,merged[-1][1]))
        else:merged.append((a,b))
    out=copy.deepcopy(marks);out['candidates']=[];rejected=[]
    types={loop['header']:loop.get('behavior',loop['type']) for loop in classified['loops']}
    filtered_headers={int(loop['header'],16) for loop in classified['loops'] if loop.get('decision') in ('FILTER','FILTER_PATH') and loop.get('header') is not None}
    for row in marks.get('candidates',[]):
        pc=int(row['pc'],16)
        if row['type']=='LOOP_HEAD' and (pc in filtered_headers or any(a<=pc<b for a,b in merged)):
            rejected.append({**row,'reason':'confirmed WAIT or filtered synchronization header',
                             'reason_code':'FILTERED_LOOP' if pc in filtered_headers else 'FILTERED_HEADER_PC'});continue
        record=copy.deepcopy(row)
        if row['type']=='LOOP_HEAD':record['loop_type']=types.get(row['pc'],'UNKNOWN')
        out['candidates'].append(record)
    out['stability']='REQUIRES_REPROFILE_WITH_NEW_FILTER';out['rejected_compute_loop_marks']=rejected
    return {'binary_sha256':scfg['binary_sha256'],'filter_ranges':[[hex(a),hex(b)] for a,b in merged],
            'filter_map_text':''.join(f'{a:#x}\t{b:#x}\n' for a,b in merged),'mark_map':out,
            'new_filter_instruction_pcs':classified['filter_instruction_pcs'],
            'M_S_policy':'FILTER by runtime privilege, not PC ranges',
            'U_policy':'FILTER admitted ranges and existing context rules; all unsupported paths KEEP',
            'ai_review_consumed':False}
