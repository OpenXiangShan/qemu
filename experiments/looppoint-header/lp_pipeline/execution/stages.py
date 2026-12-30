"""Use the existing region/clustering/checkpoint tools without copying their algorithms."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from lp_pipeline.maps.review import require_review
from lp_pipeline.files import load, dump, sha
from pipeline_resume import stage, profile, complete_from_profiles

def continue_pipeline(a,receipt):
    if a.through=='maps':return receipt
    review_path=a.review or a.root/'reviews'/f'{a.workload}.json'
    if not review_path.is_file():
        stage(a.root,a.workload,'BLOCKED_READ_ONLY_REVIEW',review_inputs=str(a.root/'review-inputs.json'))
        return {'status':'BLOCKED_READ_ONLY_REVIEW','review_inputs':str(a.root/'review-inputs.json')}
    review=require_review(review_path,receipt['required_review_inputs'])
    dump(a.root/'reviews'/f'{a.workload}.json',review)
    boundary=a.root/'boundaries'/a.workload
    canonical_receipt=a.root/'canonical-stage.json'
    if canonical_receipt.exists():
        saved=load(canonical_receipt)
        if saved['repetitions']!=a.region_repetitions:raise ValueError('canonical repetition contract changed')
        if any(sha(p)!=digest for p,digest in saved['inputs'].items()):raise ValueError('canonical evidence changed')
        dirs=[Path(p) for p in saved['directories']]
    else:
        stage(a.root,a.workload,'CANONICAL_RUNNING',tasks=a.region_repetitions)
        with ThreadPoolExecutor(max_workers=a.region_repetitions) as pool:
            dirs=list(pool.map(lambda i:profile(a,a.workload,i,'canonical',boundary),range(a.region_repetitions)))
        files=[p for d in dirs for p in [d/'profile/looppoint-regions.jsonl',d/'profile/boundary-selections.jsonl',
            d/'identity.json',d/'qemu.process.json',d/'uart.log']]
        files.extend(d/'profile/tb-features.jsonl' for d in dirs if (d/'profile/tb-features.jsonl').exists())
        dump(canonical_receipt,{'repetitions':a.region_repetitions,'directories':[str(d) for d in dirs],
             'inputs':{str(p):sha(p) for p in files}})
    return complete_from_profiles(a,a.workload,dirs,stop_after=a.through)
