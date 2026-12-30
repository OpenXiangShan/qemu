"""Static CFG evidence for computation-loop header PCs in a final RISC-V ELF.

This is conservative intraprocedural natural-loop analysis, not PinPlay DCFG.
Unresolved indirect jumps reject the whole function; calls are assumed to return.
"""
import argparse
from bisect import bisect_left
import hashlib
import json
from pathlib import Path
import shutil
import sys

PIPELINE = Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch/looppoint-experiments/20261118-splash2-riscv-test')


def natural_loops(graph, entry):
    reachable, stack = set(), [entry]
    while stack:
        node = stack.pop()
        if node in reachable:
            continue
        reachable.add(node)
        stack.extend(graph[node] - reachable)
    nodes = sorted(reachable)
    bits = {node: 1 << index for index, node in enumerate(nodes)}
    all_bits = (1 << len(nodes)) - 1
    predecessors = {node: set() for node in nodes}
    for node in nodes:
        for successor in graph[node] & reachable:
            predecessors[successor].add(node)
    dom = {node: bits[entry] if node == entry else all_bits for node in nodes}
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if node == entry:
                continue
            common = all_bits
            for pred in predecessors[node]:
                common &= dom[pred]
            updated = common | bits[node]
            if dom[node] != updated:
                dom[node] = updated
                changed = True
    loops = []
    for latch in nodes:
        for header in sorted(graph[latch] & reachable):
            if not dom[latch] & bits[header]:
                continue
            body = {header, latch}
            pending = [] if header == latch else [latch]
            while pending:
                node = pending.pop()
                for pred in predecessors[node]:
                    if pred not in body:
                        body.add(pred)
                        pending.append(pred)
            loops.append({'header': header, 'latch': latch, 'nodes': sorted(body)})
    return sorted(loops, key=lambda item: (item['header'], item['latch']))


def instruction_successors(ins, pcs):
    """Return known intraprocedural successors; reject unresolved jump targets."""
    next_pc = ins.pc + ins.size
    fallthrough = {next_pc} & pcs
    op = ins.opcode
    if op & 3 == 3:
        opcode, rd, rs1 = op & 0x7f, (op >> 7) & 31, (op >> 15) & 31
        if opcode == 0x63:
            if ins.target is None:
                raise ValueError(f'unknown conditional target {ins.pc:#x}')
            return fallthrough | ({ins.target} & pcs)
        if opcode == 0x6f:
            if rd in (1, 5):
                return fallthrough  # call; do not connect into callee
            if ins.target is None:
                raise ValueError(f'unknown direct target {ins.pc:#x}')
            return {ins.target} & pcs  # direct tail call outside fn terminates
        if opcode == 0x67:
            if rd in (1, 5):
                return fallthrough
            if rd == 0 and rs1 in (1, 5) and op >> 20 == 0:
                return set()  # return
            raise ValueError(f'unresolved indirect jump {ins.pc:#x}')
    else:
        quadrant, funct = op & 3, (op >> 13) & 7
        if quadrant == 1 and funct in (5, 6, 7):
            if ins.target is None:
                raise ValueError(f'unknown compressed target {ins.pc:#x}')
            return ({ins.target} & pcs) | (fallthrough if funct in (6, 7) else set())
        if quadrant == 2 and funct == 4 and op & 0x7c == 0:
            rs1 = (op >> 7) & 31
            if op & 0x1000:
                return fallthrough if rs1 else set()  # c.jalr / c.ebreak
            if rs1 in (1, 5):
                return set()
            raise ValueError(f'unresolved compressed indirect jump {ins.pc:#x}')
    return fallthrough


def function_loops(instructions):
    pcs = {ins.pc for ins in instructions}
    successors = {ins.pc: instruction_successors(ins, pcs) for ins in instructions}
    leaders = {instructions[0].pc}
    for ins in instructions:
        succ = successors[ins.pc]
        if succ != {ins.pc + ins.size}:
            leaders.update(succ)
            if ins.pc + ins.size in pcs:
                leaders.add(ins.pc + ins.size)
    blocks, owners = {}, {}
    for ins in instructions:
        if ins.pc in leaders:
            leader = ins.pc
            blocks[leader] = []
        blocks[leader].append(ins)
        owners[ins.pc] = leader
    graph = {leader: {owners[pc] for pc in successors[body[-1].pc]}
             for leader, body in blocks.items()}
    result = []
    for loop in natural_loops(graph, instructions[0].pc):
        body = [ins for block in loop['nodes'] for ins in blocks[block]]
        latch = blocks[loop['latch']][-1]
        result.append({**loop, 'branch_pc': latch.pc, 'body': body})
    return result


