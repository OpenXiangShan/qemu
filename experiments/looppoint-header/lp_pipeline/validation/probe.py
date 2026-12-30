"""Prepare and validate passive diagnostics for independently discovered loops.

This module never promotes a probe to FILTER. It verifies capture coverage and
exposes concrete memory and publication behavior for subsequent semantic rules.
"""
from collections import defaultdict
import json


def iter_events(stream, *, max_events=1100000, max_line_bytes=65536):
    """Read JSONL without materializing the file or accepting unbounded lines."""
    if max_events < 1 or max_line_bytes < 1:
        raise ValueError("event and line limits must be positive")
    count = 0
    while True:
        line = stream.readline(max_line_bytes + 1)
        if not line:
            return
        if len(line) > max_line_bytes:
            raise ValueError("probe event line exceeds limit")
        if not line.strip():
            continue
        count += 1
        if count > max_events:
            raise ValueError("probe event count exceeds limit")
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("probe event must be an object")
        yield event



def prepare_request(request,scfg):
    if request.get('binary_sha256')!=scfg.get('binary_sha256'):raise ValueError('probe/SCFG hash mismatch')
    if request.get('mode')!='READ_ONLY_DYNAMIC_REVIEW' or request.get('map_generation_allowed') is not False:
        raise ValueError('probe must be read-only')
    instructions={pc for n in scfg['nodes'] for pc in n['instruction_pcs']};used=set();ids=set();lines=[]
    for loop in request.get('loops',[]):
        if loop.get('decision')!='KEEP':raise ValueError('diagnostic probe decision must remain KEEP')
        pid=loop['probe_id']
        if type(pid) is not int or pid<1 or pid in ids:raise ValueError('invalid probe id')
        ids.add(pid);pcs=loop['instruction_pcs']
        if not pcs or loop['header'] not in pcs or any(pc not in instructions or pc in used for pc in pcs):
            raise ValueError('unknown or overlapping probe instruction')
        for pc in pcs:used.add(pc);lines.append(f'{pc}\t{pid}\n')
    return ''.join(lines)


