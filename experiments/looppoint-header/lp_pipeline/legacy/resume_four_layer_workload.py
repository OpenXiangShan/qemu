#!/usr/bin/env python3
"""Resume one incomplete workload after its prior controller and raw run exit."""
import argparse
import os
from pathlib import Path
import time
from lp_pipeline.legacy.run_four_layer_batch import workload, load, dump, cluster_profiles


def process_matches(pid, needle):
    try:
        return needle in Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\0',b' ').decode()
    except FileNotFoundError:
        return False


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--workload',required=True);p.add_argument('--wait-pid',type=int);a=p.parse_args()
    out=a.root/'resume-status'/f'{a.workload}.json'
    if a.wait_pid:
        while process_matches(a.wait_pid,'run_four_layer_batch.py'):
            dump(out,{'status':'WAIT_PRIOR_CONTROLLER','pid':os.getpid(),'waiting_pid':a.wait_pid})
            time.sleep(15)
    # An independently launched second raw experiment has its own controller.
    external=a.root/f'parallel-{a.workload}-rep1.pid'
    if external.exists():
        pid=int(external.read_text())
        while process_matches(pid,f'parallel-{a.workload}-rep1.py'):
            dump(out,{'status':'WAIT_SECOND_UNFILTERED_RUN','pid':os.getpid(),'waiting_pid':pid})
            time.sleep(15)
    if (a.root/'clusters'/a.workload/'summary.json').exists():
        dump(out,{'status':'ALREADY_CLUSTERED'});return
    # A failed/nonempty profile must be investigated rather than overwritten.
    cluster_profiles.PROFILE_ROOT=a.root/'profiles';cluster_profiles.CLUSTER_ROOT=a.root/'clusters'
    result=workload(a.root,a.workload);dump(out,result)
    if result['status']=='FAIL':raise SystemExit(1)
    dump(a.root/'awaiting-review'/f'{a.workload}.json',{'status':'WAIT_READ_ONLY_AI_REVIEW','bundle':str(a.root/'review-bundles'/f'{a.workload}.json')})
if __name__=='__main__':main()
