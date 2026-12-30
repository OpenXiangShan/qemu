"""Ensure sampled W/S/E use admitted final-map marks before saving any state."""
def check_sample_markers(metadata, marks, filter_text, roi_begin, roi_end):
    ranges=[]
    for line in filter_text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):continue
        a,b=line.split();ranges.append((int(a,0),int(b,0)))
    bypc={}
    for row in marks['candidates']:bypc.setdefault(int(row['pc'],0),[]).append(row)
    roi={int(roi_begin,0),int(roi_end,0)};checked=[]
    for rid,record in metadata.items():
        endpoints={'W':record.get('warmup',{}).get('start',record['simulation']['start']),
                   'S':record['simulation']['start'],'E':record['simulation']['end']}
        for name,endpoint in endpoints.items():
            pc=int(endpoint['pc'],0);sites=bypc.get(pc,[])
            if any(row['type']=='LOOP_HEAD' for row in sites) and any(a<=pc<b for a,b in ranges):
                raise ValueError(f'{rid} {name}: filtered loop header {pc:#x}')
            if pc not in roi and not sites:raise ValueError(f'{rid} {name}: {pc:#x} not in final mark map')
            checked.append({'representative':rid,'endpoint':name,'pc':hex(pc)})
    return {'status':'PASS','checked':checked,'meaning':'final map admission only; no stability or replay correctness claim'}
