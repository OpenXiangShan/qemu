"""Bind implementation and raw stage outputs to the read-only review receipt."""
import hashlib
import json
from pathlib import Path
from lp_pipeline.paths import ROOT, PACKAGE
from lp_pipeline.files import load, dump, sha
from pipeline_resume import stage

TOOLS = ["looppoint.py", "pipeline_resume.py", "qemu_roi_compare.py",
         "single_region_cluster.py", "validate_representatives.py",
         "boundary_candidates.py", "run_roi_performance.py", "roi_performance.py",
         "batch_resources.py"]

def implementation_identity():
    files=[ROOT/name for name in TOOLS]
    files.extend(p for p in PACKAGE.rglob('*.py') if 'legacy' not in p.parts)
    files.extend(p for p in (ROOT/'frontend').rglob('*') if p.suffix in {'.c','.h'})
    return {str(p):sha(p) for p in sorted(set(files))}

def write_map_receipt(a,ctx):
    w=a.workload
    static,prepared_static,prepared,base=ctx.static,ctx.prepared_static,ctx.prepared,ctx.base
    output,polls,firmware=ctx.output,ctx.polls,ctx.firmware
    mapping,inventory,candidates=ctx.mapping,ctx.inventory,ctx.candidates
    classification,changed=ctx.classification,ctx.changed
    code_identity=ctx.code_identity
    code_files=list(code_identity)
    evidence=[a.root/'probes/behavior-pcs.tsv',a.root/'discovery/loops.json',a.root/'probes/candidates.json',a.root/'validation/loop-classification.json',
              a.root/'validation/map-audit.json',output/'filter-ranges.tsv',output/'mark-map.json',output/'manifest.json',
              static/'static-filter-map.json',static/'static-mark-map.json',a.qemu,a.root/'tools/libdcfg.so',
              a.root/'tools/libprofile-apply.so',a.root/'tools/libprofile-canonical.so',
              prepared_static/'map-summary.json',prepared_static/'static-mark-map.json',base/'filter-ranges.tsv',
              prepared_static/'sync-operations.tsv',a.root/'boundaries'/w/'boundary-map.json',
              a.root/'boundaries'/w/'stable-map.tsv',a.root/'boundaries'/w/'audit-markers.tsv',
              a.root/'boundaries'/w/'barrier-markers.txt',a.root/'boundaries'/w/'eligible-loop-headers.tsv',Path(mapping['binary']),firmware]
    if (static/'operation-return-candidates.json').is_file():
        evidence.extend([static/'operation-return-candidates.json',static/'compiler-evidence.json'])
    if a.loop_method=='scfg':evidence.append(prepared_static/'static-blocks.tsv')
    evidence.append(a.root/('discovery/graph.json' if a.loop_method=='scfg' else 'discovery/profile/dcfg.json'))
    if a.validation_mode=='targeted':
        evidence.extend([a.root/'probes/runtime-plan.tsv',a.root/'probes/runtime-plan.json'])
    for rep in range(a.validation_repetitions):
        d=a.root/'validate'/w/f'rep-{rep:03d}'
        if a.loop_method=='dcfg':evidence.append(d/'profile/tb-features.jsonl')
        evidence.extend([d/'dynamic-profile.json',d/'identity.json'])
        if a.validation_mode=='targeted':evidence.append(d/'dcfg/loop-runtime-summary.json')
        else:evidence.extend([d/'dcfg/dcfg.json',d/'dcfg/poll-events.jsonl'])
    evidence.append(a.root/'validation/final-mark-audit.json')
    for rep in range(a.mark_validation_repetitions):
        d=a.root/'mark-validation'/w/f'rep-{rep:03d}'
        evidence.extend([d/'dynamic-profile.json',d/'identity.json',d/'qemu.process.json',
                         d/'profile/looppoint-regions.jsonl',d/'profile/looppoint-loops.jsonl'])
        if a.loop_method=='dcfg':evidence.append(d/'profile/tb-features.jsonl')
    if any(sha(p)!=digest for p,digest in code_identity.items()):raise ValueError('analysis implementation changed during run')
    if any(sha(p)!=digest for p,digest in a.sync_inputs.items()):
        raise ValueError('sync rule catalog changed during run')
    canonical=json.dumps(load(static/'effective-sync-rules.json'),sort_keys=True).encode()
    if hashlib.sha256(canonical).hexdigest()!=load(static/'manifest.json')['rules_sha256']:
        raise ValueError('effective sync rules differ from static analysis')
    evidence.extend(Path(p) for p in a.sync_inputs)
    evidence.extend([Path(p) for p in code_files]+[a.root/'implementation.json',a.root/'functions.tsv',polls,a.image,static/'effective-sync-rules.json',
                               prepared/'images'/w/'image.json'])
    required={str(p.resolve()):sha(p) for p in evidence}
    dump(a.root/'review-inputs.json',{'input_sha256':required,'instruction':'AI reviews evidence read-only; maps are generated only by scripts.'})
    receipt={'workload':w,'validation_mode':a.validation_mode,'method':a.loop_method,'bbv_source':mapping.get('bbv_source','static'),'loops':len(inventory['loops']),
             'behavior_counts':classification['behavior_counts'], 'wait_candidates':len(candidates['candidates']),'confirmed_waits':sum(bool(r['filter_pcs']) for r in classification['loops']),
             'validation_profiles':[str(a.root/'validate'/w/f'rep-{i:03d}'/'dynamic-profile.json') for i in range(a.validation_repetitions)],
             'required_review_inputs':required,'filter_changed':changed,'mark_validation_repetitions':a.mark_validation_repetitions}
    receipt.update(sync_rules_mode=a.sync_rules_mode,sync_inputs=a.sync_inputs,
                   effective_sync_rules_sha256=sha(static/'effective-sync-rules.json'))
    dump(a.root/'maps-stage.json',receipt)
    stage(a.root,w,'MAPS_GENERATED',**{k:receipt[k] for k in ['loops','wait_candidates','confirmed_waits']})
    return receipt
