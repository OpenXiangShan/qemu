"""Small explicit KEEP proofs; no general useful-computation oracle.

Only straight-line leaf loops whose value reaches an immediate integer return
are supported. Pointer traversal additionally needs distinct runtime addresses.
All other patterns stay UNKNOWN/KEEP; stores/atomics alone are never proofs.
"""
import re
from lp_pipeline.graphs.elf import parse_disassembly as _parse_disassembly, CONDITIONAL_BRANCHES

LOADS={'ld','lw','lwu','lh','lhu','lb','lbu'}
INTEGER_OPS={'add','addw','sub','subw','mul','mulw','xor','or','and'}
IMMEDIATE_OPS={'addi','addiw'}


def progress_evidence(disassembly,instruction_pcs,*,dynamic_load_addresses=None,integer_return=False):
    supported={int(pc,16) for pc in instruction_pcs};all_rows=_parse_disassembly(disassembly) if isinstance(disassembly,str) else disassembly
    body=[x for x in all_rows if x['pc'] in supported];features=[]
    result={'type':'UNKNOWN','decision':'KEEP','features':features,'rule':'unsupported_progress_keep_v1'}
    if len(body)!=len(supported) or not body:return result
    branches=[x for x in body if x['mnemonic'] in CONDITIONAL_BRANCHES]
    if len(branches)!=1 or branches[0]['pc']!=max(supported) or branches[0]['target_pc']!=min(supported):return result
    if any(x['mnemonic'] not in LOADS|INTEGER_OPS|IMMEDIATE_OPS|CONDITIONAL_BRANCHES|{'nop'} for x in body):return result
    # Interior control flow, skipped instructions and unmodelled side effects
    # are not supported by this small proof.
    ordered=sorted(body,key=lambda x:x['pc'])
    if any(a['pc']+a['size']!=b['pc'] for a,b in zip(ordered,ordered[1:])):return result
    next_pc=ordered[-1]['pc']+ordered[-1]['size'];after=next((x for x in all_rows if x['pc']==next_pc),None)
    if not integer_return or after is None or after['mnemonic']!='ret':return result
    definitions={};operands={}
    for ins in body:
        if ins['mnemonic'] in CONDITIONAL_BRANCHES or ins['mnemonic']=='nop':continue
        fields=[s.strip() for s in ins['operands'].split('#',1)[0].split(',')]
        definitions.setdefault(fields[0],[]).append(ins);operands[ins['pc']]=fields
    branch_registers={s.strip() for s in branches[0]['operands'].split(',')[:-1]}
    for ins in body:
        fields=operands.get(ins['pc'],[])
        if ins['mnemonic'] in INTEGER_OPS and len(fields)==3 and fields[0]=='a0' and fields[1]=='a0' and fields[2] not in {'a0','zero','x0'}:
            if len(definitions.get('a0',[]))==1 and fields[2] not in definitions and 'a0' not in branch_registers:
                features.append('live_return_accumulator')
        if ins['mnemonic'] in LOADS and len(fields)==2:
            address=re.fullmatch(r'-?\d+\((\w+)\)',fields[1])
            if address and fields[0]==address.group(1)=='a0' and len(definitions.get('a0',[]))==1:
                addresses=(dynamic_load_addresses or {}).get(hex(ins['pc']),[])
                if len(addresses)>=2 and len(set(addresses))>=2:features.append('pointer_traversal')
    if features:result.update(type='COMPUTE',rule='supported_leaf_live_integer_result_v1',
         evidence={'integer_return_contract':True,'immediate_return_pc':hex(next_pc),'actual_iteration_body_pcs':sorted(instruction_pcs)})
    return result


def retry_evidence(disassembly,instruction_pcs):
    supported={int(pc,16) for pc in instruction_pcs}
    rows=_parse_disassembly(disassembly) if isinstance(disassembly,str) else disassembly
    body=[x for x in rows if x['pc'] in supported]
    result={'type':'UNKNOWN','decision':'KEEP','rule':'no_supported_retry_pattern'}
    loads=[x for x in body if x['mnemonic'].startswith('lr.')]
    stores=[x for x in body if x['mnemonic'].startswith('sc.')]
    if len(loads)!=1 or len(stores)!=1:return result
    load_fields=[x.strip() for x in loads[0]['operands'].split(',')]
    fields=[x.strip() for x in stores[0]['operands'].split(',')]
    if len(load_fields)!=2 or len(fields)!=3 or load_fields[1]!=fields[2]:return result
    for branch in body:
        if branch['mnemonic'] in {'bnez','c.bnez'}:
            tested=branch['operands'].split(',')[0].strip()
            if tested==fields[0] and branch['target_pc']==min(supported):
                return {'type':'RETRY','decision':'KEEP','rule':'lr_sc_failure_backedge_v1',
                        'reason':'SC failure status controls retry; lock vs numeric-update semantics unresolved',
                        'lr_pc':hex(loads[0]['pc']),'sc_pc':hex(stores[0]['pc']),'backedge_pc':hex(branch['pc'])}
    return result


def integer_return_contracts(optimized_text):
    """Read supported scalar integer result contracts from same-build GCC IR."""
    result=set()
    for part in re.split(r'(?=^;; Function )',optimized_text,flags=re.M):
        match=re.match(r';; Function ([^ (]+)',part)
        if not match:continue
        fn=match.group(1)
        signature=re.search(r'(?m)^(?:unsigned |signed |long |short )*(?:int|char|long|short|_Bool|unsigned|signed)\s+'+re.escape(fn)+r'\s*\(',part)
        if signature and re.search(r'\breturn\s+[A-Za-z_]\w*\s*;',part):result.add(fn)
    return result
