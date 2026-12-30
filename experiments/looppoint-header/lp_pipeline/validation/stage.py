"""Stage 3: machine candidates, targeted capture and deterministic validation."""
from concurrent.futures import ThreadPoolExecutor
import json
from lp_pipeline.validation.runtime import read_summary
from lp_pipeline.validation.classify import classify_inventory
from lp_pipeline.validation.behavior import edge_counts
from lp_pipeline.graphs.elf import verify_capture_code
from lp_pipeline.graphs.inventory import discover_observed
from lp_pipeline.execution.runtime import collector_options
from lp_pipeline.files import load, dump, sha
from pipeline_resume import profile, stage

def validate_loops(a,ctx):
    w=a.workload
    inventory,text,mapping=ctx.inventory,ctx.text,ctx.mapping
    candidates,polls=ctx.candidates,ctx.polls
    targeted=a.validation_mode=='targeted'
    plan=a.root/'probes/runtime-plan.tsv'
    behavior=a.root/'probes/behavior-pcs.tsv'
    stage(a.root,w,'DYNAMIC_VALIDATION_RUNNING',tasks=a.validation_repetitions)
    def validate(rep):
        out=a.root/'validate'/w/f'rep-{rep:03d}'/'dcfg'
        plugin=(collector_options(a,mapping,out)+f',runtime-plan={plan}' if targeted else
                collector_options(a,mapping,out,polls)+f',behavior-pcs={behavior}')
        return profile(a,w,rep,'validate',extra_plugins=[plugin])
    with ThreadPoolExecutor(max_workers=a.validation_repetitions) as pool:
        profiles=list(pool.map(validate,range(a.validation_repetitions)))
    events=[];edges=[];reports=[]
    if targeted and sha(plan)!=ctx.runtime_plan['plan_sha256']:
        raise ValueError('monitor plan changed during validation')
    for rep in range(a.validation_repetitions):
        directory=a.root/'validate'/w/f'rep-{rep:03d}'/'dcfg'
        if targeted:
            reports.append(read_summary(load(directory/'loop-runtime-summary.json'),ctx.runtime_plan))
            continue
        capture=load(directory/'dcfg.json')
        if capture['binary_sha256']!=mapping['binary_sha256']:raise ValueError('validation ELF hash mismatch')
        verify_capture_code(capture,text);discover_observed(capture)
        edges.append(edge_counts(capture))
        del capture
        with (directory/'poll-events.jsonl').open() as stream:events.append([json.loads(line) for line in stream])
    classification=classify_inventory(inventory,candidates,events,edges=None if targeted else edges,
                                      online_reports=reports if targeted else None)
    classification['validation_mode']=a.validation_mode
    dump(a.root/'validation/loop-classification.json',classification)
    ctx.profiles,ctx.classification=profiles,classification
    return ctx
