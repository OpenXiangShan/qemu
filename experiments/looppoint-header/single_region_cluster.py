"""One complete region is its own representative; no SimPoint process is needed."""
from pathlib import Path
import shutil
from lp_pipeline.files import dump, sha
from lp_pipeline.regions.metadata import read_profile, export_bbv, publish


def cluster_single_region(profile, output, workload):
    profile,output = Path(profile),Path(output)
    rows,footer = read_profile(profile)
    if len(rows)!=1:
        raise ValueError('identity cluster requires exactly one region')
    output.mkdir(parents=True,exist_ok=False)
    archived = output/'looppoint-regions.jsonl'
    shutil.copyfile(profile,archived)
    if sha(profile)!=sha(archived):
        raise ValueError('profile changed during copy')
    (output/'simpoints0').write_text('0 0\n')
    (output/'weights0').write_text('1 0\n')
    (output/'labels0').write_text('0 0\n')
    export_bbv(rows,output)
    meta = publish(rows,footer,output,0)
    result = dict(status='PASS',workload=workload,profile_regions=1,representatives=1,
                  unique_w_checkpoints=1,warmup_regions=0,weight_sum=1.0,max_weight=1.0,
                  targets=str(output/'looppoint.targets.tsv'),representative_map=meta,
                  clustering='identity_single_region; full covered ROI, no sampling reduction',
                  source_profile_sha256=sha(profile))
    dump(output/'summary.json',result)
    return result
