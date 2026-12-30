"""LoopPoint-owned BBV and W/S/E semantics. SimPoint supplies only raw clusters."""
from collections import Counter
import gzip
import json
import math
import re

from lp_pipeline.files import dump


def marker(record):
    kind = record.get('kind', 'pc')
    hart = record.get('hart')
    if type(hart) is not int or hart not in (0, 1) or kind not in ('pc', 'taken'):
        raise ValueError('unsupported LoopPoint hart or trigger')
    result = dict(source_hart=hart, kind=kind)
    for prefix in (('', 'branch_') if kind == 'taken' else ('',)):
        pc, count = record.get(prefix+'pc'), record.get(prefix+'count')
        if type(pc) not in (str, int) or type(count) not in (str, int):
            raise ValueError('missing PC/count marker')
        pc = int(pc, 0) if isinstance(pc, str) else pc
        if not 0 <= pc < 2**64 or int(count) <= 0:
            raise ValueError('invalid RV64 PC/count marker')
        result[prefix+'pc'] = hex(pc)
        result[prefix+'count'] = str(int(count))
    return result


def read_profile(path):
    rows, footer = [], None
    with path.open() as stream:
        for line in stream:
            if not line.strip():
                continue
            if footer is not None:
                raise ValueError('records after completed profile')
            row = json.loads(line)
            if row['type'] == 'complete':
                footer = row
            elif row['type'] == 'region':
                if type(row['index']) is not int or row['index'] != len(rows):
                    raise ValueError('non-contiguous region indices')
                work = row['work']
                raw = row.get('raw_work', work)
                for counts in (work, raw, row.get('excluded_work', [0, 0])):
                    if len(counts) != 2 or any(type(n) is not int or n < 0 for n in counts):
                        raise ValueError('invalid per-hart instruction count')
                excluded = [a-b for a,b in zip(raw, work)]
                if min(excluded) < 0 or row.get('excluded_work', excluded) != excluded:
                    raise ValueError('inconsistent filtered work')
                observed = [0, 0]
                for feature, n in row['bbv'].items():
                    match = re.fullmatch(r'hart([01]):0x[0-9a-f]+', feature)
                    if not match or type(n) is not int or n <= 0:
                        raise ValueError('invalid filtered BBV entry')
                    observed[int(match[1])] += n
                if observed != work or not sum(work):
                    raise ValueError('per-hart BBV does not reconcile to effective work')
                # Keep only fields consumed by the middle stage, not the raw BBV copies.
                rows.append(dict(index=row['index'], start=marker(row['start']), end=marker(row['end']),
                                 work=work, raw=raw, bbv=row['bbv'], fingerprint=row.get('fingerprint')))
    if not rows or not footer or footer.get('roi_end_seen') is not True or footer.get('unmapped_instructions', 0):
        raise ValueError('incomplete ROI or unmapped work')
    for key in ('pre_region_work','post_region_work','regions','work','raw_work','total_work','filtered_total_work'):
        if key in footer and (type(footer[key]) is not int or footer[key] < 0):
            raise ValueError('invalid profile counters')
    work = sum(sum(r['work']) for r in rows)
    raw = sum(sum(r['raw']) for r in rows)
    extra = footer.get('pre_region_work', 0) + footer.get('post_region_work', 0)
    if (footer.get('regions') != len(rows) or footer.get('work') != work or
            footer.get('raw_work', raw) != raw or footer.get('total_work', raw+extra) != raw+extra or
            not work <= footer.get('filtered_total_work', work) <= work+extra):
        raise ValueError('inconsistent region totals')
    return rows, footer


def export_bbv(rows, directory):
    features = sorted({key for row in rows for key in row['bbv']})
    ids = {key:i for i,key in enumerate(features, 1)}
    dump(directory/'feature-map.json', ids)
    with (directory/'simpoint_bbv.gz').open('wb') as file:
        with gzip.GzipFile(filename='', fileobj=file, mode='wb', mtime=0) as gz:
            for row in rows:
                vector = ''.join(f':{ids[k]}:{n} ' for k,n in sorted(row['bbv'].items()))
                gz.write(f'T{vector}\n'.encode('ascii'))
            # Match the historical text writer's sync flush, including gzip bytes.
            gz.flush()


