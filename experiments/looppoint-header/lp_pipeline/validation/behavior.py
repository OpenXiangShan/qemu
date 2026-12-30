"""Conservative per-path rules for RV64 Linux. Never infer a wait from an opcode alone."""
from collections import Counter, defaultdict
import re
from lp_pipeline.graphs.elf import CONDITIONAL_BRANCHES, control
from lp_pipeline.validation.progress import retry_evidence

ROLES = {'COND':1, 'SIGNAL':2, 'SYSCALL':3, 'TEST':4, 'SC':5, 'ADDRESS':6}
COND = re.compile(r'^_*pthread_cond_(?:wait|timedwait|clockwait)$')
SIGNAL = re.compile(r'^_*pthread_cond_(?:signal|broadcast)$')
LOAD = {'lw','ld','lwu','lh','lhu','lb','lbu','c.ld','c.lw'}
STORE = {'sw','sd','sh','sb','fsd','fsw','c.sw','c.sd'}
EQ = {'beq','beqz','c.beqz','bne','bnez','c.bnez'}


def args(i):
    return [x.strip() for x in i['operands'].partition('#')[0].split(',')]


def base(i):
    m = re.search(r'\((\w+)\)', args(i)[-1])
    return m[1] if m else None


def adjacent(a,b):
    return a['pc']+a['size']==b['pc']


def direct_call(i, pattern):
    return control(i)[0]=='call' and pattern.fullmatch(i['target_name'] or '') and '+' not in i['operands']


