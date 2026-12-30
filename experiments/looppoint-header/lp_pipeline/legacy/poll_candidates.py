"""Historical source-regex/IR candidate entry points, outside the current path."""
from pathlib import Path
import json
import re
import subprocess
from lp_pipeline.validation.candidates import pure_poll_bodies

def empty_wait_conditions(text):
    # Preserve original physical line numbers while discarding comments and
    # m4 directives. Function calls and side effects in predicates are rejected.
    clean=re.sub(r'/\*.*?\*/|//[^\n]*',lambda m:'\n'*m.group(0).count('\n'),text,flags=re.S)
    clean=re.sub(r'(?m)^[ \t]*#(?:line\s+)?\s*\d+[^\n]*$','',clean)
    rows=[]
    for match in re.finditer(r'\bwhile\s*\(',clean):
        start=match.end();depth=1;i=start
        while i<len(clean) and depth:
            if clean[i]=='(':depth+=1
            if clean[i]==')':depth-=1
            i+=1
        if depth:continue
        condition=clean[start:i-1].strip();tail=clean[i:]
        body=re.match(r'\s*(;|\{[\s;]*\})',tail)
        if not body:continue
        if re.search(r'\+\+|--|(?<![=!<>])=(?!=)',condition):continue
        if re.search(r'\b[A-Za-z_]\w*\s*\(',condition):continue
        if not re.search(r'\b[A-Za-z_]\w*',condition):continue
        rows.append({'condition':condition,'line_begin':clean.count('\n',0,match.start())+1,
                     'line_end':clean.count('\n',0,i+body.end())+1,
                     'body':'EMPTY','predicate_side_effects':'NONE_IN_SUPPORTED_SYNTAX'})
    return rows


def source_wait_records(directory):
    # m4-generated .c files can retain DWARF references to original .C files.
    # Join source locations by their exact resolved path, never by basename.
    return {str(p.resolve()):empty_wait_conditions(p.read_text())
            for p in sorted(Path(directory).iterdir())
            if p.is_file() and p.suffix in {'.c','.C'}}


def discover_legacy(root,workload):
    static=root/'static-v3'/workload;marks=json.loads((static/'static-mark-map.json').read_text())
    compiler=json.loads((root/'build-evidence'/workload/'compiler-loops.json').read_text())
    if compiler['binary_sha256']!=marks['binary_sha256']:raise ValueError('compiler/ELF identity mismatch')
    loops=pure_poll_bodies((static/'static-inputs/disassembly.txt').read_text(),[x for x in marks['candidates'] if x['type']=='LOOP_HEAD'])
    build=json.loads((root/'build-evidence'/workload/'manifest.json').read_text());binary=build['binary']
    counts={}
    sources=source_wait_records(root/'source'/workload/'build/rv64/profiling/obj')
    dynamic=root/'apply'/workload/'rep-000/profile/instruction-pcs.jsonl'
    if dynamic.exists():
        with dynamic.open() as stream:
            for l in stream:
                d=json.loads(l)
                if d.get('type')=='pc':counts[d['pc']]=d
    found=[]
    for loop in loops:
        text=subprocess.check_output(['riscv64-linux-gnu-addr2line','-e',binary,*loop['instruction_pcs']],text=True)
        matches=[]
        for location in text.splitlines():
            loc=re.match(r'(.+):(\d+)',location)
            if not loc:continue
            src=str(Path(loc.group(1)).resolve());line=int(loc.group(2))
            for condition in sources.get(src,[]):
                if condition['line_begin']<=line<=condition['line_end']:
                    record={'source':src,**condition}
                    if record not in matches:matches.append(record)
        if not matches:continue
        compiler_rows=[x for x in compiler['loops'] if x['function']==loop['function']]
        if not compiler_rows:continue
        observed=[counts.get(pc,{}) for pc in loop['instruction_pcs']]
        found.append({**loop,'source_evidence':matches,'compiler_function_loop_evidence':compiler_rows,
            'compiler_to_machine_exact_loop_identity':'NOT_PROVEN_BY_FUNCTION_JOIN',
            'dynamic_user_dispatches':sum(x.get('roi_privilege',{}).get('U',0) for x in observed),
            'currently_kept_dispatches':sum(x.get('roi_pc_kept',0) for x in observed),
            'status':'CUSTOM_POLL_WAIT_CANDIDATE','decision':'KEEP',
            'next_required_evidence':['runtime polling addresses','publication by another logical thread to matching address','predicate change and wait exit correlation']})
    return {'schema_version':1,'workload':workload,'binary_sha256':marks['binary_sha256'],
        'status':'CANDIDATES_FOUND' if found else 'NO_SUPPORTED_CANDIDATE',
        'candidates':found,'automatic_filter_map_changed':False,
        'limitation':'Conservative fixed-address empty polling subset; no arbitrary custom-spin completeness claim.'}


def discover(root,workload,*,compiler_ir_manifest=None,scfg_path=None,legacy_source_parser=False):
    if legacy_source_parser:
        return discover_legacy(root,workload)
    manifest=Path(compiler_ir_manifest) if compiler_ir_manifest else root/'compiler-ir'/workload/'manifest.json'
    scfg=Path(scfg_path) if scfg_path else root/'scfg'/workload/'scfg.json'
    if not manifest.is_file():
        raise FileNotFoundError('compiler IR evidence required; run compiler_ir.py and pass --compiler-ir-manifest (legacy syntax parser is explicit opt-in only)')
    from lp_pipeline.legacy.compiler_candidates import discover_compiler
    result=discover_compiler(manifest,scfg,root/'static-v3'/workload/'static-inputs/disassembly.txt')
    result['workload']=workload
    return result
