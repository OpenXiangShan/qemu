#!/usr/bin/env python3
"""Source-operation lowering and same-build compiler/final-ELF evidence.

Only the reviewed SPLASH-2 mutex/condvar barrier expansion is lowered. Other
blocks remain unchanged. This intentionally creates a new binary contract.
"""
import hashlib
import json
import re
from pathlib import Path


def _block_end(text, start):
    depth = 0
    state = 'code'
    i = start
    while i < len(text):
        c = text[i]
        n = text[i:i+2]
        if state == 'line':
            if c == '\n': state = 'code'
        elif state == 'comment':
            if n == '*/': state = 'code'; i += 1
        elif state in {'"', "'"}:
            if c == '\\': i += 1
            elif c == state: state = 'code'
        elif n == '//': state = 'line'; i += 1
        elif n == '/*': state = 'comment'; i += 1
        elif c in {'"', "'"}: state = c
        elif c == '{': depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0: return i + 1
        i += 1
    raise ValueError('unbalanced source operation')


def _contract_tokens(text):
    text = re.sub(r'/\*.*?\*/|//[^\n]*', '', text, flags=re.S)
    text = re.sub(r'"(?:\\.|[^"\\])*"', '"STRING"', text)
    return re.sub(r'\s+', '', text)


BARRIER_CONTRACT = r'''{
 unsigned long Error, Cycle;
 int Cancel, Temp;
 Error = pthread_mutex_lock(mutex);
 if (Error != 0) { printf("STRING"); exit(-1); }
 Cycle = (*cycle);
 if (++(*counter) != participants) {
  pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &Cancel);
  while (Cycle == (*cycle)) {
   Error = pthread_cond_wait(cv, mutex);
   if (Error != 0) { break; }
  }
  pthread_setcancelstate(Cancel, &Temp);
 } else {
  (*cycle) = !(*cycle);
  (*counter) = 0;
  Error = pthread_cond_broadcast(cv);
 }
 pthread_mutex_unlock(mutex);
}'''


def lower_barriers(text, source_name):
    # Preserve byte offsets/physical line positions while removing m4's
    # interleaved #line directives from the parser input.
    text = re.sub(r'(?m)^[ \t]*#(?:line\s+)?\s*\d+[^\n]*$',
                  lambda m: ' ' * len(m.group(0)), text)
    pattern = re.compile(r'\{\s*unsigned\s+long\s+Error\s*,\s*Cycle\s*;\s*int\s+Cancel\s*,\s*Temp\s*;')
    replacements, definitions, sites = [], [], []
    for match in pattern.finditer(text):
        end = _block_end(text, match.start())
        body = text[match.start():end]
        obj = re.search(r'Error\s*=\s*pthread_mutex_lock\(&\(([^\n]+)\)\.mutex\);', body)
        count = re.search(r'if\s*\(\+\+\([^\n]+\)\.counter\s*!=\s*\(([^\n]+)\)\)\s*\{', body)
        if not obj or not count: continue
        object_expr, count_expr = obj.group(1), count.group(1)
        required = ['pthread_cond_wait', 'pthread_cond_broadcast', 'pthread_mutex_unlock',
                    'pthread_setcancelstate', 'PTHREAD_CANCEL_DISABLE']
        if not all(x in body for x in required): continue
        # Exact object substitutions protect against accidentally absorbing an
        # unrelated state machine that happens to use similar variable names.
        translated = body
        for old, new in [(f'&({object_expr}).mutex', 'mutex'),
                         (f'&({object_expr}).cv', 'cv'),
                         (f'({object_expr}).counter', '(*counter)'),
                         (f'({object_expr}).cycle', '(*cycle)')]:
            translated = translated.replace(old, new)
        translated = translated.replace(f'!= ({count_expr})', '!= participants')
        if '.mutex' in translated or '.cycle' in translated or '.counter' in translated:
            raise ValueError('barrier operation not completely lowered')
        if _contract_tokens(translated) != _contract_tokens(BARRIER_CONTRACT):
            raise ValueError('barrier body differs from reviewed software contract')
        uid = hashlib.sha256(f'{source_name}:{match.start()}:{body}'.encode()).hexdigest()[:16]
        name = '__lp_sync_barrier_' + uid
        definition = ('static __attribute__((noipa, used)) void ' + name +
                      '(pthread_mutex_t *mutex, pthread_cond_t *cv, unsigned long *counter, '
                      'unsigned long *cycle, unsigned long participants)\n' + translated)
        definitions.append(definition)
        call = (f'{name}(&({object_expr}).mutex, &({object_expr}).cv, '
                f'&({object_expr}).counter, &({object_expr}).cycle, ({count_expr}));')
        replacements.append((match.start(), end, call))
        sites.append({'operation_id': uid, 'kind': 'BARRIER', 'symbol': name,
                      'source': str(source_name), 'line': text.count('\n', 0, match.start())+1,
                      'object': object_expr, 'participants': count_expr,
                      'source_block_sha256': hashlib.sha256(body.encode()).hexdigest(),
                      'contract': 'splash2-mutex-condvar-generation-barrier-v1'})
    for start, end, replacement in reversed(replacements):
        text = text[:start] + replacement + text[end:]
    header = '#include <pthread.h>\n#include <stdio.h>\n#include <stdlib.h>\n' + '\n'.join(definitions) + '\n'
    return text, header, sites


def compiler_functions(text):
    return set(re.findall(r'^;; Function ([^\s(]+)', text, re.M))


def operation_ranges(symbols, compiler_symbols):
    rows = []
    for line in symbols.splitlines():
        fields = line.split()
        if len(fields) != 4 or not fields[3].startswith('__lp_sync_barrier_'): continue
        if fields[3] not in compiler_symbols:
            raise ValueError('source operation has no same-build compiler evidence')
        begin, size = int(fields[0],16), int(fields[1],16)
        if not size: raise ValueError('empty source operation')
        rows.append({'begin':hex(begin),'end':hex(begin+size),'symbol':fields[3],
                     'kind':'BARRIER','provenance':'source-contract+same-build-GCC+final-ELF'})
    return rows


def compiler_loop_records(text):
    rows=[]
    for part in re.split(r'(?=^;; Function )',text,flags=re.M):
        function=re.match(r';; Function ([^ (]+)',part)
        if not function: continue
        pattern=r';; Loop (\d+)\s*\n;;\s+header (\d+), latch (\d+)\s*\n;;\s+depth (\d+), outer (-?\d+)'
        for match in re.finditer(pattern,part):
            loop_id,header,latch,depth,parent=map(int,match.groups())
            if depth:
                rows.append({'function':function.group(1),'compiler_loop_id':loop_id,
                    'header_bb':header,'latch_bb':latch,'depth':depth,'parent':parent,
                    'phase':'GCC early GIMPLE CFG; final machine existence checked separately'})
    return rows
