"""Preview merged same-header intervals; never rewrite points or old weights."""
import argparse
from collections import Counter
import json
from pathlib import Path

def number(x):return int(str(x),0)

def propose(regions,index,headers,max_span=8):
    headers={number(x) for x in headers}
    candidates=[]
    for left in range(len(regions)):
        if regions[left]['index']>index:break
        for right in range(left,min(len(regions),left+max_span)):
            if not regions[left]['index']<=index<=regions[right]['index']:continue
            chunk=regions[left:right+1];start=chunk[0]['start'];end=chunk[-1]['end']
            if start.get('kind')!='pc' or end.get('kind')!='pc':continue
            if number(start['pc'])!=number(end['pc']) or number(start['pc']) not in headers:continue
            if number(end['count'])<=number(start['count']):continue
            if any(a['end']!=b['start'] or b['index']!=a['index']+1 for a,b in zip(chunk,chunk[1:])):continue
            vec=Counter()
            for r in chunk:vec.update(r['bbv'])
            work=[sum(r['work'][h] for r in chunk) for h in (0,1)]
            candidates.append({'status':'UNVALIDATED_CANDIDATE','validated':False,
                'requires_reclustering':True,'old_multiplier_reusable':False,
                'reason':'same global PC with increasing count guarantees marker ordering if reachable; semantic work is unproven',
                'start':start,'end':end,'origin_regions':[r['index'] for r in chunk],
                'work':work,'raw_work':[sum(r['raw_work'][h] for r in chunk) for h in (0,1)],
                'bbv':dict(vec),'effective_work':sum(work)})
    return sorted(candidates,key=lambda x:(len(x['origin_regions']),x['effective_work'],x['origin_regions'][0]))

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True);p.add_argument('--workload',required=True)
    p.add_argument('--representative',type=int,required=True);p.add_argument('--max-span',type=int,default=8)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--allowed-header-file',type=Path)
    a=p.parse_args()
    if a.max_span<1:raise ValueError('max span must be positive')
    rows=[]
    for line in (a.root/'profiles'/a.workload/'profile/looppoint-regions.jsonl').open():
        r=json.loads(line)
        if r.get('type')=='region' and abs(r['index']-a.representative)<a.max_span:rows.append(r)
    maps=json.loads((a.root/'maps'/a.workload/'map-summary.json').read_text())
    headers={r['header_pc'] for r in maps['loop_headers']}
    if a.allowed_header_file:headers&={l.strip().split()[0] for l in a.allowed_header_file.read_text().splitlines() if l.strip() and not l.startswith('#')}
    values=propose(rows,a.representative,headers,a.max_span)
    # Existing output is never replaced by a new candidate scan.
    with a.output.open('x') as f:json.dump({'workload':a.workload,'original_representative':a.representative,
        'scope':'offline preview only; no replay executed, no checkpoint/library changed',
        'candidates':values},f,indent=2);f.write('\n')
    print(json.dumps({'candidates':len(values),'output':str(a.output),'validated':False}))

if __name__=='__main__':main()