def behavior_plan(inventory, instructions, polls, *, sync_calls):
    """Produce observations separately from pure poll probes (which require complete bodies)."""
    plans=[]; sites={}; poll_ids={c['loop_id'] for c in polls}
    for loop in inventory['loops']:
        pcs=set(loop['body_instruction_pcs'])
        if loop['loop_id'] in poll_ids or not pcs or not pcs<=instructions.keys():continue
        body=[instructions[p] for p in sorted(pcs,key=lambda x:int(x,16))]
        if loop['structure']!='NATURAL_LOOP' or loop['coverage']['unresolved']:continue
        # Attribute nested events to the leaf. The parent is marked MIXED separately.
        if loop.get('child_loop_ids'):continue
        plan={'loop_id':loop['loop_id'],'body':loop['body_instruction_pcs'],'function':body[0]['function']}
        calls=[i for i in body if hex(i['pc']) in sync_calls and direct_call(i,COND)]
        syscalls=[i for i in body if i['mnemonic']=='ecall']
        retry=retry_evidence(body,pcs)
        linear=all(adjacent(a,b) for a,b in zip(body,body[1:]))
        if calls:
            pairs=[(a,b) for a,b in zip(body,body[1:]) if adjacent(a,b) and a['mnemonic'] in LOAD
                   and b['mnemonic'] in EQ and args(a)[0] in args(b)[:-1]
                   and b['target_pc'] is not None and
                   ((hex(b['target_pc']) in pcs) != (hex(b['pc']+b['size']) in pcs))]
            if len(calls)!=1 or len(pairs)!=1:continue
            load,test=pairs[0]; call=calls[0]; eq=test['mnemonic'] in ('beq','beqz','c.beqz')
            plan.update(kind='COND_WAIT',pc=hex(call['pc']),test=hex(test['pc']),
                        load_index=args(test)[:-1].index(args(load)[0]),
                        continue_equal=(eq==(hex(test['target_pc']) in pcs)))
            sites[plan['pc']]='COND';sites[plan['test']]='TEST'
        elif any(control(i)[0]=='call' for i in body):
            # An opaque call may do useful work; never infer a wait from the call alone.
            continue
        elif len(syscalls)==1 and any(i['mnemonic'].startswith('amo') for i in body):
            call=syscalls[0];idx=body.index(call)
            # Restricted to straight-line materialization of Linux RV64 __NR_futex.
            number=next((i for i in reversed(body[:idx]) if args(i)[0]=='a7'),None)
            if not number or number['mnemonic']!='li' or args(number)!=['a7','98']:continue
            setup=body[body.index(number):idx+1]
            if not all(adjacent(a,b) and control(a)[0]=='linear' for a,b in zip(setup,setup[1:])):continue
            if not any(i['mnemonic'] in CONDITIONAL_BRANCHES and i['target_pc'] is not None and
                       i['pc']>call['pc'] and i['target_pc']<=call['pc'] for i in body):continue
            plan.update(kind='FUTEX_WAIT',pc=hex(call['pc']))
            sites[plan['pc']]='SYSCALL'
        elif retry['type']=='RETRY' and linear:
            sc=instructions[retry['sc_pc']];lr=instructions[retry['lr_pc']];branch=instructions[retry['backedge_pc']]
            if (not adjacent(sc,branch) or args(sc)[0] in ('zero','x0') or lr!=body[0]
                    or branch!=body[-1] or lr['mnemonic'].split('.')[1]!=sc['mnemonic'].split('.')[1]
                    or any(args(i)[0]==base(lr) and i['mnemonic'] not in CONDITIONAL_BRANCHES for i in body[:-2])):continue
            plan.update(kind='ATOMIC_RETRY',pc=retry['sc_pc'],branch=retry['backedge_pc'],
                        success_pc=hex(branch['pc']+branch['size']),failure_pc=retry['lr_pc'],
                        update_source=args(sc)[1])
            sites[plan['pc']]='SC'
        elif linear and len(body)==2 and body[0]['mnemonic'].startswith('amo') and body[1]['mnemonic'] in EQ:
            # AMOs write even on the exit iteration. Recognize, but never erase a successful RMW.
            i,b=body;rd=args(i)[0]
            if rd in ('zero','x0',base(i)) or rd not in args(b)[:-1] or b['target_pc']!=i['pc']:continue
            plan.update(kind='ATOMIC_POLL_WAIT',pc=hex(i['pc']),test=hex(b['pc']),writes_memory=True)
        elif linear and len(body)<=64 and body[-1]['mnemonic'] in CONDITIONAL_BRANCHES and body[-1]['target_pc']==body[0]['pc']:
            if any(control(i)[0]!='linear' or i['mnemonic'].startswith(('amo','sc.','lr.')) for i in body[:-1]):continue
            # A stored result and a changing destination, not a pure delay counter.
            steps={args(i)[0] for i in body if i['mnemonic']=='addi' and len(args(i))==3
                   and args(i)[0]==args(i)[1] and args(i)[2] not in ('0','0x0')}
            stores=[i for i in body if i['mnemonic'] in STORE and base(i) in steps-{'sp','tp','zero'}]
            if not stores:continue
            plan.update(kind='COMPUTE',pc=hex(stores[0]['pc']),branch=hex(body[-1]['pc']),
                        target=hex(body[0]['pc']),address_register=base(stores[0]))
            sites[plan['pc']]='ADDRESS'
        else:continue
        plans.append(plan)
    if 'COND' in sites.values():
        for pc,i in instructions.items():
            if pc in sync_calls and direct_call(i,SIGNAL):sites[pc]='SIGNAL'
    return plans,sites


def probe_table(candidates):
    return ''.join(f'{pc}\t{ROLES[role]}\n' for pc,role in sorted(candidates['behavior_sites'].items()))


def edge_counts(capture):
    counts=Counter()
    for e in capture['edges']:
        if e['kind']=='flow':counts[e['src'],e['dst']]+=e['count']
    return counts


def event_index(events):
    index=defaultdict(list); previous=0
    if not events or events[-1]['event']!='COMPLETE':raise ValueError('missing final ROI receipt')
    end=events[-1]
    if not end.get('roi_end_seen') or end.get('missing_registers') or end.get('call_stack_diagnostics'):
        raise ValueError('incomplete behavior capture')
    for e in events[:-1]:
        if e['event']=='COMPLETE' or type(e.get('seq'))!=int or e['seq']<=previous:
            raise ValueError('invalid behavior event ordering')
        previous=e['seq']
        if e['event']!='BEHAVIOR':continue
        if not e.get('thread_id') or any(type(e.get(k))!=int for k in ('a','b','c')):
            raise ValueError('malformed behavior event')
        index[e['pc']].append(e)
        if e['kind']=='SIGNAL':index['signals'].append(e)
    return index, not any(end.get(k) for k in ('behavior_dropped','probe_truncated','probe_dropped_events'))


