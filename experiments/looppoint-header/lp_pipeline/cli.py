"""Command parsing and execution only; no analysis algorithms."""
import argparse
import json
from pathlib import Path
from lp_pipeline.workflow import prepare
from lp_pipeline.source.catalog import bind_catalog
from lp_pipeline.execution.stages import continue_pipeline
from lp_pipeline.files import load, dump, sha
from pipeline_resume import stage

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True);p.add_argument('--workload',required=True)
    p.add_argument('--source',type=Path);p.add_argument('--image',type=Path)
    rules=p.add_mutually_exclusive_group()
    rules.add_argument('--rules',type=Path,help='alias for --sync-rules')
    rules.add_argument('--sync-rules',type=Path,help='optional JSON: use only these static sync rules; omitted means no rules')
    p.add_argument('--sync-rules-mode',choices=('replace',),help=argparse.SUPPRESS)
    p.add_argument('--qemu',type=Path,required=True)
    p.add_argument('--validation-mode',choices=['targeted','full'],default='targeted',
                   help='online loop evidence (default), or full DCFG and events for comparison')
    p.add_argument('--loop-method',choices=['scfg','dcfg'],default='dcfg')
    p.add_argument('--mark-validation-repetitions',type=int,default=3);p.add_argument('--validation-repetitions',type=int,default=2);p.add_argument('--region-repetitions',type=int,default=1)
    p.add_argument('--warmup-regions',type=int,default=3)
    p.add_argument('--through',choices=['maps','regions','checkpoints','performance'],default='maps')
    p.add_argument('--restorer',type=Path);p.add_argument('--performance-backend',type=Path);p.add_argument('--review',type=Path)
    p.add_argument('--tcg',choices=['single','multi'],default='single');p.add_argument('--resume',action='store_true')
    a=p.parse_args()
    if a.warmup_regions<0:p.error('warmup regions must be non-negative')
    if a.validation_repetitions<1 or a.region_repetitions<1 or a.mark_validation_repetitions<3:p.error('positive repetitions and at least three final-filter mark repetitions required')
    if not a.resume and (not a.source or not a.image):p.error('--source and --image are required for a new run')
    if a.through in {'checkpoints','performance'} and not a.restorer:p.error('--restorer required for checkpoint stages')
    for key in ['root','source','image','rules','sync_rules','qemu','restorer','review','performance_backend']:
        if getattr(a,key,None):setattr(a,key,getattr(a,key).resolve())
    a.prior=a.root/'inputs'
    if not a.qemu.is_file():p.error('QEMU executable missing')
    contract=load(a.root/'contract.json') if a.resume else None
    try:bind_catalog(a,contract)
    except (OSError,ValueError) as e:p.error(str(e))
    if not a.resume:
        a.root.mkdir(parents=True,exist_ok=False)
        dump(a.root/'contract.json',{k:str(v) if isinstance(v,Path) else v for k,v in vars(a).items()})
    else:
        for key in ('workload','validation_mode','warmup_regions','tcg','loop_method'):
            if key in contract and contract[key]!=getattr(a,key):p.error(f'{key} differs from original run')
    dump(a.root/'run-contract.json',{'qemu':str(a.qemu),'qemu_sha256':sha(a.qemu),'restorer':str(a.restorer) if a.restorer else None,'harts':2,'tcg':a.tcg,'region_repetitions':a.region_repetitions})
    try:
        receipt=load(a.root/'maps-stage.json') if a.resume else prepare(a)
        result=continue_pipeline(a,receipt);dump(a.root/'result.json',result);print(json.dumps({k:v for k,v in result.items() if k not in {'required_review_inputs','validation_profiles'}},indent=2))
    except Exception as error:
        stage(a.root,a.workload,'FAIL',error=repr(error));raise
