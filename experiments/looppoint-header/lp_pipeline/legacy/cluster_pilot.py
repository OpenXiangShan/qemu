"""Cluster audited header profiles without rewriting header markers as branches."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

PIPELINE=Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch/looppoint-experiments/20261118-splash2-riscv-test')
sys.path.insert(0,str(PIPELINE))
import cluster_profiles
from splash2_pipeline import workload_specs
from lp_pipeline.legacy.run_pilot import audit_headers


def cluster(root,workload='ocean_cp'):
    maps=root/'maps'/workload
    audit=audit_headers(root/'profiles'/workload/'profile',maps)
    if audit['header_boundary_audit']['status']!='PASS':
        raise ValueError('header audit failed')
    cluster_profiles.PROFILE_ROOT=root/'profiles'
    cluster_profiles.CLUSTER_ROOT=root/'clusters'
    summary=cluster_profiles.cluster_one(next(x for x in workload_specs(2) if x.name==workload))
    meta=json.loads((root/'clusters'/workload/'looppoint.json').read_text())
    map_data=json.loads((maps/'map-summary.json').read_text())
    headers={r['header_pc'] for r in map_data['loop_headers']}
    all_allowed=headers|{map_data['roi_begin'],map_data['roi_end']}
    for key,rep in meta.items():
        for point in (rep.get('warmup',{}).get('start',rep['simulation']['start']),
                      rep['simulation']['start'],rep['simulation']['end']):
            if point['kind']!='pc' or point['pc'] not in all_allowed:
                raise ValueError(f'cluster {key} changed header marker semantics')
    summary.update(boundary_mode='loop-header',
                   all_wse_plain_header_pc_count=True,
                   header_map_sha256=hashlib.sha256((maps/'map-summary.json').read_bytes()).hexdigest(),
                   roi_checkpoint_representatives=[key for key,rep in meta.items()
                       if rep.get('warmup',{}).get('start',rep['simulation']['start'])['pc']==map_data['roi_begin']])
    (root/'clusters'/workload/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    return summary


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--workload',default='ocean_cp')
    args=p.parse_args()
    result=cluster(args.root.resolve(),args.workload)
    print(json.dumps({k:v for k,v in result.items() if k!='representative_map'},indent=2))
