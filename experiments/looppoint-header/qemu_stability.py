#!/usr/bin/env python3
"""Concurrent fresh QEMU runs: full ROI, in-place windows, checkpoint repeats."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor,as_completed
from itertools import combinations
import json
from pathlib import Path
import statistics
import sys,time
from types import SimpleNamespace
from pipeline_resume import common,restore_command,execute,dump,load,rows,sha,compare_oracle
from roi_performance import prepare,check_artifact
from validate_representatives import normalized_distance


def distribution(values):
 mean=statistics.mean(values)
 return {'count':len(values),'mean':mean,'min':min(values),'max':max(values),
         'relative_span':(max(values)-min(values))/mean if mean else None,
         'coefficient_of_variation':statistics.stdev(values)/mean if len(values)>1 and mean else None}


def summarize_workload(metadata,records,expected):
 base={'completed':len(records),'required':expected,'target_cycle_performance_validated':False,
       'timing_scope':'QEMU host S-to-E; not target cycles or native application time',
       'numeric_correctness':'PASS' if records and all(x.get('numeric_correctness')=='PASS' for x in records) else 'NOT_VALIDATED'}
 if any(r['status']!='ENDPOINT_EXIT_PASS' for r in records):return {**base,'status':'FAIL'}
 if len(records)<expected:return {**base,'status':'RUNNING'}
 full=[r for r in records if r['arm']=='full_roi']
 restored={k:[r for r in records if r['arm']=='checkpoint' and r['representative']==k] for k in metadata}
 natural={k:[r for r in records if r['arm']=='in_place' and r['representative']==k] for k in metadata}
 if len(full)<3 or any(len(v)<3 for v in list(restored.values())+list(natural.values())):raise ValueError('missing measurement repetitions')
 reps={}
 for rid,rs in restored.items():
  pairs=list(combinations(rs,2))
  reps[rid]={'effective_work':distribution([sum(x['work']) for x in rs]),
             'pairwise_global_bbv_l1_max':max(normalized_distance(x['global_bbv'],y['global_bbv']) for x,y in pairs),
             'pairwise_hart_bbv_l1_max':max(normalized_distance(x['bbv'],y['bbv']) for x,y in pairs),
             'max_reference_work_relative_error':max(x.get('work_relative_error',0) for x in rs),
             'max_reference_global_bbv_l1':max(x.get('global_bbv_l1',0) for x in rs)}
 fwork=statistics.mean(sum(x['work']) for x in full)
 estimate=sum(m['multiplier']*statistics.mean(sum(x['work']) for x in restored[k]) for k,m in metadata.items())
 timing={}
 for metric in ['wall_ns','process_cpu_ns']:
  if all(x['host_timing'].get('available') for x in records):
   baseline=statistics.mean(x['host_timing'][metric] for x in full)
   i=sum(m['multiplier']*statistics.mean(x['host_timing'][metric] for x in natural[k]) for k,m in metadata.items())
   c=sum(m['multiplier']*statistics.mean(x['host_timing'][metric] for x in restored[k]) for k,m in metadata.items())
   timing[metric]={'full_roi':distribution([x['host_timing'][metric] for x in full]),
                   'in_place_estimate':i,'checkpoint_estimate':c,
                   'selection_error_percent':100*(i/baseline-1),'combined_error_percent':100*(c/baseline-1),
                   'warning':'Host timing affected by instrumentation, translation and scheduling; not target performance accuracy.'}
 return {**base,'status':'QEMU_MEASURED','representatives':reps,'full_roi_effective_work':distribution([sum(x['work']) for x in full]),
         'effective_work_extrapolation_error_percent':100*(estimate/fwork-1),'host_timing':timing}


def run_case(a,w,case,reference,oracle,static,mapping,plugin):
 out=a.out/w/case['case_id'];cfg=Path(case['config']['path'])
 parsed=dict(line.split() for line in cfg.read_text().splitlines())
 restored=case['arm']=='checkpoint'
 if restored:cmd=restore_command(a.qemu,Path(case['image']),a.restorer,out/'uart.log',a.tcg)
 else:cmd=common(a.qemu,a.tcg)+['-M','nemu','-bios',case['image'],'-serial','file:'+str(out/'uart.log')]
 options=[str(plugin),f'config={cfg}',f'blocks={static}/static-blocks.tsv',f'exclude={a.prior}/validation/{w}/final/{w}/filter-ranges.tsv',f"roi-end={mapping['roi_end']}",f'out={out}/observation.json',f'sync-operations={static}/sync-operations.tsv','host-timing=true']
 if not restored:options.append('boot-roi-begin='+mapping['roi_begin'])
 rc=execute(cmd+['-plugin',','.join(options)],out,'qemu')
 uart=(out/'uart.log').read_text(errors='replace');normal=rc==0 and f'SPLASH_EXIT workload={w} wait_status=0' in uart
 p=out/'observation.json';o=load(p) if p.exists() and p.stat().st_size else {}
 events=o.get('events',[])
 endpoint=(len(events)==2 and [e['kind'] for e in events]==['S','E'] and [int(e['count']) for e in events]==[int(parsed['start_count']),int(parsed['end_count'])] and not o.get('order_error',True))
 valid=(endpoint and normal and o.get('counts_valid') is True and o.get('user_privilege_available')==[True,True] and o.get('unmapped_instructions')==0 and sum(o.get('work',[]))>0)
 global_bbv=Counter()
 for k,v in o.get('bbv',{}).items():global_bbv[k.split(':',1)[-1]]+=v
 work=sum(o.get('work',[]));expected=sum(reference['work'])
 result={'status':'ENDPOINT_EXIT_PASS' if valid else 'FAIL','arm':case['arm'],'representative':case['representative'],'repetition':case['repetition'],'case_id':case['case_id'],'returncode':rc,'endpoint_order':endpoint,'normal_exit':normal,
  'work':o.get('work',[]),'raw_work':o.get('raw_work',[]),'host_timing':o.get('host_timing',{}),
  'work_relative_error':abs(work/expected-1),'reference_effective_work':expected,
  'global_bbv_l1':normalized_distance(dict(global_bbv),reference['global_bbv']) if valid else None,
  'hart_bbv_l1':normalized_distance(o.get('bbv',{}),reference['bbv']) if valid else None,
  'bbv':o.get('bbv',{}),'global_bbv':dict(global_bbv),'events':events,
  'host_wall_seconds':load(out/'qemu.process.json')['wall_seconds'],
  **compare_oracle(oracle,uart,w),'target_cycle_performance_validated':False}
 dump(out/'result.json',result);return result


def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source',type=Path,required=True);p.add_argument('--out',type=Path,required=True);p.add_argument('--workloads',nargs='+',required=True);p.add_argument('--repetitions',type=int,default=3);p.add_argument('--smoke-only',action='store_true');args=p.parse_args()
 contract=load(args.source/'run-contract.json');a=SimpleNamespace(out=args.out,source=args.source,qemu=Path(contract['qemu']),restorer=Path(contract['restorer']),prior=Path(contract['prior']),tcg=contract['tcg'])
 if sha(a.qemu)!=contract['qemu_sha256'] or sha(a.restorer)!=contract['restorer_sha256']:raise ValueError('backend changed')
 plugin=a.out/'tools/libvalidate-timing.so';plans={};jobs=[];results={w:[] for w in args.workloads};expected={};verified=set()
 for w in args.workloads:
  if not load(a.source/'replay'/w/'summary.json')['endpoint_exit_pass']:raise ValueError('previous replay not passed')
  plan=prepare(a.source,w,a.out/w,args.repetitions);plans[w]=plan
  for item in plan['artifacts']:check_artifact(item,verified)
  rs=[x for x in rows(a.source/'canonical'/w/'rep-000/profile/looppoint-regions.jsonl') if x.get('type')=='region']
  full={'work':[sum(x['work'][h] for x in rs) for h in range(2)],'bbv':{},'global_bbv':{}}
  for key in ['bbv','global_bbv']:
   c=Counter()
   for r in rs:c.update(r[key])
   full[key]=dict(c)
  oracle=(a.source/'canonical'/w/'rep-000/uart.log').read_text(errors='replace');static=a.prior/'validation'/w/'static-v3'/w;mapping=load(static/'map-summary.json')
  cases=plan['cases'][:1] if args.smoke_only else plan['cases'];expected[w]=len(cases)
  for case in cases:jobs.append((w,case,full if case['arm']=='full_roi' else rs[int(case['representative'])],oracle,static,mapping))
 dump(a.out/'run-contract.json',{'source':str(a.source),'qemu_sha256':sha(a.qemu),'plugin_sha256':sha(plugin),'restorer_sha256':sha(a.restorer),'repetitions':args.repetitions,'tasks':len(jobs),'concurrency':'all_ready_tasks','measurement':'host S/E wall+process CPU time; target cycles NOT measured'})
 print(json.dumps({'tasks':len(jobs),'workers':len(jobs)}),flush=True)
 with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
  futures={pool.submit(run_case,a,w,case,ref,oracle,static,mapping,plugin):(w,case) for w,case,ref,oracle,static,mapping in jobs}
  for f in as_completed(futures):
   w,case=futures[f]
   try:r=f.result()
   except Exception as e:r={'status':'FAIL','arm':case['arm'],'representative':case['representative'],'repetition':case['repetition'],'error':repr(e)}
   results[w].append(r)
   compact={k:v for k,v in r.items() if k not in ['bbv','global_bbv']};print(json.dumps({'workload':w,**compact}),flush=True)
   summary=summarize_workload(plans[w]['metadata'],results[w],expected[w]) if not args.smoke_only else {'status':r['status'],'scope':'smoke only'}
   dump(a.out/w/'stability-summary.json',summary)
   dump(a.out/'progress.json',{'tasks':len(jobs),'completed':sum(len(v) for v in results.values()),'failed':sum(x['status']!='ENDPOINT_EXIT_PASS' for vs in results.values() for x in vs),'workloads':{w:{'completed':len(v),'required':expected[w]} for w,v in results.items()},'target_cycle_performance_validated':False})
 dump(a.out/'batch-result.json',{'status':'COMPLETE_WITH_FAILURES' if any(x['status']!='ENDPOINT_EXIT_PASS' for v in results.values() for x in v) else 'QEMU_MEASURED','workloads':args.workloads,'tasks':len(jobs),'target_cycle_performance_validated':False})

if __name__=='__main__':main()
