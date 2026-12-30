#!/usr/bin/env python3
"""Collect structured GIMPLE evidence through a GCC plugin, never a C parser."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
from lp_pipeline.paths import ROOT
import shlex
import subprocess

HERE = ROOT


def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def dump(path,data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(data,indent=2)+'\n')


def allocated_sections(path):
    """ELF64 executable/data sections and relocation/symbol tables, no debug paths."""
    import struct
    data=Path(path).read_bytes()
    if data[:6]!=b'\x7fELF\x02\x01':raise ValueError('expected little-endian ELF64')
    shoff=struct.unpack_from('<Q',data,40)[0]
    entsize,count,strings=struct.unpack_from('<HHH',data,58)
    headers=[struct.unpack_from('<IIQQQQIIQQ',data,shoff+i*entsize) for i in range(count)]
    table=headers[strings];names=data[table[4]:table[4]+table[5]];result={}
    for row in headers:
        name=names[row[0]:].split(b'\0',1)[0].decode()
        # Include relocation data for code/data and the complete symbol table.
        selected=(row[2]&2 or row[1] in (4,9) and not name.startswith(('.rela.debug','.rel.debug')) or name=='.strtab')
        if selected:
            result[name]={'type':row[1],'flags':row[2],'size':row[5],
                'sha256':hashlib.sha256(data[row[4]:row[4]+row[5]]).hexdigest() if row[1]!=8 else None}
    symbols=[]
    for table in headers:
        if table[1]!=2:continue
        strings_header=headers[table[6]];strings_data=data[strings_header[4]:strings_header[4]+strings_header[5]]
        for index,offset in enumerate(range(table[4],table[4]+table[5],table[9])):
            name,info,other,section,value,size=struct.unpack_from('<IBBHQQ',data,offset)
            if section<len(headers) and section and not headers[section][2]&2:continue
            symbols.append({'index':index,'name':strings_data[name:].split(b'\0',1)[0].decode(),
                'info':info,'other':other,'section':section,'value':value,'size':size})
    result['__link_symbols__']=symbols
    return result


def build_plugin(output,include=None):
    output=Path(output)
    if output.exists():raise FileExistsError('compiler plugin output must be fresh: '+str(output))
    output.parent.mkdir(parents=True,exist_ok=True)
    include=Path(include or os.environ.get('LOOPPOINT_GCC_PLUGIN_INCLUDE') or subprocess.check_output(['riscv64-linux-gnu-gcc','-print-file-name=plugin'],text=True).strip()+'/include')
    if not (include/'gcc-plugin.h').exists():
        raise FileNotFoundError('GCC plugin headers missing; set --plugin-include or LOOPPOINT_GCC_PLUGIN_INCLUDE to matching cross-GCC plugin/include')
    command=['g++','-std=c++17','-O2','-shared','-fPIC','-fno-rtti','-Wall','-Wextra','-Werror','-I'+str(include),str(HERE/'compiler/poll_ir.cc'),'-o',str(output)]
    subprocess.run(command,check=True)
    dump(output.with_suffix('.build.json'),{'command':command,'source_sha256':sha(HERE/'compiler/poll_ir.cc'),
         'plugin_sha256':sha(output),'gcc_plugin_version_header_sha256':sha(include/'plugin-version.h')})
    return output


def collect_workload(prior,output,workload,plugin):
    manifest=json.loads((prior/'build-evidence'/workload/'manifest.json').read_text())
    if sha(manifest['binary'])!=manifest['binary_sha256']:raise ValueError('build ELF changed')
    cwd=Path(manifest['cwd']);out=output/workload;out.mkdir(parents=True,exist_ok=False)
    commands=[]
    for line in (cwd/'build.log').read_text().splitlines():
        if not line.startswith('riscv64-linux-gnu-gcc '):continue
        words=shlex.split(line)
        if '-c' not in words:continue
        sources=[x for x in words if x.endswith(('.c','.C')) and not x.startswith('-')]
        if len(sources)!=1:raise ValueError('ambiguous compile source: '+line)
        src=Path(sources[0]);original=cwd/src.with_suffix('.o')
        if not original.exists():raise FileNotFoundError(original)
        commands.append((words,src,original))
    if not commands:raise ValueError('no reproducible compile commands')
    artifacts=[]
    for index,(words,src,original) in enumerate(commands):
        dest=out/f'{index:03d}-{src.stem}';dest.mkdir();ir=dest/'loops.jsonl';obj=dest/'instrumented.o'
        args=[];skip=False
        for word in words:
            if skip:skip=False;continue
            if word=='-o':skip=True;continue
            if word.startswith('-fdump-'):continue
            args.append(word)
        args+=['-o',str(obj),'-fplugin='+str(plugin),'-fplugin-arg-'+plugin.stem+'-output='+str(ir)]
        dump(dest/'command.json',{'argv':args,'cwd':str(cwd)})
        with (dest/'compiler.log').open('w') as log:
            subprocess.run(args,cwd=cwd,stdout=log,stderr=subprocess.STDOUT,check=True)
        old,new=allocated_sections(original),allocated_sections(obj)
        if old!=new:
            dump(dest/'object-mismatch.json',{'original':old,'recompiled':new})
            raise ValueError('observational recompile changed object semantics: '+str(src))
        records=[json.loads(l) for l in ir.read_text().splitlines()]
        artifacts.append({'ir':str(ir),'sha256':sha(ir),'source':str((cwd/src).resolve()),'source_sha256':sha(cwd/src),
            'original_object':str(original),'original_object_sha256':sha(original),'recompiled_object':str(obj),
            'recompiled_object_sha256':sha(obj),'executable_data_relocations_symbols_equal':True,
            'loop_count':len(records),'candidate_count':sum(x['candidate'] for x in records)})
    result={'schema_version':1,'producer':'gcc_gimple_api','status':'COMPILER_IR_OBJECT_EQUIVALENCE_PASS',
        'binary':manifest['binary'],'binary_sha256':manifest['binary_sha256'],'compiler':manifest['compiler'],
        'plugin':str(plugin),'plugin_sha256':sha(plugin),'plugin_source_sha256':sha(HERE/'compiler/poll_ir.cc'),
        'original_build_manifest':str(prior/'build-evidence'/workload/'manifest.json'),
        'original_build_manifest_sha256':sha(prior/'build-evidence'/workload/'manifest.json'),
        'artifacts':artifacts,'source_syntax_parser_used':False,'AI_input_used':False,
        'limitation':'Observational recompile bound to original objects by alloc sections/relocations/symbol equality; no universal synchronization semantics.'}
    dump(out/'manifest.json',result)
    return {'workload':workload,'status':result['status'],'translation_units':len(artifacts),
        'candidates':sum(x['candidate_count'] for x in artifacts)}


def main():
    p=argparse.ArgumentParser();p.add_argument('--prior-root',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--workloads',nargs='+',required=True);p.add_argument('--plugin-include',type=Path);a=p.parse_args()
    a.output.mkdir(parents=True,exist_ok=True);plugin=build_plugin(a.output/'tools/looppoint_ir.so',a.plugin_include)
    results=[]
    with ThreadPoolExecutor(max_workers=len(a.workloads)) as pool:
        fs={pool.submit(collect_workload,a.prior_root,a.output,w,plugin):w for w in a.workloads}
        for f in as_completed(fs):
            try:r=f.result()
            except Exception as e:r={'workload':fs[f],'status':'FAIL','error':repr(e)}
            results.append(r);print(json.dumps(r),flush=True)
    dump(a.output/'summary.json',results)
    if any(r['status']=='FAIL' for r in results):raise SystemExit(1)
if __name__=='__main__':main()
