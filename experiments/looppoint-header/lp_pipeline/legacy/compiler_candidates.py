#!/usr/bin/env python3
"""Bind compiler-API polling semantics to final ELF SCFG instruction bodies."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import subprocess
import re
from lp_pipeline.legacy.compiler_ir import sha,dump
from lp_pipeline.graphs.dcfg import analyze_dcfg
from lp_pipeline.validation.candidates import pure_poll_bodies
from lp_pipeline.graphs.elf import parse_disassembly as _parse_disassembly, CONDITIONAL_BRANCHES


def compiler_predicate(loop):
    loads={x['result'] for x in loop['loads']};predicates=[]
    for p in loop['predicates']:
        a,b=p['lhs'],p['rhs'];comparison=p['comparison']
        repeated=lambda x:x.get('expression') in loads and x.get('defined_in_loop') is True
        if repeated(a) and not repeated(b):target=b
        elif repeated(b) and not repeated(a):target=a
        else:return None
        yes,no=p['true_stays_in_loop'],p['false_stays_in_loop']
        # Both successors may remain inside a multi-block AND polling cycle.
        # The non-load branch is resolved below only for the supported zero conjunction.
        if yes==no:return None
        continuing=comparison if yes else {'eq_expr':'ne_expr','ne_expr':'eq_expr'}.get(comparison)
        if continuing not in {'eq_expr','ne_expr'}:return None
        if target['kind']=='constant':
            try:value=int(target['value'])
            except ValueError:return None
            predicates.append({'continue_comparison':continuing,'target_kind':'constant','target_value':value})
        elif target['kind']=='ssa' and target.get('defined_in_loop') is False and target.get('definition_kind')=='load':
            predicates.append({'continue_comparison':continuing,'target_kind':'loop_invariant','target_definition':target['definition']})
        else:return None
    if len(predicates)==1:return predicates[0]
    if predicates and all(p=={'continue_comparison':'eq_expr','target_kind':'constant','target_value':0} for p in predicates):
        return {'continue_comparison':'eq_expr','target_kind':'constant','target_value':0,'combine':'all'}
    return None


def load_ir(manifest_path,binary_hash):
    manifest=json.loads(Path(manifest_path).read_text())
    if manifest.get('status')!='COMPILER_IR_OBJECT_EQUIVALENCE_PASS' or manifest['binary_sha256']!=binary_hash:
        raise ValueError('compiler IR/ELF identity not admitted')
    if sha(manifest['plugin'])!=manifest['plugin_sha256']:raise ValueError('compiler plugin changed')
    if sha(manifest['original_build_manifest'])!=manifest['original_build_manifest_sha256']:
        raise ValueError('original compiler build evidence changed')
    records=[]
    for artifact in manifest['artifacts']:
        if not artifact.get('executable_data_relocations_symbols_equal'):raise ValueError('compiler objects differ')
        for key,path in [('sha256','ir'),('source_sha256','source'),('original_object_sha256','original_object'),('recompiled_object_sha256','recompiled_object')]:
            if sha(artifact[path])!=artifact[key]:raise ValueError('compiler evidence changed: '+artifact[path])
        cwd=Path(artifact['source']).parent
        for index,line in enumerate(Path(artifact['ir']).read_text().splitlines()):
            row=json.loads(line)
            if not row.get('candidate'):continue
            predicate=compiler_predicate(row)
            if not predicate:continue
            locations=set()
            for stmt in row['loads']+row['predicates']:
                loc=stmt['location'];file=Path(loc['file'])
                if not file.is_absolute():file=cwd/file
                locations.add((str(file.resolve()),loc['line']))
            row.update(artifact=artifact['ir'],artifact_sha256=artifact['sha256'],record_index=index,
                       normalized_predicate=predicate,exact_locations=locations)
            records.append(row)
    return records


def discover_compiler(manifest_path,scfg_path,disassembly_path):
    scfg=json.loads(Path(scfg_path).read_text());binary=scfg['binary']
    if sha(binary)!=scfg['binary_sha256']:raise ValueError('final ELF changed')
    text=Path(disassembly_path).read_text()
    if sha(disassembly_path)!=scfg['disassembly_sha256']:raise ValueError('SCFG disassembly changed')
    records=load_ir(manifest_path,scfg['binary_sha256'])
    graph=analyze_dcfg(scfg,{'binary_sha256':scfg['binary_sha256'],'complete':True,'edge_coverage':'all_control_flow','edges':[]})
    headers=[{'pc':x['header'],'evidence':{'function':next(n['function_name'] for n in scfg['nodes'] if n['id']==x['header']),
        'dominates_latch':True,'backedge_sources':[next(n['terminator_pc'] for n in scfg['nodes'] if n['id']==b) for b in x['latches']]}} for x in graph['loops'] if x.get('structure_status')=='DIRECT_SCFG']
    machine=pure_poll_bodies(text,headers);instructions={hex(x['pc']):x for x in _parse_disassembly(text)}
    pcs=sorted({pc for c in machine for pc in c['instruction_pcs']},key=lambda s:int(s,16));locations={}
    for offset in range(0,len(pcs),500):
        chunk=pcs[offset:offset+500]
        output=subprocess.check_output(['riscv64-linux-gnu-addr2line','-e',binary,*chunk],text=True).splitlines()
        for pc,line in zip(chunk,output):
            m=re.match(r'(.+):(\d+)',line)
            if m:locations[pc]=(str(Path(m[1]).resolve()),int(m[2]))
    candidates=[];rejected=[]
    for c in machine:
        locs={locations.get(pc) for pc in c['instruction_pcs']};locs.discard(None)
        matches=[r for r in records if r['function']==c['function'] and locs and locs<=r['exact_locations']]
        if len(matches)!=1:
            rejected.append({'header':c['header_pc'],'reason':'ambiguous_or_missing_exact_compiler_loop','matches':len(matches)});continue
        ir=matches[0];p=ir['normalized_predicate']
        if len(ir['loads'])!=len(c['loads']):
            rejected.append({'header':c['header_pc'],'reason':'compiler_machine_load_count_mismatch'});continue
        branches=[instructions[x] for x in c['instruction_pcs'] if instructions[x]['mnemonic'] in CONDITIONAL_BRANCHES]
        if len(branches)!=len(c['loads']):continue
        tests=[]
        for branch in branches:
            op=branch['mnemonic'];args=[a.strip() for a in branch['operands'].split('#')[0].split(',')]
            if op in {'beqz','bnez','c.beqz','c.bnez'}:left,right=args[0],'zero';eq=op in {'beqz','c.beqz'}
            elif op in {'beq','bne'}:left,right=args[:2];eq=op=='beq'
            else:break
            matching=[l for l in c['loads'] if l['destination'] in {left,right}]
            if len(matching)!=1:break
            load=matching[0];dest=load['destination'];target_register=right if left==dest else left
            continues_to_target=hex(branch['target_pc']) in set(c['instruction_pcs'])
            continuing_eq=eq if continues_to_target else not eq
            if continuing_eq!=(p['continue_comparison']=='eq_expr'):break
            if target_register in {'zero','x0'} and (p['target_kind']!='constant' or p['target_value']!=0):break
            tests.append({**p,'branch_pc':hex(branch['pc']),'load_pc':load['pc'],
                'load_register':dest,'target_register':target_register,
                'exit_pc':hex(branch['pc']+branch['size']) if continues_to_target else hex(branch['target_pc'])})
        if len(tests)!=len(branches) or len({t['load_pc'] for t in tests})!=len(c['loads']):
            rejected.append({'header':c['header_pc'],'reason':'compiler_machine_predicate_conflict'});continue
        runtime_predicate=tests[0] if len(tests)==1 else {'combine':'all','tests':tests}
        compiler_evidence={'producer':'gcc_gimple_api','manifest':str(Path(manifest_path).resolve()),'manifest_sha256':sha(manifest_path),
            'artifact':ir['artifact'],'artifact_sha256':ir['artifact_sha256'],'record_index':ir['record_index'],
            'header_bb':ir['header_bb'],'exact_dwarf_locations':[{'file':f,'line':n} for f,n in sorted(locs)],'predicate':p}
        candidates.append({**c,'compiler_evidence':compiler_evidence,'runtime_predicate':runtime_predicate,
            'source_evidence':[],'status':'COMPILER_POLL_CANDIDATE','decision':'KEEP','source_syntax_parser_used':False})
    return {'schema_version':2,'binary_sha256':scfg['binary_sha256'],'candidate_backend':'gcc_gimple_api',
        'compiler_ir_manifest':str(Path(manifest_path).resolve()),'compiler_ir_manifest_sha256':sha(manifest_path),
        'status':'CANDIDATES_FOUND' if candidates else 'NO_SUPPORTED_CANDIDATE','candidates':candidates,'rejected':rejected,
        'source_syntax_parser_used':False,'AI_input_used':False,'automatic_filter_map_changed':False,
        'limitation':'Exact compiler/ELF invariant-address equality polling subset; unsupported and ambiguous loops KEEP.'}


def main():
    p=argparse.ArgumentParser();p.add_argument('--compiler-ir-manifest',type=Path,required=True);p.add_argument('--scfg',type=Path,required=True)
    p.add_argument('--disassembly',type=Path,required=True);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    d=discover_compiler(a.compiler_ir_manifest,a.scfg,a.disassembly);dump(a.output,d)
    print(json.dumps({'candidates':len(d['candidates']),'rejected':len(d['rejected']),'functions':[(x['function'],x['header_pc']) for x in d['candidates']]}))
if __name__=='__main__':main()
