#!/usr/bin/env python3
"""Machine-loop polling candidates from the shared SCFG/DCFG inventory.

Only emits KEEP candidates; dynamic publication/exit proof admits filtering.
No source parser, compiler IR gate or historical candidate entry is loaded here.
"""
from collections import defaultdict
import re
from lp_pipeline.graphs.elf import parse_disassembly as _parse_disassembly, CONDITIONAL_BRANCHES

LOADS={'ld','lw','lwu','lh','lhu','lb','lbu','c.ld','c.lw','c.ldsp','c.lwsp'}
JUMPS={'j','c.j'}
LR={'lr.'+width+suffix for width in ('w','d') for suffix in ('','.aq','.rl','.aqrl')}
POLL_LOADS=LOADS|LR


def pure_poll_bodies(disassembly, headers, *, parsed_functions=None):
    functions=parsed_functions
    if functions is None:
        functions=defaultdict(list)
        for ins in _parse_disassembly(disassembly):functions[ins['function']].append(ins)
    results=[]
    for header in headers:
        evidence=header.get('evidence',{})
        if not evidence.get('dominates_latch'):continue
        fn=evidence.get('function');rows=functions.get(fn,[]);by_pc={x['pc']:x for x in rows};pred=defaultdict(set)
        head=int(header['pc'],16);latches=[int(x,16) for x in evidence.get('backedge_sources',[])]
        if head not in by_pc or not latches:continue
        explicit=header.get('body_instruction_pcs')
        if explicit is not None:
            nodes={int(pc,16) for pc in explicit}
            if not nodes<=set(by_pc):continue
        else:
            for ins in rows:
                pc=ins['pc'];op=ins['mnemonic'];next_pc=pc+ins['size'];target=ins['target_pc']
                if op in CONDITIONAL_BRANCHES:succ={next_pc,target}
                elif op in JUMPS:succ={target}
                elif op in {'ret','jr','c.jr'}:succ=set()
                else:succ={next_pc}
                for child in succ:
                    if child in by_pc:pred[child].add(pc)
            nodes={head};stack=list(latches)
            while stack:
                pc=stack.pop()
                if pc in nodes:continue
                nodes.add(pc);stack.extend(pred[pc]-nodes)
        body=[by_pc[x] for x in sorted(nodes)]
        if len(body)>32 or not any(x['mnemonic'] in POLL_LOADS for x in body):continue
        # Only a single read-only LR plus predicate can use the poll evidence path.
        # RMW/SC are handled separately, never as plain loads.
        if any(x['mnemonic'] in LR for x in body) and (len(body)!=2 or body[0]['mnemonic'] not in LR):continue
        if any(x['mnemonic'] not in POLL_LOADS|CONDITIONAL_BRANCHES|JUMPS|{'nop','c.nop'} for x in body):continue
        loads=[];written=set();valid=True
        for ins in body:
            if ins['mnemonic'] not in POLL_LOADS:continue
            operands=ins['operands'].split('#',1)[0]
            match=re.match(r'\s*(\w+)\s*,\s*(-?(?:0x)?[0-9a-fA-F]+)?\((\w+)\)',operands)
            if not match:valid=False;break
            destination,offset,base=match.groups();written.add(destination)
            loads.append({'pc':hex(ins['pc']),'destination':destination,'base_register':base,'offset':offset or '0'})
        if not valid or any(x['base_register'] in written for x in loads):continue
        # Each predicate must test a repeated load. Other operands are loop-
        # invariant because this body contains no non-load register writes.
        # This only admits a candidate; its exit value needs dynamic proof.
        invariant_predicates=set()
        for ins in body:
            if ins['mnemonic'] not in CONDITIONAL_BRANCHES:continue
            registers=ins['operands'].split('#',1)[0].split(',')[:-1]
            registers={x.strip() for x in registers}
            if not registers or not registers.intersection(written):valid=False
            invariant_predicates.update(registers-written-{'zero','x0'})
        if not valid:continue
        results.append({'header_pc':hex(head),'function':fn,'latches':[hex(x) for x in latches],
            'instruction_pcs':[hex(x['pc']) for x in body],'loads':loads,
            'invariant_predicate_registers':sorted(invariant_predicates),
            'assembly':[x['source_line'] for x in body],
            'machine_evidence':'natural loop; only invariant-address loads and predicate branches; no stores/calls/progress operations'})
    return results


