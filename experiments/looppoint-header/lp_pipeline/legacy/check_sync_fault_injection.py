#!/usr/bin/env python3
"""Run a real QEMU mutant with a helper range removed and context filtering off."""
import argparse
import json
from pathlib import Path
import subprocess
from lp_pipeline.legacy.run_four_layer_batch import operation_gate, dump


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);a=p.parse_args();root=a.root
    reference=root/'apply/radix/rep-000';out=root/'fault-injection/qemu-missing-helper';out.mkdir(parents=True,exist_ok=False)
    evidence=json.loads((root/'final/radix/filter-evidence.json').read_text())['decisions']
    target=next(r for r in evidence if '__pthread_mutex_unlock_usercnt' in r['static_evidence'].get('symbols',[]))
    start,end=int(target['begin'],16),int(target['end'],16)
    ranges=[]
    for line in (root/'final/radix/filter-ranges.tsv').open():
        lo,hi=(int(x,16) for x in line.split())
        if hi<=start or lo>=end:ranges.append((lo,hi));continue
        if lo<start:ranges.append((lo,start))
        if hi>end:ranges.append((end,hi))
    mutant=out/'mutant-filter.tsv';mutant.write_text(''.join(f'{lo:#x}\t{hi:#x}\n' for lo,hi in ranges))
    cmd=json.loads((reference/'command.json').read_text())
    cmd=[x.replace(str(reference/'profile'),str(out/'profile')).replace(str(reference/'runtime-map/sync-ranges.tsv'),str(mutant)).replace('sync-context-apply=true','sync-context-apply=false').replace(str(reference/'uart.log'),str(out/'uart.log')) for x in cmd]
    dump(out/'command.json',cmd)
    with (out/'stdout.log').open('w') as stdout,(out/'stderr.log').open('w') as stderr:
        rc=subprocess.run(cmd,stdout=stdout,stderr=stderr,cwd=out).returncode
    if rc:raise ValueError('mutant QEMU did not complete')
    try:operation_gate(out/'profile',applying=True)
    except ValueError as e:
        if 'left KEEP' not in str(e):raise
        dump(out/'result.json',{'status':'PASS','expected_validation_result':'REJECTED',
             'reason':str(e),'mutation':'removed mutex internal-helper range and disabled context exclusion',
             'production_map_modified':False,'qemu_returncode':rc})
        print((out/'result.json').read_text())
    else:raise ValueError('mutant escaped dynamic validation')
if __name__=='__main__':main()