def condition(plan,index):
    # Pair by software thread, callsite and object. A spurious wakeup is not proof.
    last={};pending={};proven=0;problems=0;calls=0
    events=index[plan['pc']]+index[plan['test']]+index['signals']
    for e in sorted(events,key=lambda x:x['seq']):
        k=e['kind'];t=e['thread_id'];a,b=e['a'],e['b']
        if k=='SIGNAL':
            for owner,p in pending.items():
                if owner!=t and p['object']==a and not p['returned']:p['peer']=True
        elif k=='TEST' and e['pc']==plan['test']:
            v,target=(a,b) if plan['load_index']==0 else (b,a)
            waiting=(v==target)==plan['continue_equal']
            if t in pending:
                p=pending.pop(t)
                if p['returned'] and p['peer'] and p['target']==target and not waiting:proven+=1
                else:problems+=1
            last[t]=target if waiting else None
        elif k=='COND':
            calls+=1;target=last.pop(t,None)
            if t in pending or target is None or not a or not b:problems+=1
            pending[t]=dict(target=target,object=a,peer=False,returned=False)
        elif k=='RETURN' and t in pending and not pending[t]['returned'] and a==0 and b==pending[t]['object']:
            pending[t]['returned']=True
        else:problems+=1
    return dict(calls=calls,matched_peer_rechecks=proven,unresolved=problems+len(pending),
                verified=calls>0 and calls==proven and not problems and not pending)


def futex(events):
    pending={};returns=Counter();bad=0;calls=0
    for e in events:
        t=e['thread_id'];a,b,obj=e['a'],e['b'],e['c']
        if e['kind']=='SYSCALL':
            calls+=1
            if t in pending or a!=98 or (b & ~(128|256)) not in (0,9) or not obj or obj%4:bad+=1
            pending[t]=obj
        elif e['kind']=='RETURN' and t in pending:
            if pending.pop(t)!=b:bad+=1
            returns[str(a-(1<<64) if a>=1<<63 else a)]+=1
        else:bad+=1
    return dict(calls=calls,returns=dict(returns),unresolved=bad+len(pending),
                verified=calls>0 and not bad and not pending and returns['0']==calls)


def check_plan(plan,run,edges):
    index,ok=run;kind=plan['kind'];pc=plan['pc'];events=index[pc]
    if not ok:return {'verified':False,'reason':'incomplete event capture'}
    if kind=='COND_WAIT':return condition(plan,index)
    if kind=='FUTEX_WAIT':
        r=futex(events)
        if edges is not None:
            r['retry_edges']=sum(n for (src,dst),n in edges.items() if src in plan['body'] and dst in plan['body']
                                 and int(src,16)>int(pc,16)>=int(dst,16))
            r['verified'] &= r['retry_edges']>=r['calls']
        return r
    if kind=='ATOMIC_RETRY':
        if len(events)!=1 or events[0]['kind']!='SC':return {'verified':False,'reason':'missing SC status'}
        e=events[0];failed,success=e['a'],e['b']
        valid=e['c']==0 and failed>0 and success>0
        if edges is not None:
            valid &= (failed==edges[plan['branch'],plan['failure_pc']] and
                      success==edges[plan['branch'],plan['success_pc']])
        return dict(verified=valid,failures=failed,successes=success,gaps=e['c'])
    if kind=='COMPUTE':
        changes=sum(e['b'] for e in events if e['kind']=='ADDRESS' and 0<e['b']<e['a'])
        return dict(verified=changes>0 and (edges is None or edges[plan['branch'],plan['target']]>0),
                    output_address_changes=changes)
    return {'verified':False,'reason':'shared read-modify-write requires separate success path'}
