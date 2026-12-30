"""Run bounded, read-only loop diagnostics using an immutable case's inputs.

This command produces no maps. A truncated or unsupported observation is never
promoted to FILTER or labeled a successful full semantic validation.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import signal
import subprocess
import time

from lp_pipeline.files import dump, load, sha
from lp_pipeline.paths import ROOT
from lp_pipeline.graphs.elf import instruction_tables
from lp_pipeline.validation.probe import prepare_request, iter_events, validate_capture
from lp_pipeline.validation.probe_selection import select_observations, selection_table
from pipeline_resume import common


def run_command(command, out, *, timeout, rss_limit_bytes, log_limit_bytes):
    """Own just this child, recording resource ceilings and incomplete captures."""
    out.mkdir(parents=True, exist_ok=False)
    dump(out/'qemu.command.json', command)
    start = time.time(); reason = None; peak_rss = 0
    with (out/'qemu.stdout').open('w') as stdout, (out/'qemu.stderr').open('w') as stderr:
        child = subprocess.Popen(command, cwd=out, stdout=stdout, stderr=stderr, start_new_session=True)
        dump(out/'qemu.process.json', {'pid':child.pid,'started_at':start,'status':'RUNNING'})
        while child.poll() is None:
            try:
                status = Path(f'/proc/{child.pid}/status').read_text().splitlines()
                rss = next(int(line.split()[1])*1024 for line in status if line.startswith('VmRSS:'))
                peak_rss = max(peak_rss, rss)
            except (FileNotFoundError, ProcessLookupError, StopIteration): pass
            log = out/'profile/poll-events.jsonl'
            size = log.stat().st_size if log.exists() else 0
            if time.time()-start > timeout: reason = 'wall_time_limit'
            elif peak_rss > rss_limit_bytes: reason = 'rss_limit'
            elif size > log_limit_bytes: reason = 'event_file_size_limit'
            if reason:
                try: os.killpg(child.pid, signal.SIGTERM)
                except ProcessLookupError: pass
                try: child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL);child.wait()
                break
            time.sleep(1)
        rc = child.wait()
    receipt = {'pid':child.pid,'started_at':start,'returncode':rc,'wall_seconds':time.time()-start,
               'peak_rss_bytes':peak_rss,'stop_reason':reason,'status':'EXITED'}
    dump(out/'qemu.process.json', receipt)
    return receipt


def run(a):
    case, out = a.case.resolve(), a.out.resolve()
    if out.exists(): raise ValueError('probe output already exists; use a fresh directory')
    w = a.workload
    request_path = a.request or case/'independent-review/probe-request.json'
    request = load(request_path)
    mapping_path = case/'static'/w/'map-summary.json'
    mapping = load(mapping_path)
    image_path = case/'inputs/validation'/w/'images'/w/'image.json'
    image = load(image_path)
    if mapping['harts'] != 2 or image['harts'] != 2: raise ValueError('collector requires exactly two harts')
    if not (sha(mapping['binary']) == mapping['binary_sha256'] == image['binary_sha256'] == request['binary_sha256']):
        raise ValueError('probe ELF identity mismatch')
    if sha(image['firmware']) != image['firmware_sha256']: raise ValueError('probe firmware identity mismatch')
    text_path = case/'static'/w/'static-inputs/disassembly.txt'
    text = text_path.read_text()
    functions, model = instruction_tables(text, mapping['binary_sha256'])
    table = prepare_request(request, model)
    selection = select_observations(request, text)
    del text, model
    out.mkdir(parents=True)
    dump(out/'request.json', request);dump(out/'selection.json', selection)
    (out/'functions.tsv').write_text(functions);(out/'probe-pcs.tsv').write_text(table)
    (out/'probe-load-pcs.tsv').write_text(selection_table(selection,'load_pcs'))
    (out/'probe-test-pcs.tsv').write_text(selection_table(selection,'branch_pcs'))
    tools=out/'tools';tools.mkdir()
    flags=subprocess.check_output(['pkg-config','--cflags','--libs','glib-2.0'],text=True).split()
    plugin=tools/'libdcfg.so'
    command=['gcc','-std=c11','-D_POSIX_C_SOURCE=200809L','-O2','-Wall','-Wextra','-Werror','-fPIC','-shared',
             '-I'+str(ROOT.parents[1]/'include/plugins'),str(ROOT/'frontend/dcfg_collect.c'),'-o',str(plugin),*flags]
    subprocess.run(command,check=True)
    source_paths = [ROOT/'frontend/dcfg_collect.c',ROOT/'frontend/dcfg_probe.h',
                    ROOT/'frontend/dcfg_predicate.h',ROOT/'frontend/dcfg_transition.h',ROOT/'frontend/dcfg_probe_history.h',
                    Path(__file__), ROOT/'lp_pipeline/validation/probe.py',
                    ROOT/'lp_pipeline/validation/probe_selection.py',ROOT/'lp_pipeline/graphs/elf.py']
    identity = {'workload':w,'tcg':a.tcg,'harts':2,'binary_sha256':mapping['binary_sha256'],
        'firmware_sha256':image['firmware_sha256'],'argv':image['argv'],'qemu':str(a.qemu.resolve()),
        'qemu_sha256':sha(a.qemu),'plugin_sha256':sha(plugin),'request_sha256':sha(request_path),
        'mapping_sha256':sha(mapping_path),'disassembly_sha256':sha(text_path),
        'selection_sha256':sha(out/'selection.json'),'source_sha256':{str(p):sha(p) for p in source_paths},
        'build_command':command,'case_source':str(case),'mode':'READ_ONLY_BOUNDED_PROBE_ONLY',
        'map_generation_allowed':False,'event_limit':a.event_limit,'state_limit':a.state_limit,
        'address_limit_per_thread_loop':a.address_limit,'address_history_policy':'lru_per_thread_loop',
        'timeout_seconds':a.timeout,'rss_limit_mib':a.rss_limit_mib,'log_limit_mib':a.log_limit_mib}
    dump(out/'identity.json',identity)
    def one(rep):
        dest=out/f'rep-{rep:03d}'
        opts=(f'{plugin},mode=instruction,functions={out}/functions.tsv,out={dest}/profile,'
              f'binary-hash={mapping["binary_sha256"]},roi-begin={mapping["roi_begin"]},roi-end={mapping["roi_end"]},'
              f'probe-only=true,probe-pcs={out}/probe-pcs.tsv,probe-load-pcs={out}/probe-load-pcs.tsv,'
              f'probe-test-pcs={out}/probe-test-pcs.tsv,probe-events-limit={a.event_limit},probe-state-limit={a.state_limit},'
              f'probe-address-limit={a.address_limit}')
        command=common(a.qemu.resolve(),a.tcg)+['-M','nemu','-bios',image['firmware'],'-plugin',opts,'-serial','file:'+str(dest/'uart.log')]
        process=run_command(command,dest,timeout=a.timeout,rss_limit_bytes=a.rss_limit_mib*2**20,log_limit_bytes=a.log_limit_mib*2**20)
        result={'rep':rep,'process':process,'decision':'KEEP','map_generation_allowed':False,
                'semantic_classification':'NOT_ESTABLISHED_BY_PROBE','status':'FAIL'}
        footer=None;summaries=[];histories=[]
        def observed(stream):
            nonlocal footer
            for event in iter_events(stream,max_events=a.event_limit+a.state_limit+65537):
                if event['event']=='COMPLETE': footer=event
                elif event['event']=='PROBE_SUMMARY': summaries.append(event)
                elif event['event']=='PROBE_HISTORY': histories.append(event)
                yield event
        path=dest/'profile/poll-events.jsonl'
        try:
            if process['returncode'] or process['stop_reason']: raise ValueError('diagnostic process did not complete')
            uart=(dest/'uart.log').read_text(errors='replace')
            if f'SPLASH_EXIT workload={w} wait_status=0' not in uart: raise ValueError('missing normal program exit')
            with path.open('rb') as stream:
                assessment=validate_capture(observed(stream),request,max_state_entries=max(a.event_limit*4,100))
            result.update(status=assessment['status'],assessment=assessment)
        except (ValueError,FileNotFoundError) as error:
            result['error']=str(error)
            if footer and footer.get('probe_truncated'):result['status']='TRUNCATED_KEEP'
        result.update(footer=footer,dynamic_summaries=summaries,address_histories=histories)
        if path.exists():result.update(event_file_bytes=path.stat().st_size,event_sha256=sha(path))
        dump(dest/'validation.json',result)
        print(json.dumps({'rep':rep,'status':result['status'],'wall_seconds':process['wall_seconds']},ensure_ascii=False),flush=True)
        return result
    dump(out/'status.json',{'stage':'RUNNING','tasks':a.repetitions,'identity':str(out/'identity.json')})
    with ThreadPoolExecutor(max_workers=a.repetitions) as pool: results=list(pool.map(one,range(a.repetitions)))
    success=all(r['status']=='PROBE_CAPTURE_PASS' for r in results)
    bounded=all(r['status'] in ('PROBE_CAPTURE_PASS','BOUNDED_HISTORY_KEEP') for r in results)
    result={'status':'PROBE_CAPTURE_PASS' if success else 'BOUNDED_HISTORY_KEEP' if bounded else 'REQUIRES_REVIEW_KEEP','results':results,
            'map_generation_allowed':False,'semantic_coverage_complete':False}
    dump(out/'summary.json',result);dump(out/'status.json',{'stage':result['status'],'tasks':a.repetitions})
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--case',type=Path,required=True);p.add_argument('--workload',required=True)
    p.add_argument('--out',type=Path,required=True);p.add_argument('--qemu',type=Path,required=True)
    p.add_argument('--request',type=Path);p.add_argument('--tcg',choices=['single','multi'],default='single')
    p.add_argument('--repetitions',type=int,default=2);p.add_argument('--event-limit',type=int,default=20000)
    p.add_argument('--address-limit',type=int,default=64,help='maximum recent addresses separately for each guest thread and loop; new addresses evict the least recently used');
    p.add_argument('--state-limit',type=int,default=4096);p.add_argument('--timeout',type=int,default=3600)
    p.add_argument('--rss-limit-mib',type=int,default=2048);p.add_argument('--log-limit-mib',type=int,default=32)
    a=p.parse_args()
    if any(getattr(a,key)<1 for key in ('repetitions','event_limit','state_limit','address_limit','timeout','rss_limit_mib','log_limit_mib')):
        p.error('repetitions and resource limits must be positive')
    result=run(a)
    if result['status'] not in ('PROBE_CAPTURE_PASS','BOUNDED_HISTORY_KEEP'):raise SystemExit(1)

if __name__=='__main__':main()