def discover_machine(inventory, disassembly, *, sync_calls=frozenset()):
    """Use canonical machine loops; no source syntax or IR admission gate."""
    from lp_pipeline.graphs.cfg import adjacency, dominators
    from lp_pipeline.graphs.elf import control
    from lp_pipeline.validation.predicates import register, ABI
    instructions={hex(i['pc']):i for i in _parse_disassembly(disassembly)}
    functions=defaultdict(list)
    for ins in instructions.values():functions[ins['function']].append(ins)
    candidates=[];rejected=[]
    for loop in inventory['loops']:
        reason=None;candidate=None
        if loop['structure']!='NATURAL_LOOP' or loop['coverage']['unresolved']:
            reason='unsupported_or_unresolved_structure'
        pcs=set(loop['body_instruction_pcs'])
        if not reason and len(pcs)>32:reason='body_exceeds_supported_pure_poll_limit'
        if not reason and (not pcs or not pcs<=instructions.keys()):
            reason='machine_body_missing_from_ELF'
        if not reason:
            fn=instructions[loop['header_pc']]['function']
            header={'pc':loop['header_pc'],'body_instruction_pcs':loop['body_instruction_pcs'],
                    'evidence':{'function':fn,'dominates_latch':True,'backedge_sources':loop['latch_pcs']}}
            bodies=pure_poll_bodies(disassembly,[header],parsed_functions=functions)
            if not bodies:reason='unsupported_body_or_side_effects'
            else:candidate=bodies[0]
        tests=[]
        if not reason:
            branches=sorted([instructions[p] for p in pcs if instructions[p]['mnemonic'] in CONDITIONAL_BRANCHES],key=lambda i:i['pc'])
            loads=candidate['loads']
            if len(branches)!=len(loads) or not branches:
                reason='predicate_load_count_mismatch'
        if not reason:
            edges=[]
            for pc in pcs:
                ins=instructions[pc];kind,dst=control(ins)
                next_pc=ins['pc']+ins['size']
                targets=([dst,next_pc] if kind=='branch' else [dst] if kind=='jump' else [next_pc])
                edges.extend((pc,hex(t)) for t in targets if t is not None and hex(t) in pcs)
            succ,pred=adjacency(pcs,edges);_,dominates=dominators(loop['header_pc'],pcs,succ,pred)
            destinations=[register(l['destination']) for l in loads]
            if len(set(destinations))!=len(destinations) or any(register(l['base_register']) in destinations for l in loads):
                reason='overwritten_load_or_address_register'
        if not reason:
            for branch in branches:
                args=[a.strip() for a in branch['operands'].split('#')[0].split(',')]
                op=branch['mnemonic']
                if op in {'beqz','bnez','c.beqz','c.bnez'}:
                    left,right=args[0],'zero';equal=op in {'beqz','c.beqz'}
                elif op in {'beq','bne'}:
                    left,right=args[:2];equal=op=='beq'
                else:reason='unsupported_predicate_relation';break
                lr,rr=register(left),register(right)
                matching=[l for l in loads if register(l['destination']) in {lr,rr}]
                if len(matching)!=1 or lr==rr:reason='predicate_not_dependent_on_unique_load';break
                load=matching[0];dest=register(load['destination']);target=rr if lr==dest else lr
                if not dominates(load['pc'],hex(branch['pc'])):
                    reason='load_does_not_dominate_predicate';break
                taken_inside=hex(branch['target_pc']) in pcs
                fall_inside=hex(branch['pc']+branch['size']) in pcs
                if taken_inside==fall_inside:reason='predicate_must_have_one_loop_exit';break
                predicate={'branch_pc':hex(branch['pc']),'load_pc':load['pc'],'load_register':ABI[dest],
                    'target_register':ABI[target],'continue_comparison':'eq_expr' if equal==taken_inside else 'ne_expr',
                    'target_kind':'constant' if target==0 else 'loop_invariant',
                    'exit_pc':hex(branch['pc']+branch['size']) if taken_inside else hex(branch['target_pc'])}
                if target==0:predicate['target_value']=0
                tests.append(predicate)
            if not reason and len({t['load_pc'] for t in tests})!=len(loads):reason='load_has_no_unique_predicate'
            if not reason and len(tests)>1 and not all(t['target_kind']=='constant' and t['target_value']==0
                    and t['continue_comparison']=='eq_expr' for t in tests):
                reason='unsupported_multiple_predicate_combination'
        if reason:
            rejected.append({'loop_id':loop['loop_id'],'header_pc':loop['header_pc'],'decision':'KEEP','reason':reason})
            continue
        predicate=tests[0] if len(tests)==1 else {'combine':'all','tests':tests}
        atomic=any(instructions[p]['mnemonic'] in LR for p in pcs)
        candidates.append({**candidate,'behavior':'ATOMIC_POLL_WAIT' if atomic else 'PURE_POLL_WAIT','loop_id':loop['loop_id'],'runtime_loop_id':len(candidates)+1,
            'runtime_predicate':predicate,'machine_evidence_version':1,'decision':'KEEP',
            'status':'MACHINE_POLL_CANDIDATE','source_evidence':[]})
    from lp_pipeline.validation.behavior import behavior_plan
    plans,sites=behavior_plan(inventory,instructions,candidates,sync_calls=sync_calls)
    return {'schema_version':3,'behavior_plans':plans,'behavior_sites':sites,'binary_sha256':inventory['binary_sha256'],
        'candidate_backend':'machine_loop_inventory','candidates':candidates,'rejected':rejected,
        'AI_input_used':False,'automatic_filter_map_changed':False,
        'limitation':'rejected refers to pure polling only; other behavior plans are validated separately'}
