"""Potential barrier completion sites across final-ELF tail transfers.

This is a may-reach interprocedural summary, not a proof that every call waits.
Only transfers to exact decoded function entries are propagated. Ordinary calls
inside a wrapper never make the wrapper a tail summary. No SCFG is constructed.
Dynamic object/generation/return evidence and repeatability checks remain required.
"""
from collections import defaultdict, deque
from lp_pipeline.graphs.elf import control, parse_disassembly


def discover_barrier_returns(disassembly, operations, binary_sha256):
    instructions = parse_disassembly(disassembly)
    functions = {}
    by_pc = {}
    current = None
    for ins in instructions:
        if current is None or ins['function'] != current['name']:
            current = {'entry': ins['pc'], 'name': ins['function'], 'instructions': []}
            functions[current['entry']] = current
        current['instructions'].append(ins)
        by_pc[ins['pc']] = (ins, current['entry'])

    known = defaultdict(list)
    unresolved = []
    for operation in operations:
        if operation.get('kind') != 'BARRIER':
            continue
        entry = int(str(operation['begin']), 0)
        if entry not in functions:
            unresolved.append({'reason': 'BARRIER_ENTRY_NOT_DECODED',
                               'operation': operation['symbol'], 'target_pc': hex(entry)})
            continue
        known[entry].append(operation['symbol'])

    callers = []
    reverse_tails = defaultdict(list)
    tail_edges = []
    for entry, function in functions.items():
        previous = None
        for ins in function['instructions']:
            kind, target = control(ins, previous)
            previous = ins
            if kind not in {'call', 'jump', 'indirect'}:
                continue
            # A resolved AUIPC/JALR x0 pair is a tail transfer. Unresolved
            # indirect targets are coverage gaps; symbol comments alone do not
            # turn loads/stores into control flow.
            is_resolved_tail = (kind == 'jump' or kind == 'indirect' and target is not None)
            if target is None:
                unresolved.append({'reason': 'UNRESOLVED_INDIRECT_TRANSFER',
                                   'function': function['name'], 'transfer_pc': hex(ins['pc']),
                                   'transfer_kind': kind})
                continue
            if target not in functions:
                if target not in by_pc or by_pc[target][1] != entry:
                    unresolved.append({'reason': 'TARGET_NOT_FUNCTION_ENTRY',
                                       'function': function['name'], 'transfer_pc': hex(ins['pc']),
                                       'target_pc': hex(target), 'transfer_kind': kind})
                continue
            if is_resolved_tail:
                if target == entry:
                    continue
                edge = {'function': function['name'], 'function_entry_pc': hex(entry),
                        'transfer_pc': hex(ins['pc']), 'target_pc': hex(target),
                        'target_function': functions[target]['name'],
                        'assembly': ins['source_line']}
                reverse_tails[target].append((entry, edge))
                tail_edges.append(edge)
            elif kind == 'call':
                # Runtime scope tracking reads ra/x1. Alternate-link calls
                # cannot use this return contract without a matching collector.
                rd = (ins['opcode'] >> 7) & 31 if ins['size'] == 4 else 1
                if rd != 1:
                    unresolved.append({'reason': 'UNSUPPORTED_LINK_REGISTER',
                                       'transfer_pc': hex(ins['pc']), 'link_register': rd,
                                       'target_pc': hex(target)})
                    continue
                callers.append((function, ins, target))

    # Fixed point over reverse tail edges, one shortest witness per
    # (function entry, known operation). Each pair is enqueued once, including
    # cyclic wrapper graphs. Witnesses never require unbounded path expansion.
    summaries = defaultdict(dict)
    queue = deque()
    for entry in sorted(known):
        for symbol in sorted(set(known[entry])):
            summaries[entry][symbol] = []
            queue.append((entry, symbol))
    while queue:
        target, symbol = queue.popleft()
        path = summaries[target][symbol]
        for entry, edge in reverse_tails.get(target, []):
            if symbol in summaries[entry]:
                continue
            summaries[entry][symbol] = [edge, *path]
            queue.append((entry, symbol))

    markers = []
    for function, ins, target in callers:
        if not summaries.get(target):
            continue
        continuation = ins['pc'] + ins['size']
        if continuation not in by_pc or by_pc[continuation][1] != function['entry']:
            unresolved.append({'reason': 'CALL_CONTINUATION_NOT_IN_FUNCTION',
                               'function': function['name'], 'call_pc': hex(ins['pc']),
                               'target_pc': hex(target)})
            continue
        for operation, path in sorted(summaries[target].items()):
            markers.append({'return_pc': hex(continuation), 'call_pc': hex(ins['pc']),
                            'operation': operation, 'caller': function['name'],
                            'callee': functions[target]['name'], 'callee_entry_pc': hex(target),
                            'tail_call_chain': path,
                            'source': 'source-contract+GCC+ELF',
                            'runtime_validation_required': True,
                            'qualification': 'candidate only: actual barrier entry, object, generation, '
                                             'participating threads and caller return must be verified; '
                                             'tail reachability is not an all-path or stable-state proof'})
    markers.sort(key=lambda row: (int(row['return_pc'], 16), row['operation']))
    return {'schema_version': 1, 'binary_sha256': binary_sha256,
            'status': 'COMPILER_OPERATION_RETURN_CANDIDATES', 'markers': markers,
            'tail_edges': tail_edges,
            'tail_summaries': [{'function_entry_pc': hex(entry),
                                'function': functions[entry]['name'],
                                'operation': symbol, 'tail_call_chain': path}
                               for entry, operations_by_name in sorted(summaries.items())
                               for symbol, path in sorted(operations_by_name.items())],
            'unresolved': unresolved,
            'limitations': ['Only resolved transfers to exact function entries are supported',
                            'Ordinary calls followed by further work are not tail summaries',
                            'One shortest tail witness per function/operation; no all-path guarantee',
                            'Initial state, input identity and runtime evidence remain independent gates']}
