"""RISC-V objdump parsing/transfer decoding, independent of CFG/maps/semantics.

This preserves the existing input record and target parsing conventions. In
particular, direct target addresses come from objdump operands, and annotation
addresses on ordinary loads/stores never turn them into control-flow edges.
"""
import re


DIRECTIVE = re.compile(r'^\s*([0-9a-fA-F]+):\s+((?:[0-9a-fA-F]{4,8}))\s+(.+?)\s*$')
LABEL = re.compile(r'^\s*([0-9a-fA-F]+)\s+<([^>]+)>:\s*$')
TARGET = re.compile(r'\b([0-9a-fA-F]+)\s+<([^>]+)>')
CONDITIONAL_BRANCHES = {
    'beq', 'bne', 'blt', 'bge', 'bltu', 'bgeu', 'c.beqz', 'c.bnez',
    'beqz', 'bnez', 'bltz', 'bgez', 'blez', 'bgtz',
}


def parse_disassembly(text):
    instructions = []
    current_function = None
    for line in text.splitlines():
        label = LABEL.match(line)
        if label:
            current_function = label.group(2).split('+', 1)[0]
            continue
        match = DIRECTIVE.match(line)
        if not match:
            continue
        encoding = match.group(2)
        fields = match.group(3).split(None, 1)
        if not fields:
            continue
        operands = fields[1] if len(fields) > 1 else ''
        target = TARGET.search(operands)
        instructions.append({
            'pc': int(match.group(1), 16), 'size': len(encoding) // 2,
            'opcode': int(encoding, 16), 'mnemonic': fields[0].lower(),
            'operands': operands,
            'target_pc': int(target.group(1), 16) if target else None,
            'target_name': target.group(2).split('+', 1)[0] if target else None,
            'function': current_function, 'source_line': line.rstrip(),
        })
    return instructions


def control(ins, previous=None):
    """Classify a transfer and optionally resolve an adjacent AUIPC/JALR pair."""
    op, size = ins['opcode'], ins['size']
    target, kind = ins['target_pc'], 'linear'
    if size == 4:
        opcode, rd, rs1 = op & 0x7f, (op >> 7) & 31, (op >> 15) & 31
        if opcode == 0x63:
            kind = 'branch'
        elif opcode == 0x6f:
            kind = 'call' if rd in (1, 5) else 'jump'
        elif opcode == 0x67:
            imm = op >> 20
            imm = imm - 4096 if imm & 2048 else imm
            if rd == 0 and rs1 in (1, 5) and imm == 0:
                kind, target = 'return', None
            else:
                kind = 'call' if rd in (1, 5) else 'indirect'
                if (previous and previous['pc'] + previous['size'] == ins['pc']
                        and previous['opcode'] & 0x7f == 0x17
                        and (previous['opcode'] >> 7) & 31 == rs1):
                    high = previous['opcode'] & 0xfffff000
                    high = high - (1 << 32) if high & (1 << 31) else high
                    target = (previous['pc'] + high + imm) & ~1
        elif op == 0x73:
            kind, target = 'system', None
        elif op == 0x00100073:
            kind, target = 'trap', None
    elif size == 2:
        quadrant, funct = op & 3, (op >> 13) & 7
        if quadrant == 1 and funct == 5:
            kind = 'jump'
        elif quadrant == 1 and funct in (6, 7):
            kind = 'branch'
        elif quadrant == 2 and funct == 4 and op & 0x7c == 0:
            rs1 = (op >> 7) & 31
            if op & 0x1000:
                kind, target = ('call' if rs1 else 'trap'), None
            else:
                kind, target = ('return' if rs1 in (1, 5) else 'indirect'), None
    return kind, target


def mark_successors(ins, pcs):
    """Conservative instruction graph policy retained for static mark admission.

    Unlike SCFG export, any unresolvable direct/indirect jump rejects this
    function's marks. Keep legacy system/32-bit trap fallthrough behavior and
    do not resolve AUIPC pairs here: this refactor must not admit new marks.
    """
    kind, target = control(ins)
    fallthrough = {ins['pc'] + ins['size']} & pcs
    if kind == 'branch':
        if target is None:
            raise ValueError('unresolved branch target')
        return fallthrough | ({target} & pcs)
    if kind == 'jump':
        if target is None:
            raise ValueError('unresolved jump target')
        return {target} & pcs
    if kind == 'indirect':
        raise ValueError('unresolved indirect jump')
    if kind == 'return' or (kind == 'trap' and ins['size'] == 2):
        return set()
    return fallthrough

def instruction_tables(text, binary_hash):
    rows=parse_disassembly(text)
    if not rows:raise ValueError('no executable instructions')
    functions=[];nodes=[]
    for ins in rows:
        pc=ins['pc'];end=pc+ins['size']
        if not functions or functions[-1][3]!=ins['function']:
            functions.append([pc,end,pc,ins['function']])
        else:functions[-1][1]=end
        nodes.append({'id':hex(pc),'begin':hex(pc),'end':hex(end),
            'function':hex(functions[-1][2]),'instruction_pcs':[hex(pc)],'terminator_pc':hex(pc)})
    return (''.join(f'{a:#x}\t{b:#x}\t{fn:#x}\n' for a,b,fn,_ in functions),
            {'binary_sha256':binary_hash,'nodes':nodes})

def verify_capture_code(capture,text):
    instructions={hex(i['pc']):i for i in parse_disassembly(text)}
    for node in capture['nodes']:
        ins=instructions.get(node['id'])
        if ins is None or node.get('size')!=ins['size'] or int(node.get('opcode','-1'),16)!=ins['opcode']:
            raise ValueError('executed bytes differ from final ELF at '+node['id'])
