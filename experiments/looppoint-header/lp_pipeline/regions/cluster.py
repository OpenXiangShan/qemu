"""QEMU exports audited BBVs and consumes bound SimPoint results; never launches Minjie."""
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from lp_pipeline.files import dump, load, sha
from lp_pipeline.regions.metadata import read_profile, export_bbv, publish
from single_region_cluster import cluster_single_region

INPUTS = ('simpoint_bbv.gz','feature-map.json')
OUTPUTS = ('simpoints0','weights0','labels0')


def _hashes(folder, names):
    return {name:sha(folder/name) for name in names}


def prepare_cluster(root, workload, profile, warmup):
    """Return a controller request on first export, or None after verified publication."""
    if type(warmup) is not int or warmup < 0:
        raise ValueError('invalid number of warmup regions')
    data = root/'cluster-data'/workload
    inputs, results = data/'inputs', data/'simpoint'
    cluster = root/'clusters'/workload
    receipt = cluster.parent/f'{workload}.receipt.json'
    identity = dict(workload=workload,source_profile_sha256=sha(profile),warmup_regions=warmup)
    if receipt.is_file():
        saved = load(receipt)
        files = saved.get('outputs',{})
        if (any(saved.get(k)!=v for k,v in identity.items()) or
                not all(str(cluster/name) in files for name in ('looppoint.json','looppoint.targets.tsv')) or
                any(sha(p)!=digest for p,digest in files.items())):
            raise ValueError('cluster contract or evidence changed')
        return None
    rows,footer = read_profile(profile)
    cluster.parent.mkdir(parents=True,exist_ok=True)
    if cluster.exists():
        raise ValueError('refusing unbound cluster directory')
    evidence = []
    if len(rows)>1:
        data.mkdir(parents=True,exist_ok=True)
        if not inputs.exists():
            with TemporaryDirectory(dir=data) as tmp:
                folder = Path(tmp)
                export_bbv(rows,folder)
                dump(folder/'receipt.json',dict(**identity,regions=len(rows),outputs=_hashes(folder,INPUTS)))
                folder.rename(inputs)
        expected = dict(**identity,regions=len(rows),outputs=_hashes(inputs,INPUTS))
        if load(inputs/'receipt.json')!=expected or sha(profile)!=identity['source_profile_sha256']:
            raise ValueError('BBV input no longer matches canonical profile')
        digest = sha(inputs/'receipt.json')
        if not results.exists():
            return dict(status='CLUSTER_INPUT_READY',workload=workload,regions=len(rows),input_sha256=digest)
        result = load(results/'receipt.json')
        if (result.get('workload')!=workload or result.get('status')!='SIMPOINT_FINISHED' or
                result.get('input_sha256')!=digest or result.get('bbv_sha256')!=expected['outputs']['simpoint_bbv.gz'] or
                result.get('outputs')!=_hashes(results,OUTPUTS)):
            raise ValueError('stale or incomplete SimPoint results')
        evidence = [folder/name for folder,names in ((inputs,INPUTS),(results,OUTPUTS))
                    for name in (*names,'receipt.json')]
    # Invalid labels, weights or markers must never expose a partial target file.
    with TemporaryDirectory(dir=cluster.parent) as tmp:
        folder = Path(tmp)/'publish'
        if len(rows)==1:
            summary = cluster_single_region(profile,folder,workload)
            summary['targets'] = str(cluster/'looppoint.targets.tsv')
            dump(folder/'summary.json',summary)
        else:
            folder.mkdir()
            for source,names in ((inputs,INPUTS),(results,OUTPUTS)):
                for name in names:
                    shutil.copyfile(source/name,folder/name)
            if _hashes(folder,OUTPUTS)!=result['outputs'] or _hashes(folder,INPUTS)!=expected['outputs']:
                raise ValueError('cluster exchange changed during import')
            shutil.copyfile(profile,folder/'looppoint-regions.jsonl')
            publish(rows,footer,folder,warmup)
        if sha(folder/'looppoint-regions.jsonl')!=identity['source_profile_sha256']:
            raise ValueError('canonical profile changed during clustering')
        folder.rename(cluster)
    evidence.extend(cluster.iterdir())
    dump(receipt,dict(**identity,outputs={str(p):sha(p) for p in evidence}))
    return None
