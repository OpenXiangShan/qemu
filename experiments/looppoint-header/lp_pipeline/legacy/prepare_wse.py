"""Prepare header-only WSE configs from matching checkpoint PC-count baselines."""
import argparse
import hashlib
import json
from pathlib import Path


def apply_w_override(rep,override):
    marker=override.get('W',{})
    if marker.get('kind')!='pc' or not marker.get('pc') or 'count' not in marker:
        raise ValueError('W override must use plain PC/count markers')
    updated=json.loads(json.dumps(rep))
    updated['checkpoint_region']=str(override['checkpoint_region'])
    updated.setdefault('warmup',{})['start']=marker
    updated['_checkpoint_override']=override
    return updated


def profile_work_expectations(rows,w,s,e):
    # Hart is an observation, not a semantic thread identity. Counts are global.
    def equal(a,b):
        return int(str(a['pc']),0)==int(str(b['pc']),0) and int(str(a['count']),0)==int(str(b['count']),0)
    starts=[i for i,r in enumerate(rows) if equal(r['start'],s)]
    if len(starts)!=1:return {}
    i=starts[0];ends=[j for j,r in enumerate(rows) if j>=i and equal(r['end'],e)]
    result={}
    if len(ends)==1:result['expected_measurement_effective']=sum(sum(r['work']) for r in rows[i:ends[0]+1])
    origins=[j for j,r in enumerate(rows) if j<=i and equal(r['start'],w)]
    if len(origins)==1:result['expected_warmup_effective']=sum(sum(r['work']) for r in rows[origins[0]:i])
    return result


def prepare(root,workload='ocean_cp',effective_diagnostics=False):
    meta=json.loads((root/'clusters'/workload/'looppoint.json').read_text())
    out=root/'wse-configs'/workload; out.mkdir(parents=True,exist_ok=False)
    maps=json.loads((root/'maps'/workload/'map-summary.json').read_text())
    override_path=root/'w-overrides'/f'{workload}.json'
    overrides=json.loads(override_path.read_text()) if override_path.exists() else {}
    profile=[]
    profile_path=root/'profiles'/workload/'profile/looppoint-regions.jsonl'
    if profile_path.exists():
        with profile_path.open() as stream:
            for line in stream:
                r=json.loads(line)
                if r.get('type')=='region':profile.append({k:r[k] for k in ('start','end','work')})
    records=[]
    for key,original in meta.items():
        override=overrides.get(key)
        rep=apply_w_override(original,override) if override else original
        rid=rep['checkpoint_region']
        work=root/'checkpoints'/workload/rid
        if override:
            cp=Path(override['checkpoint']).resolve()
            if not cp.is_file():raise FileNotFoundError(f'W override checkpoint missing: {cp}')
            if override.get('checkpoint_sha256') and hashlib.sha256(cp.read_bytes()).hexdigest()!=override['checkpoint_sha256']:
                raise ValueError('W override checkpoint hash mismatch')
        else:
            generation=json.loads((work/'generation-result.json').read_text())
            cp=Path(generation['checkpoint'])
        counts=json.loads(Path(str(cp)+'.markers.json').read_text())['pc_counts']
        w=rep.get('warmup',{}).get('start',rep['simulation']['start'])
        s,e=rep['simulation']['start'],rep['simulation']['end']
        if any(p['kind']!='pc' for p in (w,s,e)):
            raise ValueError('non-header marker cannot use this WSE pipeline')
        for label,p in (('W',w),('S',s),('E',e)):
            baseline=int(counts.get(p['pc'],0))
            if baseline>int(p['count'])-1 or (label=='W' and baseline!=int(p['count'])-1):
                raise ValueError(f'region {key}: {label} target already passed at checkpoint')
        if s['pc']==e['pc'] and int(e['count'])<=int(s['count']):
            raise ValueError('same-PC S/E counts not increasing')
        case=out/key; case.mkdir()
        config={'version':2,'region':int(key),'app_begin':maps['app_begin'],
                'app_end':maps['app_end'],'warmup_regions':rep['warmup_region_count'],
                'start_pc':s['pc'],'start_baseline':counts.get(s['pc'],0),
                'start_count':s['count'],'start_target':'0x0','start_kind':'pc',
                'end_pc':e['pc'],'end_baseline':counts.get(e['pc'],0),
                'end_count':e['count'],'end_target':'0x0','end_kind':'pc',
                'output':str(case/'region-end.json')}
        config.update(profile_work_expectations(profile,w,s,e))
        if effective_diagnostics:
            config.update(version=3,effective_diagnostics=1,effective_exclude_ranges=str(root/'maps'/workload/'sync-ranges.tsv'))
        (case/'region.cfg').write_text(''.join(f'{k} {v}\n' for k,v in config.items()))
        record={'representative':key,'checkpoint':str(cp),'W':w,'S':s,'E':e,
                'boundary_mode':'loop-header','cluster_weight':rep['cluster_weight'],
                'multiplier':rep['multiplier'],'region_config':config,
                'config_validated':True,'emu_executed':False,'w_override':override}
        (case/'representative.json').write_text(json.dumps(record,indent=2)+'\n')
        records.append(record)
    summary={'status':'CONFIG_PASS','representatives':len(records),'records':records,
             'emu_executed':False,'performance_accuracy_validated':False,'w_overrides':overrides}
    (out/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    print(json.dumps({k:v for k,v in summary.items() if k!='records'},indent=2))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--workload',default='ocean_cp')
    p.add_argument('--effective-diagnostics',action='store_true',help='opt-in metrics-v3 EMU filtered-work diagnostics; requires rebuilt v3 EMU')
    args=p.parse_args(); prepare(args.root.resolve(),args.workload,args.effective_diagnostics)