def validate_capture(events,request,*,max_state_entries=200000):
    requested={x['probe_id']:x for x in request['loops']};groups={};publications={};footer=None;seq=0
    state_entries=0;summaries={};histories={}
    if max_state_entries < 1:raise ValueError('probe validator state limit must be positive')
    def retain():
        nonlocal state_entries
        if state_entries>=max_state_entries:raise ValueError('probe validator state limit exceeded')
        state_entries+=1
    memory=defaultdict(lambda:defaultdict(set));stats=defaultdict(lambda:defaultdict(int));own_writes=defaultdict(set)
    for event in events:
        kind=event['event']
        if footer is not None:raise ValueError('event after probe completion')
        if kind=='COMPLETE':
            if footer is not None:raise ValueError('duplicate probe completion')
            footer=event;continue
        if type(event.get('seq')) is not int or event['seq']<=seq:raise ValueError('invalid probe event ordering')
        seq=event['seq']
        if kind=='PROBE_WRITE':retain();publications[seq]=event;continue
        if not kind.startswith('PROBE_'):continue
        pid=event.get('probe_id')
        if pid not in requested:raise ValueError('unrequested probe event')
        if kind=='PROBE_HISTORY':
            thread=event.get('thread_id');key=(pid,thread)
            if not isinstance(thread,str) or not thread:raise ValueError('probe history thread missing')
            if key in histories:raise ValueError('duplicate thread loop history')
            fields=('address_limit','tracked_addresses','peak_addresses','admissions','evictions')
            if any(type(event.get(k)) is not int or event[k]<0 for k in fields):
                raise ValueError('invalid thread loop history counters')
            if (not event['address_limit'] or not event['tracked_addresses']<=event['peak_addresses']<=event['address_limit']
                    or event['admissions']!=event['tracked_addresses']+event['evictions']):
                raise ValueError('thread loop history exceeds limit or has inconsistent evictions')
            if event.get('history_policy')!='lru_per_thread_loop':raise ValueError('unsupported thread loop history policy')
            retain();histories[key]={k:event[k] for k in fields}
            histories[key].update(thread_id=thread,history_policy=event['history_policy'],
                publication_history_start=event.get('publication_history_start','while_any_subscriber_monitors'))
            continue
        if kind=='PROBE_SUMMARY':
            if pid in summaries:raise ValueError('duplicate probe summary')
            if any(type(event.get(k)) is not int or event[k]<0 for k in ('instructions','reads','stores','tests')):
                raise ValueError('invalid probe summary')
            summary={k:event[k] for k in ('instructions','reads','stores','tests')}
            history_fields=('address_limit','tracked_addresses','skipped_address_accesses')
            if any(k in event for k in history_fields):
                if any(type(event.get(k)) is not int or event[k]<0 for k in history_fields):
                    raise ValueError('invalid probe address history summary')
                if event['address_limit']<1 or event['tracked_addresses']>event['address_limit']:
                    raise ValueError('probe address history exceeds limit')
                summary.update({k:event[k] for k in history_fields})
                summary['history_policy']=event.get('history_policy','first_N_distinct_addresses_per_loop')
                summary['publication_history_start']=event.get('publication_history_start','first_monitored_read')
            retain();summaries[pid]=summary;continue
        thread=event.get('thread_id');episode=event.get('episode');key=(pid,thread,episode)
        if not thread or type(episode) is not int or episode<1:raise ValueError('probe identity missing')
        if kind=='PROBE_ENTER':
            if key in groups:raise ValueError('duplicate probe entry')
            retain();groups[key]={'entry':seq,'exit':None};stats[pid]['episodes']+=1;continue
        if key not in groups:raise ValueError('probe event without entry')
        if kind=='PROBE_EXIT':
            if groups[key]['exit'] is not None:raise ValueError('duplicate probe exit')
            groups[key]['exit']=seq;stats[pid]['exits']+=1;continue
        if groups[key]['exit'] is not None:raise ValueError('probe event after exit')
        if event.get('pc') not in requested[pid]['instruction_pcs']:raise ValueError('probe PC outside requested loop')
        if kind=='PROBE_READ':
            if event['address'] not in memory[pid][event['pc']]:retain()
            memory[pid][event['pc']].add(event['address']);stats[pid]['read_observations']+=1
            w=publications.get(event.get('writer_seq'))
            if (w and w['thread_id']!=thread and w['address']==event['address'] and w['value']==event['value'] and
                w['size']==event['size'] and groups[key]['entry']<w['seq']<seq and
                event.get('writer_thread_id')==w['thread_id'] and event.get('writer_pc')==w['pc']):
                stats[pid]['peer_publication_reads']+=1
        elif kind=='PROBE_STORE':
            if event['pc'] not in own_writes[pid]:retain()
            own_writes[pid].add(event['pc']);stats[pid]['own_store_observations']+=1
        elif kind=='PROBE_TEST':stats[pid]['predicate_observations']+=1
        else:raise ValueError('unknown probe event')
    if not footer or not footer.get('roi_end_seen') or footer.get('missing_registers') or footer.get('call_stack_diagnostics',0) or footer.get('probe_dropped_events',0) or footer.get('probe_truncated',False):
        raise ValueError('incomplete probe capture')
    if footer.get('open_probe_episodes',0) or any(g['exit'] is None for g in groups.values()):raise ValueError('open probe episode')
    loops=[]
    for pid,spec in requested.items():
        thread_histories=[value for (loop,thread),value in sorted(histories.items()) if loop==pid]
        evicted=any(h['evictions'] for h in thread_histories)
        limited=bool(summaries.get(pid,{}).get('skipped_address_accesses',0))
        status='ADDRESS_HISTORY_EVICTED_KEEP' if evicted else 'ADDRESS_LIMITED_KEEP' if limited else 'CAPTURED_FOR_REVIEW' if stats[pid]['episodes'] else 'NOT_EXECUTED'
        loops.append({'probe_id':pid,'loop_id':spec['loop_id'],'header':spec['header'],'function':spec.get('function'),
            'status':status,'decision':'KEEP','semantic_classification':'NOT_ESTABLISHED_BY_PROBE',
            'episodes':stats[pid]['episodes'],'exits':stats[pid]['exits'],'dynamic_summary':summaries.get(pid),
            'address_histories':thread_histories,'address_history_scope':'guest_thread_and_loop',
            'distinct_read_addresses':len(set().union(*memory[pid].values())) if memory[pid] else 0,
            'addresses_per_read_pc':{pc:sorted(addresses) for pc,addresses in memory[pid].items()},
            'read_observations':stats[pid]['read_observations'],'peer_publication_reads':stats[pid]['peer_publication_reads'],
            'predicate_observations':stats[pid]['predicate_observations'],'own_store_observations':stats[pid]['own_store_observations'],
            'store_pcs':sorted(own_writes[pid]),'next_action':'Apply a supported semantic rule or keep unresolved; this report does not admit FILTER.'})
    bounded=any(row['status'] in ('ADDRESS_LIMITED_KEEP','ADDRESS_HISTORY_EVICTED_KEEP') for row in loops)
    return {'validator_state_entries':state_entries,'status':'BOUNDED_HISTORY_KEEP' if bounded else 'PROBE_CAPTURE_PASS','binary_sha256':request['binary_sha256'],'loops':loops,
        'map_generation_allowed':False,'semantic_coverage_complete':False,
        'limits':['New addresses replace LRU addresses separately for each guest thread and loop; evicted history is unavailable.',
                  'Peer publication/read correlation does not prove every iteration is synchronization.',
                  'No successful task or application-output equivalence is inferred from diagnostic events.']}
