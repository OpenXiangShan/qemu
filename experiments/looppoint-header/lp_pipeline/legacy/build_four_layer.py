#!/usr/bin/env python3
"""Build an isolated SPLASH-2 source snapshot and compiler/ELF operation ledger."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from lp_pipeline.legacy.source_rewrite import lower_barriers, compiler_functions, compiler_loop_records, operation_ranges

BASE=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch')
ORIGINAL=BASE/'looppoint-experiments/20261118-splash2-riscv-test/source'
WORKLOADS='barnes cholesky fft fmm lu_cb lu_ncb ocean_cp ocean_ncp radiosity radix raytrace volrend water_nsquared water_spatial'.split()


def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def dump(p,x): Path(p).write_text(json.dumps(x,indent=2)+'\n')


def build_one(root,w):
    obj=root/'source'/w/'build/rv64/profiling/obj'
    obj.mkdir(parents=True)
    old=ORIGINAL/w/'build/rv64/profiling/obj'
    # Preserve the exact generated source used by the previous build, including
    # ROI hooks. Uppercase m4 inputs are evidence in ORIGINAL, not prerequisites
    # here: make must not regenerate over the lowered C.
    for p in old.iterdir():
        if p.suffix in {'.o','.optimized','.cfg','.final'} or p.name==w:continue
        if p.is_file():shutil.copy2(p,obj/p.name)
        elif p.is_dir():shutil.copytree(p,obj/p.name,ignore=shutil.ignore_patterns('*.o'))
    # Existing generated C/H must be newer than the m4 prerequisites.
    for p in obj.iterdir():
        if p.suffix in {'.c','.h'}: p.touch()
    records=[]
    for p in sorted(obj.glob('*.c')):
        before=sha(p);text,header,sites=lower_barriers(p.read_text(),str(p.relative_to(root)))
        if sites:
            h=p.with_name(p.stem+'.lp-sync.h');h.write_text(header)
            p.write_text('#include "'+h.name+'"\n'+text)
        records.append({'source':str(p),'original_sha256':before,'source_sha256':sha(p),'operations':sites})
    hooks=ORIGINAL/'parsec_hooks/build/rv64/profiling'
    flags=f'-O3 -g3 -funroll-loops -static -DENABLE_PROFILING -DNEMU -I{hooks}/include -DENABLE_PARSEC_HOOKS -std=gnu89 -fdump-tree-optimized -fdump-tree-cfg -fdump-rtl-final'
    env=os.environ.copy();env.update(M4='/usr/bin/m4',CC='riscv64-linux-gnu-gcc',CFLAGS=flags,LDFLAGS=f'-no-pie -static -L{hooks}/lib -lhooks',SPLASH2DIR=str(ORIGINAL),PLATFORM='rv64',USAGE='profiling')
    if w=='volrend':
        env['CFLAGS'] += f' -fcommon -I{ORIGINAL}/volrend/src/libtiff'
        env['LDFLAGS'] += f' {ORIGINAL}/volrend/build/rv64/profiling/obj/libtiff/libtiff.a'
    cmd=['make','-j2'] + [f'-o{p.name}' for p in sorted(obj.iterdir()) if p.suffix in {'.c','.h'}] + [w]
    with (obj/'build.log').open('w') as f:subprocess.run(cmd,cwd=obj,env=env,check=True,stdout=f,stderr=subprocess.STDOUT)
    binary=root/'source'/w/'build/rv64/profiling/bin'/w;binary.parent.mkdir();shutil.copy2(obj/w,binary)
    # Input archives are linked read-only into the isolated source tree.
    inputs=ORIGINAL/w/'inputs'
    if inputs.exists():(root/'source'/w/'inputs').symlink_to(inputs,target_is_directory=True)
    symbols=subprocess.check_output(['riscv64-linux-gnu-nm','-S','-n','--defined-only',str(binary)],text=True)
    dumps=sorted(obj.glob('*.optimized'));functions=set()
    for p in dumps:functions.update(compiler_functions(p.read_text()))
    ops=operation_ranges(symbols,functions)
    expected={o['symbol'] for r in records for o in r['operations']}
    if expected!={o['symbol'] for o in ops}:raise ValueError('source/compiler/ELF operation join mismatch')
    for p in sorted(obj.glob('*.c')):
        if p.with_suffix('.o').exists() and not any(x.name.startswith(p.name+'.') for x in dumps) and not list(obj.glob(p.name+'.*t.cfg')):
            osymbols=subprocess.check_output(['riscv64-linux-gnu-nm',str(p.with_suffix('.o'))],text=True)
            if any(' T ' in line or ' t ' in line for line in osymbols.splitlines()):
                raise ValueError('compiled source missing optimization dump: '+str(p))
    evidence={'schema_version':1,'workload':w,'binary':str(binary),'binary_sha256':sha(binary),
       'compiler':subprocess.check_output(['riscv64-linux-gnu-gcc','--version'],text=True).splitlines()[0],
       'command':cmd,'cwd':str(obj),'CFLAGS':env['CFLAGS'],'LDFLAGS':env['LDFLAGS'],
       'source_records':records,'compiler_artifacts':[{'path':str(p),'sha256':sha(p)} for p in sorted(obj.iterdir()) if p.suffix in {'.optimized','.cfg','.final'}],
       'operations':ops,'status':'SOURCE_COMPILER_ELF_JOIN_PASS'}
    out=root/'build-evidence'/w;out.mkdir(parents=True);dump(out/'manifest.json',evidence)
    loops=[]
    for artifact in evidence['compiler_artifacts']:
        if Path(artifact['path']).suffix=='.cfg':
            loops.extend({**row,'artifact_sha256':artifact['sha256']}
                         for row in compiler_loop_records(Path(artifact['path']).read_text()))
    dump(out/'compiler-loops.json',{'binary_sha256':sha(binary),'loops':loops})
    dump(out/'build-provenance.json',{'build_log_sha256':sha(obj/'build.log'),
        'source_macro_sha256':sha(ORIGINAL/'null_macros/c.m4.null.pthread'),
        'binary_sha256':sha(binary),'source_lowering_policy':'exact reviewed protocol body'})
    return {'workload':w,'status':evidence['status'],'barrier_operations':len(ops),'binary_sha256':sha(binary)}


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--only',nargs='*',default=WORKLOADS);p.add_argument('--workers',type=int,default=14);a=p.parse_args()
    a.root.mkdir(parents=True,exist_ok=True);rs=[]
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        jobs={pool.submit(build_one,a.root,w):w for w in a.only}
        for f in as_completed(jobs):
            try:r=f.result()
            except Exception as e:r={'workload':jobs[f],'status':'FAIL','error':repr(e)}
            rs.append(r);print(json.dumps(r),flush=True)
    dump(a.root/'build-summary.json',{'results':rs,'status':'PASS' if all(x['status']!='FAIL' for x in rs) else 'FAIL'})
    if any(x['status']=='FAIL' for x in rs):raise SystemExit(1)
if __name__=='__main__':main()
