"""Locate final unlock return PCs of expanded SPLASH-2 all-worker barriers.

Evidence uses the generated C actually named by DWARF, not original .C line
numbers, because m4 expansion changes their layout. No guest code is modified.
"""
import json
import re
import subprocess
from pathlib import Path
from lp_pipeline.files import sha


def audit(binary, source_root, output):
    binary, source_root, output = map(Path, (binary, source_root, output))
    output.mkdir(parents=True, exist_ok=True)
    source_by_name = {}
    barrier_lines = {}
    blocks = []
    for source in sorted(source_root.glob('build/rv64/profiling/obj/*.c')):
        text = source.read_text(errors='replace')
        logical = []
        logical_line = 1
        for physical_line in text.splitlines():
            directive = re.match(r'\s*#(?:line)?\s+(\d+)', physical_line)
            logical.append(logical_line)
            if directive:
                logical_line = int(directive.group(1))
            else:
                logical_line += 1
        # Each expansion has a captured cycle, counter increment, broadcast,
        # and a final unlock. Restrict to those full barrier expansions.
        pattern = re.compile(r'Cycle\s*=\s*\(([^\n]+)\)\.cycle;(?P<body>.*?)'
                             r'pthread_mutex_unlock\(&\((?P<object>[^\n]+)\)\.mutex\);', re.S)
        source_by_name[source.name] = source
        for match in pattern.finditer(text):
            body = match.group('body')
            if ('pthread_cond_broadcast' not in body or 'pthread_cond_wait' not in body
                    or '.counter' not in body or '++' not in body):
                continue
            if match.group(1) != match.group('object'):
                continue
            unlock_offset = text.rfind('pthread_mutex_unlock', match.start(), match.end())
            line = text.count('\n', 0, unlock_offset) + 1
            record = {'source': str(source.resolve()), 'source_sha256': sha(source),
                      'object_expression': match.group('object'),
                      'unlock_line': line, 'expansion': match.group(0)}
            blocks.append(record)
            mapped_line = logical[line - 1]
            record['logical_unlock_line'] = mapped_line
            barrier_lines[(source.name, mapped_line)] = record
            if mapped_line != line:
                barrier_lines[(source.with_suffix('.C').name, mapped_line)] = record
    raw = subprocess.check_output(['riscv64-linux-gnu-objdump', '-dl', str(binary)], text=True)
    (output/'barrier-disassembly.txt').write_text(raw)
    line_info = None
    records = []
    location = re.compile(r'^(.+\.[cC]):(\d+)(?:\s|$)')
    instruction = re.compile(r'^\s*([0-9a-f]+):\s+([0-9a-f]+)\s+(.+)$')
    for line in raw.splitlines():
        loc = location.match(line)
        if loc:
            line_info = (Path(loc.group(1)).name, int(loc.group(2)))
        ins = instruction.match(line)
        if not ins or line_info not in barrier_lines:
            continue
        asm = ins.group(3)
        if not re.search(r'\bjal\b.*<[^>]*pthread_mutex_unlock', asm):
            continue
        pc = int(ins.group(1), 16)
        return_pc = pc + len(ins.group(2))//2
        records.append({**barrier_lines[line_info], 'call_pc':hex(pc),
                        'return_pc':hex(return_pc), 'assembly':line.strip(),
                        'qualification':'expanded barrier has cycle/counter/cond-wait/broadcast/final unlock; '
                                        'global candidate emitted only after all harts observe matching return generation'})
    unique = {r['return_pc']:r for r in records}
    (output/'barrier-markers.txt').write_text(''.join(k+'\n' for k in sorted(unique,key=lambda x:int(x,16))))
    report={'binary':str(binary.resolve()),'binary_sha256':sha(binary),
            'status':'MAPPED_BARRIER_RETURN_SITES' if unique else 'BARRIER_NOT_PROVEN',
            'source_expansion_count':len(blocks),'marker_count':len(unique),
            'markers':list(unique.values()),
            'limitation':'return-arrival generation is a passive observation, not an inserted synchronization; '
                         'no task or performance equivalence is claimed'}
    (output/'barrier-audit.json').write_text(json.dumps(report,indent=2)+'\n')
    return report