def _pairs(path):
    for line in path.read_text().splitlines():
        if line.strip():
            a,b = line.split()
            yield a,b


def target_key(item):
    w = item.get('warmup', item['simulation'])['start']
    prefix = 'branch_' if w['kind']=='taken' else ''
    return w[prefix+'pc'], w[prefix+'count'], w['kind']


def representatives(rows, directory, warmup):
    """Reconcile centroid membership and interval weights before computing work weights."""
    labels = []
    for label,distance in _pairs(directory/'labels0'):
        if int(label) < 0 or not math.isfinite(float(distance)) or float(distance) < 0:
            raise ValueError('invalid cluster label/distance')
        labels.append(int(label))
    if len(labels) != len(rows):
        raise ValueError('SimPoint must label every region')
    sizes = Counter(labels)
    weights, points = {}, {}
    for weight,label in _pairs(directory/'weights0'):
        c = int(label)
        if (c in weights or c not in sizes or not 0 < float(weight) <= 1 or
                not math.isclose(float(weight), sizes[c]/len(rows), abs_tol=1e-5)):
            raise ValueError('invalid SimPoint interval weight')
        weights[c] = float(weight)
    for point,label in _pairs(directory/'simpoints0'):
        i,c = int(point),int(label)
        if c in points or not 0 <= i < len(rows) or labels[i] != c:
            raise ValueError('invalid representative or cluster membership')
        points[c] = i
    if points.keys()!=sizes.keys() or weights.keys()!=sizes.keys() or abs(sum(weights.values())-1)>1e-5:
        raise ValueError('incomplete SimPoint cluster coverage')
    work = [sum(row['work']) for row in rows]
    totals = Counter()
    for c,n in zip(labels,work):
        totals[c] += n
    total = sum(work)
    metadata, targets = {}, {}
    for c,i in sorted(points.items()):
        row = rows[i]
        count = min(i,warmup)
        item = dict(simulation=dict(start=row['start'], end=row['end']), profile_index=i,
                    simpoint_cluster=c, simpoint_weight=weights[c], weight_basis='filtered_work',
                    cluster_work=totals[c], cluster_region_count=sizes[c], representative_work=work[i],
                    cluster_weight=totals[c]/total, multiplier=totals[c]/work[i],
                    warmup_region_count=count, feature_fingerprint=row['fingerprint'])
        if count:
            item['warmup'] = dict(start=rows[i-count]['start'], end=row['start'])
        metadata[str(i)] = item
    # Global trigger coordinates, not source hart, define the saved machine state.
    for rid in sorted(metadata, key=int):
        item = metadata[rid]
        item['checkpoint_region'] = targets.setdefault(target_key(item), rid)
    return metadata, targets


def publish(rows, footer, directory, warmup):
    metadata, targets = representatives(rows, directory, warmup)
    dump(directory/'looppoint.json', metadata)
    with (directory/'looppoint.targets.tsv').open('w') as out:
        for trigger,rid in targets.items():
            print(rid,*trigger,sep='\t',file=out)
    work,raw = ([sum(r[key][h] for r in rows) for h in (0,1)] for key in ('work','raw'))
    pre,post = footer.get('pre_region_work',0),footer.get('post_region_work',0)
    total = sum(raw)+pre+post
    report = dict(profile_region_count=len(rows), per_hart_work=work, raw_per_hart_work=raw,
                  excluded_per_hart_work=[a-b for a,b in zip(raw,work)], total_work=total,
                  pre_region_work=pre, post_region_work=post, raw_profile_coverage=sum(raw)/total,
                  excluded_synchronization_ranges=[], weight_basis='filtered_work',
                  simpoint_weight_basis='region_count', representatives=[
                      dict(region=int(k),profile_index=int(k),cluster=v['simpoint_cluster'],
                           weight=v['cluster_weight'],multiplier=v['multiplier'])
                      for k,v in sorted(metadata.items(),key=lambda pair:int(pair[0]))])
    dump(directory/'looppoint-profile-report.json', report)
    return metadata
