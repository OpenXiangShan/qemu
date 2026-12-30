"""Validate actual branch targets and publications for compiler polling candidates."""
from collections import defaultdict

ABI=['zero','ra','sp','gp','tp','t0','t1','t2','s0','s1','a0','a1','a2','a3','a4','a5','a6','a7','s2','s3','s4','s5','s6','s7','s8','s9','s10','s11','t3','t4','t5','t6']

def register(name):
    if name=='fp':return 8
    return int(name[1:]) if name.startswith('x') and name[1:].isdigit() else ABI.index(name)


def validate_compiler_episodes(events,loop_id,predicate):
    specs=predicate.get('tests',[predicate]);by_branch={p['branch_pc']:p for p in specs}
    load_pcs={p['load_pc'] for p in specs}
    groups={};writes={};previous=0;footer=None;invalid=0
    for e in events:
        if e['event']=='COMPLETE':
            if footer is not None:raise ValueError('duplicate completion')
            footer=e;continue
        if type(e.get('seq')) is not int or e['seq']<=previous:raise ValueError('poll event ordering invalid')
        previous=e['seq']
        if e['event']=='POLL_WRITE':writes[e['seq']]=e;continue
        if e.get('loop_id')!=loop_id:continue
        key=(e.get('thread_id'),e.get('episode'))
        if not key[0] or type(key[1]) is not int:raise ValueError('missing poll identity')
        if e['event']=='POLL_ENTER':
            if key in groups:raise ValueError('duplicate entry')
            groups[key]={'entry':e,'exit':None,'reads':[],'tests':[]}
        elif key not in groups:invalid+=1
        elif e['event']=='POLL_EXIT':groups[key]['exit']=e
        elif e['event']=='POLL_READ':groups[key]['reads'].append(e)
        elif e['event']=='POLL_TEST':groups[key]['tests'].append(e)
    if not footer or not footer.get('roi_end_seen') or footer.get('missing_registers') or footer.get('call_stack_diagnostics',0):
        raise ValueError('incomplete compiler polling capture')
    proven=[];ready=[];unproven=[]
    for (thread,episode),g in groups.items():
        reads=[x for x in g['reads'] if x['pc'] in load_pcs];tests=g['tests'];reason=None
        target_values=defaultdict(set);observations=[]
        for t in tests:
            p=by_branch.get(t['pc'])
            if p is None:reason='wrong predicate branch';break
            mapping={t['left_register']:int(t['left_value'],16),t['right_register']:int(t['right_value'],16)}
            if register(p['load_register']) not in mapping or register(p['target_register']) not in mapping:
                reason='wrong predicate registers';break
            observed=mapping[register(p['load_register'])];target=mapping[register(p['target_register'])]
            target_values[p['branch_pc']].add(target)
            preceding=[r for r in reads if r['pc']==p['load_pc'] and r['seq']<t['seq']]
            if not preceding:reason='predicate without load';break
            last=preceding[-1];mask=(1<<(8*last['size']))-1
            if observed&mask!=int(last['value'],16):reason='predicate/load value mismatch';break
            continuing=(observed==target) if p['continue_comparison']=='eq_expr' else (observed!=target)
            if continuing!=t['continues']:reason='predicate direction mismatch';break
            if not continuing and t['next_pc']!=p['exit_pc']:reason='wrong exit edge';break
            observations.append((t,observed,target,last))
        if not reason and (not tests or any(len(v)!=1 for v in target_values.values())):reason='missing or changing comparison target'
        for p in specs:
            values=target_values.get(p['branch_pc'])
            if not reason and values and p['target_kind']=='constant' and next(iter(values))!=(p['target_value']&((1<<64)-1)):
                reason='compiler constant/actual target mismatch'
        if not reason and (not g['exit'] or g['exit']['pc']!=by_branch[tests[-1]['pc']]['exit_pc'] or observations[-1][0]['continues'] or tests[-1]['seq']>=g['exit']['seq']):
            reason='missing matching final predicate/exit'
        addresses=defaultdict(set)
        for r in reads:addresses[r['pc']].add(r['address'])
        if not reason and any(len(v)!=1 for v in addresses.values()):reason='load address changed'
        first_tests={}
        for t,_,_,_ in observations:first_tests.setdefault(t['pc'],t)
        for branch,t in first_tests.items():
            spec=by_branch[branch]
            before=[r for r in reads if r['pc']==spec['load_pc'] and r['seq']<t['seq']]
            if len(before)!=1:
                reason='missing initial predicate observation'
        proof=None
        if not reason:
            prior=set()
            for t,value,target,read in observations:
                if not t['continues'] and t['pc'] in prior:
                    w=writes.get(read.get('writer_seq'))
                    if w and w['thread_id']!=thread and w['address']==read['address'] and w['value']==read['value'] and w['size']==read['size'] and g['entry']['seq']<w['seq']<read['seq']<t['seq']<g['exit']['seq'] and read.get('writer_thread_id')==w['thread_id'] and read.get('writer_pc')==w['pc']:
                        proof={'thread_id':thread,'episode':episode,'comparison_target':target,'predicate_branch_pc':t['pc'],
                            'address':read['address'],'read_pc':read['pc'],'writer_thread_id':w['thread_id'],
                            'writer_pc':w['pc'],'writer_seq':w['seq'],'observed_change_seq':read['seq'],'exit_seq':g['exit']['seq']}
                if t['continues']:prior.add(t['pc'])
        if proof:proven.append(proof)
        elif not reason and not any(t['continues'] for t,_,_,_ in observations if t['pc']==observations[-1][0]['pc']):
            ready.append({'thread_id':thread,'episode':episode,'comparison_target':observations[0][2],'reason':'ready on initial observed test; not publication proof'})
        else:unproven.append({'thread_id':thread,'episode':episode,'reason':reason or 'no peer publication before predicate exit'})
    return {'loop_id':loop_id,'observed_episodes':len(groups),'proven_episodes':len(proven),
        'ready_on_entry_episodes':len(ready),'unproven_episodes':len(unproven),'malformed_events':invalid,
        'proofs':proven,'ready_on_entry':ready,'unproven':unproven,
        'scope':'observed executions; runtime target stable per episode, not necessarily across different objects'}
