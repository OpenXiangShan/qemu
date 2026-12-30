#!/usr/bin/env python3
"""Wait for the earlier endpoint-only batch before running context diagnostics."""
import argparse
import time
from pathlib import Path
from lp_pipeline.legacy.run_reviewed_checkpoints import run_workload
from lp_pipeline.legacy.run_four_layer_batch import load,dump


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--workload',required=True);a=p.parse_args()
    receipt=a.root/'checkpoint-workloads'/f'{a.workload}.json'
    while not receipt.exists():time.sleep(15)
    old=load(receipt)
    if old['status']=='FAIL':raise ValueError('earlier checkpoint stage failed: '+str(old))
    if old.get('context_filtered_work_replay')=='MEASURED_WITH_SHARED_OPERATION_OBSERVER':return
    result=run_workload(a.root,a.workload)
    dump(a.root/'context-followup'/f'{a.workload}.json',result)
    if result['status']=='FAIL':raise SystemExit(1)
if __name__=='__main__':main()
