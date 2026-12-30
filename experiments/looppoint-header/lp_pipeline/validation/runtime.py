"""Compile the loop inventory to a QEMU probe plan; verify bounded online receipts."""
from lp_pipeline.files import dump, sha
from lp_pipeline.graphs.elf import parse_disassembly, control
from lp_pipeline.validation.predicates import register


def write_plan(directory, inventory, candidates, text, observed):
    """I=ELF identity/transfer, D=known dynamic successor, L=loop, B=body,
    P=predicate and register dependency, S=condition notification call site.
    A missing dynamic baseline (SCFG) is distinct from an empty observed set.
    """
    binary = inventory['binary_sha256']
    if binary != candidates['binary_sha256']:
        raise ValueError('runtime plan ELF mismatch')
    loops = {r['loop_id']:r for r in inventory['loops']}
    instructions = {hex(i['pc']):i for i in parse_disassembly(text)}
    plans = []
    path = directory/'runtime-plan.tsv'
    with path.open('w') as out:
        def emit(*fields):
            print(*fields, sep='\t', file=out)
        emit('H', binary, int(observed is not None))
        transfers = set()
        for pc, ins in instructions.items():
            transfer = control(ins)[0] in ('jump','branch','indirect')
            if transfer: transfers.add(pc)
            emit('I',pc,hex(ins['opcode']),ins['size'],int(transfer))
        if observed is not None:
            for src,dst in sorted(observed):
                if src in transfers: emit('D',src,dst)
        owned = set()
        for row in candidates['candidates'] + candidates['behavior_plans']:
            loop = loops[row['loop_id']]
            body = set(loop['body_instruction_pcs'])
            if body != set(row.get('body',row.get('instruction_pcs',[]))) or owned & body:
                raise ValueError('ambiguous runtime loop body')
            owned.update(body)
            index = len(plans)+1
            kind = 'POLL' if 'runtime_predicate' in row else row['kind']
            entry = dict(index=index,loop_id=row['loop_id'],kind=kind,header_pc=loop['header_pc'],
                         backedges=loop['backedges'],exit_edges=loop['exit_edges'],probe=row)
            plans.append(entry)
            emit('L',index,kind,loop['header_pc'],row.get('pc',0),row.get('test',row.get('branch',0)),
                 row.get('failure_pc',row.get('target',0)),row.get('success_pc',0),
                 row.get('load_index',0),int(row.get('continue_equal',False)))
            for pc in loop['body_instruction_pcs']: emit('B',pc)
            if kind == 'POLL':
                pred = row['runtime_predicate']
                for p in pred.get('tests',[pred]):
                    emit('P',p['load_pc'],p['branch_pc'],p['exit_pc'],register(p['load_register']),
                         register(p['target_register']),int(p['continue_comparison']=='eq_expr'))
        for pc,role in sorted(candidates['behavior_sites'].items()):
            if role == 'SIGNAL': emit('S',pc)
    result = dict(schema_version=1,binary_sha256=binary,plan_sha256=sha(path),plans=plans,
                  compare_observed_edges=observed is not None)
    dump(directory/'runtime-plan.json',result)
    return result


def counts(row, *fields):
    for name in fields:
        if type(row.get(name)) is not int or row[name] < 0:
            raise ValueError('missing or invalid online counter: '+name)
    return [row[name] for name in fields]


def read_summary(doc, manifest):
    """Never trust a flag alone. Check raw counts before the shared multi-run gate."""
    if (doc.get('schema_version') != 1 or doc.get('complete') is not True or
            any(doc.get(k)!=manifest[k] for k in ('binary_sha256','plan_sha256')) or
            any(counts(doc,'missing_registers','code_changes','dropped')) or
            not isinstance(doc.get('reports'),list) or len(doc['reports'])!=len(manifest['plans'])):
        raise ValueError('incomplete or mismatched online validation')
    truncated, = counts(doc,'new_edges_dropped')
    scope = 'unseen_user_transfers_review_only' if manifest['compare_observed_edges'] else 'no_dynamic_baseline'
    if doc.get('edge_scope')!=scope or not isinstance(doc.get('new_edges'),list):
        raise ValueError('missing runtime edge coverage')
    for edge in doc['new_edges']:
        if not all(edge.get(k) for k in ('src','dst')) or not counts(edge,'count')[0]:
            raise ValueError('invalid runtime delta edge')
    result = {}
    for plan,raw in zip(manifest['plans'],doc['reports']):
        if raw.get('index')!=plan['index'] or plan['loop_id'] in result:
            raise ValueError('wrong runtime plan index')
        r = dict(raw)
        kind = plan['kind']
        gaps, = counts(r,'gaps')
        if kind=='POLL':
            total,ok,ready,bad = counts(r,'observed_episodes','proven_episodes',
                                        'ready_on_entry_episodes','unproven_episodes')
            if total!=ok+ready+bad: raise ValueError('invalid episode totals')
            example=r.get('example',{})
            if ok and (not all(example.get(k) for k in ('thread_id','writer_thread_id','writer_pc','address'))
                       or example['thread_id']==example['writer_thread_id']):
                raise ValueError('missing peer publication example')
            r.update(malformed_events=gaps+truncated,loop_id=plan['probe']['runtime_loop_id'])
        elif kind in ('COND_WAIT','FUTEX_WAIT'):
            calls,unresolved = counts(r,'calls','unresolved')
            if kind=='COND_WAIT':
                matches, = counts(r,'matched_peer_rechecks')
                if matches>calls: raise ValueError('excess condition matches')
                ok = calls==matches
            else:
                successes,retries = counts(r,'zero_returns','retry_edges')
                if successes>calls: raise ValueError('excess syscall returns')
                ok = calls==successes and retries>=calls
                r['returns']={'0':successes} if ok else {'0':successes,'unconfirmed':calls-successes}
            r['verified'] = calls>0 and ok and not (gaps or unresolved or truncated)
        elif kind=='ATOMIC_RETRY':
            f,s,fe,se = counts(r,'failures','successes','failure_edges','success_edges')
            r['verified'] = f==fe>0 and s==se>0 and not (gaps or truncated)
        elif kind=='COMPUTE':
            changes,backedges = counts(r,'output_address_changes','backedges')
            r['verified'] = changes>0 and backedges>0 and not (gaps or truncated)
        else:
            r.update(verified=False,reason='shared read-modify-write requires separate success path')
        result[plan['loop_id']]=r
    return result
