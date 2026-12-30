#!/usr/bin/env python3
"""Connect SCFG + real DCFG to deterministic loop decisions and map outputs."""
from lp_pipeline.paths import ROOT
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import hashlib
import json
from pathlib import Path
import subprocess
import sys

HERE=ROOT


def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def one(root,prior,w,output_name,dcfg_stage="dcfg-ir",plugin_name="libdcfg-ir.so",allow_visit_proxy=False):
    dc=[root/dcfg_stage/w/f'rep-{i:03d}/profile/dcfg.json' for i in range(2)]
    expected_candidates=None
    for path in dc:
        receipt=json.loads((path.parent.parent/'result.json').read_text())
        if receipt['status']!='PASS':raise ValueError('DCFG execution receipt not PASS')
        identity=json.loads((path.parent.parent/'identity.json').read_text())
        if identity['scfg_sha256']!=sha(root/'scfg'/w/'scfg.json'):raise ValueError('SCFG/DCFG source changed')
        candidate_hash=sha(path.parent.parent/'poll-candidates.json')
        if identity['poll_candidates_sha256']!=candidate_hash:raise ValueError('DCFG candidate metadata changed')
        if expected_candidates is not None and candidate_hash!=expected_candidates:raise ValueError('candidate definitions differ across runs')
        expected_candidates=candidate_hash
        if identity['plugin_sha256']!=sha(root/'tools'/plugin_name):raise ValueError('collector plugin changed')
        if identity['firmware_sha256']!=sha(prior/'images'/w/'firmware.bin'):raise ValueError('firmware changed')
    out=root/output_name/w;out.mkdir(parents=True,exist_ok=False)
    classification=out/'loop-classification.json'
    cmd=[sys.executable,str(HERE/'classify_loop_paths.py'),'--scfg',str(root/'scfg'/w/'scfg.json'),
        '--dcfg',*[str(x) for x in dc],'--candidates',str(root/dcfg_stage/w/'rep-000/poll-candidates.json'),
        '--output',str(classification),'--build-evidence',str(prior/'build-evidence'/w/'manifest.json'),
        '--disassembly',str(prior/'static-v3'/w/'static-inputs/disassembly.txt')]
    subprocess.run(cmd,check=True,capture_output=True,text=True)
    cmd=[sys.executable,str(HERE/'make_loop_maps.py'),'--scfg',str(root/'scfg'/w/'scfg.json'),
        '--classification',str(classification),'--base-marks',str(prior/'static-v3'/w/'static-mark-map.json'),
        '--base-filter',str(prior/'final'/w/'filter-ranges.tsv'),
        '--base-operations',str(prior/'static-v3'/w/'sync-operations.tsv'),'--output',str(out/'maps')]
    subprocess.run(cmd,check=True,capture_output=True,text=True)
    d=json.loads(classification.read_text())
    from lp_pipeline.validation.audit import audit_loops,attach_compiler_conclusions
    graphs=[json.loads(path.read_text()) for path in dc]
    audit=audit_loops(json.loads((root/'scfg'/w/'scfg.json').read_text()),graphs,classification=d,
        candidates=json.loads((root/dcfg_stage/w/'rep-000/poll-candidates.json').read_text()),allow_visit_proxy=allow_visit_proxy)
    candidate_metadata=json.loads((root/dcfg_stage/w/'rep-000/poll-candidates.json').read_text())
    if candidate_metadata.get('compiler_ir_manifest'):
        attach_compiler_conclusions(audit,json.loads((root/'scfg'/w/'scfg.json').read_text()),candidate_metadata['compiler_ir_manifest'])
    audit['inputs']={'scfg':sha(root/'scfg'/w/'scfg.json'),'dcfg':[sha(x) for x in dc],
        'classification':sha(classification),'candidates':sha(root/dcfg_stage/w/'rep-000/poll-candidates.json')}
    (out/'dynamic-loop-audit.json').write_text(json.dumps(audit,indent=2)+'\n')
    (out/'probe-request.json').write_text(json.dumps({**audit['probe_request'],'source_audit':str(out/'dynamic-loop-audit.json')},indent=2)+'\n')
    # Link dynamic coverage to the provisional map; unresolved loops remain KEEP.
    manifest_path=out/'maps/manifest.json';manifest=json.loads(manifest_path.read_text())
    manifest['dynamic_loop_audit']={'path':str(out/'dynamic-loop-audit.json'),'sha256':sha(out/'dynamic-loop-audit.json'),
        'status':audit['status'],'semantic_coverage_complete':audit['semantic_coverage_complete'],
        'unresolved_material_loops':audit['counts']['requires_dynamic_review'],'filter_changed_by_audit':False}
    manifest_path.write_text(json.dumps(manifest,indent=2)+'\n')
    report={'workload':w,'status':'DETERMINISTIC_MAPS_GENERATED_PENDING_APPLY',
        'loop_types':{t:sum(x['type']==t for x in d['loops']) for t in ['COMPUTE','WAIT','MIXED','RETRY','UNKNOWN']},
        'custom_wait_filter_pcs':d['filter_instruction_pcs'],
        'ai_review_consumed':False,'stability':'REPROFILE_REQUIRED',
        'dynamic_loop_audit_status':audit['status'],'semantic_coverage_complete':audit['semantic_coverage_complete'],
        'unresolved_material_loops':audit['counts']['requires_dynamic_review'],'next_action':'review/probe unresolved material loops before map-completeness claims',
        'coverage_limit':'Explicit supported rules only; UNKNOWN remains KEEP'}
    (out/'summary.json').write_text(json.dumps(report,indent=2)+'\n');return report


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--prior-root',type=Path,required=True);p.add_argument('--workloads',nargs='+',required=True);p.add_argument('--output-name',default='refined');p.add_argument('--dcfg-stage',default='dcfg-ir');p.add_argument('--plugin-name',default='libdcfg-ir.so');p.add_argument('--allow-visit-proxy',action='store_true');p.add_argument('--workers',type=int,default=None,help='explicit concurrency cap; default starts all workloads concurrently');a=p.parse_args()
    if a.workers is not None and a.workers < 1:
        p.error('an explicit workers cap must be positive')
    workers=len(a.workloads) if a.workers is None else min(a.workers,len(a.workloads))
    scheduling={'total_tasks':len(a.workloads),'workers':workers,
        'policy':'all_ready_tasks' if a.workers is None else 'explicit_cap'}
    (a.root/(a.output_name+'-scheduling.json')).write_text(json.dumps(scheduling,indent=2)+'\n')
    print(json.dumps({'scheduling':scheduling}),flush=True)
    rs=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs={pool.submit(one,a.root,a.prior_root,w,a.output_name,a.dcfg_stage,a.plugin_name,a.allow_visit_proxy):w for w in a.workloads}
        for f in as_completed(jobs):
            try:d=f.result()
            except Exception as e:d={'workload':jobs[f],'status':'FAIL','error':repr(e)}
            rs.append(d);print(json.dumps(d),flush=True)
    (a.root/(a.output_name+'-summary.json')).write_text(json.dumps(rs,indent=2)+'\n')
    if any(x['status']=='FAIL' for x in rs):raise SystemExit(1)
if __name__=='__main__':main()
