#!/usr/bin/env python3
"""Export final-RISC-V-ELF Static Control Flow Graph (SCFG).

Branches are decoded from instruction encodings, never symbol-address comments.
Calls, tail calls, returns and unresolved transfers retain explicit provenance.
"""
from bisect import bisect_right
import hashlib
import json
from pathlib import Path
import re
import subprocess
from lp_pipeline.graphs.elf import parse_disassembly as _parse_disassembly, LABEL, control


def build_scfg(disassembly,binary_sha256):
    if not re.fullmatch('[0-9a-f]{64}',binary_sha256):raise ValueError('invalid ELF hash')
    instructions=_parse_disassembly(disassembly)
    if not instructions:raise ValueError('no executable instructions')
    labels={int(m.group(1),16):m.group(2) for line in disassembly.splitlines() if (m:=LABEL.match(line))}
    starts=sorted(labels);functions={}
    for ins in instructions:
        i=bisect_right(starts,ins['pc'])-1
        if i<0:raise ValueError('instruction without function label')
        functions.setdefault(starts[i],[]).append(ins)
    nodes=[];edges=[];transfers=[];unresolved=[];entries={}
    for entry,rows in sorted(functions.items()):
        fn=hex(entry);entries[fn]=hex(rows[0]['pc']);by_pc={x['pc']:x for x in rows}
        leaders={rows[0]['pc']};controls={};previous=None
        for ins in rows:
            kind,target=control(ins,previous);previous=ins;controls[ins['pc']]=(kind,target)
            nxt=ins['pc']+ins['size']
            if kind!='linear' and nxt in by_pc:leaders.add(nxt)
            if kind in {'branch','jump','indirect'} and target in by_pc:leaders.add(target)
        blocks=[];current=[]
        for ins in rows:
            if current and (ins['pc'] in leaders or current[-1]['pc']+current[-1]['size']!=ins['pc']):blocks.append(current);current=[]
            current.append(ins)
        if current:blocks.append(current)
        pc_to_block={ins['pc']:hex(block[0]['pc']) for block in blocks for ins in block}
        for block in blocks:
            begin=block[0]['pc'];last=block[-1];kind,target=controls[last['pc']];nxt=last['pc']+last['size'];src=hex(begin)
            nodes.append({'id':src,'begin':src,'end':hex(nxt),'function':fn,'function_name':labels[entry],
                'instruction_pcs':[hex(x['pc']) for x in block],'terminator_pc':hex(last['pc']),'terminator_kind':kind})
            def add(dst,edgekind):
                if dst in pc_to_block:edges.append({'src':src,'dst':pc_to_block[dst],'kind':edgekind})
                else:unresolved.append({'pc':hex(last['pc']),'function':fn,'kind':'target_not_an_instruction','target':hex(dst) if dst is not None else None})
            if kind=='linear':
                if nxt in by_pc:add(nxt,'fallthrough')
            elif kind=='branch':
                add(target,'branch')
                if nxt in by_pc:add(nxt,'fallthrough')
            elif kind in {'jump','indirect'}:
                if target in by_pc:add(target,'flow' if kind=='jump' else 'indirect_flow')
                elif target is not None:transfers.append({'pc':hex(last['pc']),'kind':'tail_call','target_pc':hex(target),'function':fn})
                else:unresolved.append({'pc':hex(last['pc']),'function':fn,'kind':'indirect_target_unknown'})
            elif kind=='call':
                if nxt in by_pc:add(nxt,'call_return')
                transfers.append({'pc':hex(last['pc']),'kind':'call','target_pc':hex(target) if target is not None else None,'function':fn})
            elif kind=='system':
                if nxt in by_pc:add(nxt,'call_return')
                transfers.append({'pc':hex(last['pc']),'kind':'system','function':fn})
            else:transfers.append({'pc':hex(last['pc']),'kind':kind,'function':fn})
    return {'schema_version':1,'graph_kind':'SCFG','binary_sha256':binary_sha256,'entries':entries,
            'nodes':nodes,'edges':edges,'transfers':transfers,'unresolved':unresolved,
            'coverage':'final ELF direct transfers; indirect targets explicitly unresolved'}


def export(binary,output,disassembly=None):
    binary=Path(binary);output=Path(output);output.mkdir(parents=True,exist_ok=False)
    text=Path(disassembly).read_text() if disassembly else subprocess.check_output(['riscv64-linux-gnu-objdump','-d',str(binary)],text=True)
    scfg=build_scfg(text,hashlib.sha256(binary.read_bytes()).hexdigest());scfg['binary']=str(binary.resolve())
    scfg['disassembly_sha256']=hashlib.sha256(text.encode()).hexdigest()
    (output/'scfg.json').write_text(json.dumps(scfg,indent=2)+'\n')
    (output/'blocks.tsv').write_text(''.join(f"{n['begin']}\t{n['end']}\t{n['function']}\n" for n in scfg['nodes']))
    (output/'instructions.tsv').write_text(''.join(f"{pc}\t{n['id']}\n" for n in scfg['nodes'] for pc in n['instruction_pcs']))
    return scfg
