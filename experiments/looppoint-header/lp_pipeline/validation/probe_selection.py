"""Bound passive observations to supported exit-predicate register slices.

This is an address-selection heuristic, not a WAIT/COMPUTE classifier. It follows
all intraloop predecessors and records unsupported/live-in definitions instead of
silently observing every memory access. No IR, SCFG or historical map is required.
"""
from collections import defaultdict
from lp_pipeline.graphs.elf import parse_disassembly, control


def integer_effect(ins):
    """Return (defined GPR, used GPRs, memory producer, unsupported effect)."""
    op, size = ins['opcode'], ins['size']
    if size == 4:
        code, rd, rs1, rs2 = op & 127, (op >> 7) & 31, (op >> 15) & 31, (op >> 20) & 31
        if code == 0x03: return rd, (), True, False
        if code == 0x2f:
            if (op >> 27) & 31 == 3: return rd, (), False, True  # SC status, not a loaded value
            return rd, (), True, False
        if code in (0x33, 0x3b): return rd, (rs1, rs2), False, False
        if code in (0x13, 0x1b): return rd, (rs1,), False, False
        if code in (0x17, 0x37): return rd, (), False, False
        if code in (0x23, 0x27, 0x07, 0x63, 0x0f): return None, (), False, False
        if code in (0x6f, 0x67) and rd == 0: return None, (), False, False
        return None, (), False, True
    if size == 2:
        q, f, rd, rs2 = op & 3, (op >> 13) & 7, (op >> 7) & 31, (op >> 2) & 31
        prime = 8 + ((op >> 7) & 7)
        if q == 0:
            if f in (2, 3): return 8 + ((op >> 2) & 7), (), True, False
            if f == 0: return 8 + ((op >> 2) & 7), (2,), False, False
            if f in (1, 5, 6, 7): return None, (), False, False
        if q == 1:
            if f in (0, 1): return rd, (rd,), False, False
            if f == 2: return rd, (), False, False
            if f == 3: return rd, (2,) if rd == 2 else (), False, False
            if f == 4:
                uses = (prime, 8 + ((op >> 2) & 7)) if ((op >> 10) & 3) == 3 else (prime,)
                return prime, uses, False, False
            if f in (5, 6, 7): return None, (), False, False
        if q == 2:
            if f in (2, 3): return rd, (), True, False
            if f == 0: return rd, (rd,), False, False
            if f == 4 and rs2:
                return rd, (rd, rs2) if op & 0x1000 else (rs2,), False, False
            if f == 4 and not (op & 0x1000): return None, (), False, False
            if f in (1, 5, 6, 7): return None, (), False, False
    return None, (), False, True


def branch_registers(ins):
    op = ins['opcode']
    if ins['size'] == 4 and op & 127 == 0x63:
        return ((op >> 15) & 31, (op >> 20) & 31)
    if ins['size'] == 2 and op & 3 == 1 and (op >> 13) & 7 in (6, 7):
        return (8 + ((op >> 7) & 7), 0)
    return None


def select_observations(request, text, *, max_slice_states=100000):
    if max_slice_states < 1: raise ValueError('slice state limit must be positive')
    instructions = parse_disassembly(text)
    by_pc = {i['pc']: i for i in instructions}
    previous = {i['pc']: instructions[n-1] if n else None for n, i in enumerate(instructions)}
    rows = []
    for spec in request['loops']:
        if spec.get('decision') != 'KEEP': raise ValueError('diagnostic selection must remain KEEP')
        pcs = {int(p, 16) for p in spec['instruction_pcs']}
        if not pcs or not pcs <= by_pc.keys(): raise ValueError('probe instruction absent from ELF')
        predecessors = defaultdict(set)
        branches = []; gaps = set(); loads = set(); slice_count = 0
        for pc in sorted(pcs):
            ins = by_pc[pc]; kind, target = control(ins, previous[pc]); fall = pc + ins['size']
            if kind == 'branch':
                successors = [target, fall]
                if target is None: gaps.add((pc, 'unresolved_branch_target'))
                if target not in pcs or fall not in pcs:
                    if branch_registers(ins) is not None: branches.append(pc)
                    else: gaps.add((pc, 'unsupported_exit_predicate'))
            elif kind in ('jump', 'indirect'):
                successors = [target]
                if target is None: gaps.add((pc, 'unresolved_indirect_transfer'))
            elif kind in ('return', 'trap', 'system'):
                successors = []
            else:
                successors = [fall]
            for dest in successors:
                if dest in pcs: predecessors[dest].add(pc)
        for branch in branches:
            work = [(p, r) for r in branch_registers(by_pc[branch]) if r for p in predecessors[branch]]
            visited = set(); found = False
            while work:
                pc, reg = work.pop()
                if (pc, reg) in visited: continue
                if slice_count >= max_slice_states:
                    gaps.add((branch, 'slice_state_limit'));work.clear();break
                visited.add((pc, reg));slice_count += 1
                ins = by_pc[pc]; kind, _ = control(ins, previous[pc])
                rd, uses, load, unknown = integer_effect(ins)
                if kind == 'call' or unknown:
                    gaps.add((pc, 'unsupported_definition_or_call'));continue
                if rd == reg and rd:
                    if load:
                        loads.add(pc);found = True;continue
                    regs = [r for r in uses if r]
                else:
                    regs = [reg]
                if regs and not predecessors[pc]: gaps.add((pc, 'live_in_definition'))
                work.extend((pred, r) for r in regs for pred in predecessors[pc])
            if not found: gaps.add((branch, 'no_supported_loop_local_load'))
        if not branches: gaps.add((min(pcs), 'no_supported_conditional_exit'))
        rows.append({'probe_id': spec['probe_id'], 'loop_id': spec['loop_id'],
            'header': spec['header'], 'function': spec.get('function'), 'decision': 'KEEP',
            'membership_instruction_count': len(pcs), 'load_pcs': [hex(p) for p in sorted(loads)],
            'branch_pcs': [hex(p) for p in branches], 'slice_states': slice_count,
            'unresolved': [{'pc': hex(p), 'reason': reason} for p, reason in sorted(gaps)],
            'selection_semantics': 'supported_may_reaching_loads_of_conditional_exits',
            'semantic_classification': 'NOT_ESTABLISHED_BY_SELECTION', 'map_generation_allowed': False})
    return {'schema_version': 1, 'binary_sha256': request.get('binary_sha256'),
        'status': 'DIAGNOSTIC_SELECTION_ONLY', 'loops': rows, 'map_generation_allowed': False}


def selection_table(selection, key):
    if key not in ('load_pcs', 'branch_pcs'): raise ValueError('unknown probe selection table')
    return ''.join(f'{pc}\t{row["probe_id"]}\n' for row in selection['loops'] for pc in row[key])