def make_maps(source, output):
    sys.path.insert(0, str(PIPELINE))
    from splash2_pipeline import parse_nm_symbols, parse_objdump, in_ranges
    summary = json.loads((source / 'map-summary.json').read_text())
    binary = Path(summary['binary'])
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    if digest != summary['binary_sha256']:
        raise ValueError('ELF SHA256 differs from source maps')
    instructions = parse_objdump((source / 'disassembly.txt').read_text())
    symbols = parse_nm_symbols((source / 'symbols.nm').read_text())
    exclusions = [tuple(int(x, 16) for x in line.split()[:2])
                  for line in (source / 'sync-ranges.tsv').read_text().splitlines() if line.strip()]
    code_end = symbols['__parsec_roi_begin'][0]
    functions = {}
    for name, bounds in symbols.items():
        if bounds[1] <= code_end:
            functions.setdefault(bounds, name)
    addresses = [ins.pc for ins in instructions]
    evidence, rejected = [], []
    for (begin, end), name in sorted(functions.items()):
        if in_ranges(begin, exclusions):
            continue
        body = instructions[bisect_left(addresses, begin):bisect_left(addresses, end)]
        if not body:
            continue
        try:
            loops = function_loops(body)
        except ValueError as exc:
            rejected.append({'function': name, 'reason': str(exc)})
            continue
        for loop in loops:
            useful = [ins for ins in loop['body'] if not in_ranges(ins.pc, exclusions)]
            has_load = any(ins.mnemonic.startswith(('flw', 'fld')) or
                           ins.mnemonic in {'lb','lbu','lh','lhu','lw','lwu','ld'}
                           for ins in useful)
            has_compute = any(ins.mnemonic.startswith(('fadd','fsub','fmul','fdiv','fmadd','fmsub',
                               'fnmadd','fnmsub','add','sub','mul','div','rem','sll','srl','sra',
                               'and','or','xor','c.add','c.sub')) for ins in useful)
            if (not has_load or not has_compute or in_ranges(loop['header'], exclusions) or
                    in_ranges(loop['branch_pc'], exclusions)):
                continue
            evidence.append({'function':name, 'header_pc':hex(loop['header']),
                             'branch_pc':hex(loop['branch_pc']),
                             'function_begin':hex(begin), 'function_end':hex(end),
                             'dominates_latch':True,
                             'body_blocks':[hex(x) for x in loop['nodes']],
                             'body_instruction_count':len(loop['body']),
                             'has_load':has_load,'has_compute':has_compute})
    if not evidence:
        raise ValueError('no confirmed compute loop headers')
    output.mkdir(parents=True, exist_ok=False)
    for name in ('static-blocks.tsv','sync-ranges.tsv','symbols.nm','disassembly.txt'):
        shutil.copyfile(source/name, output/name)
    headers = sorted({int(row['header_pc'],16) for row in evidence})
    (output/'loop-headers.txt').write_text(''.join(f'{pc:#x}\n' for pc in headers))
    # Map evidence retains backedges for verification only, never target generation.
    summary.update(boundary_mode='loop-header', loop_header_count=len(headers),
                   loop_headers=evidence, rejected_functions=rejected,
                   loop_header_policy='static intraprocedural natural-loop header dominates latch; application functions before ROI hook; body contains unexcluded load+compute; unresolved indirect jumps reject function',
                   source_map=str(source.resolve()),
                   source_map_sha256=hashlib.sha256((source/'map-summary.json').read_bytes()).hexdigest())
    (output/'map-summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=make_maps(args.source.resolve(),args.output.resolve())
    print(json.dumps({k:result[k] for k in ('binary_sha256','loop_header_count','rejected_functions')},indent=2))
