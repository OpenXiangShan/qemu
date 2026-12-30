"""Replay original compile commands into isolated outputs, exporting full IR."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import hashlib
import json
import subprocess
import sys

BASE = Path('/nfs/home/zhengzhongqiang/WorkL3Prefetch')
ROOT = BASE / 'looppoint-experiments/20261128-compiler-ir-v1'
OUT = Path(__file__).resolve().parent
CODE = BASE / 'worktrees/qemu-looppoint-gem5-backedge/experiments/looppoint-header'
sys.path.insert(0, str(CODE))
from lp_pipeline.legacy.compiler_ir import allocated_sections

WORKLOADS = 'barnes cholesky fft fmm lu_cb lu_ncb ocean_cp ocean_ncp radiosity radix raytrace volrend water_nsquared water_spatial'.split()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def dump(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + '\n')


def run(workload):
    previous = json.loads((ROOT / 'evidence-v4' / workload / 'manifest.json').read_text())
    plugin = OUT / 'full_ir.so'
    dest = OUT / 'full-ir-v4' / workload
    dest.mkdir(parents=True, exist_ok=False)
    assert sha(previous['binary']) == previous['binary_sha256']
    artifacts = []
    for index, old in enumerate(previous['artifacts']):
        old_ir = Path(old['ir'])
        assert sha(old_ir) == old['sha256']
        assert sha(old['source']) == old['source_sha256']
        assert sha(old['original_object']) == old['original_object_sha256']
        original_command = json.loads((old_ir.parent / 'command.json').read_text())
        args = []
        skip = False
        for word in original_command['argv']:
            if skip:
                skip = False
                continue
            if word == '-o':
                skip = True
                continue
            if word.startswith(('-fplugin=', '-fplugin-arg-', '-fdump-')):
                continue
            args.append(word)
        # Historical include directories were deleted. Only use surviving
        # headers with a mandatory final object-equivalence check below.
        supplements = [BASE / 'looppoint-experiments/20261202-roi-provenance-audit/upstream/parsec_hooks/src/include']
        if workload == 'volrend':
            supplements.append(Path(old['source']).parent / 'libtiff')
        args += ['-I' + str(p) for p in supplements]
        tu = dest / f'{index:03d}-{Path(old["source"]).stem}'
        tu.mkdir()
        obj, program = tu / 'observation.o', tu / 'program.jsonl'
        args += ['-o', str(obj), '-fplugin=' + str(plugin),
                 '-fplugin-arg-full_ir-output=' + str(program)]
        dump(tu / 'command.json', {'argv': args, 'cwd': original_command['cwd'],
            'include_repair': [str(p) for p in supplements],
            'include_repair_headers': {str(p): sha(p) for d in supplements for p in d.glob('*.h')}})
        with (tu / 'compiler.log').open('w') as stream:
            subprocess.run(args, cwd=original_command['cwd'], stdout=stream,
                           stderr=subprocess.STDOUT, check=True)
        assert allocated_sections(obj) == allocated_sections(old['original_object']), str(obj)
        functions = [json.loads(line) for line in program.read_text().splitlines()]
        byname = {f['function']: f for f in functions}
        for line in old_ir.read_text().splitlines():
            loop = json.loads(line)
            assert loop['function'] in byname, loop['function']
            blocks = {b['index'] for b in byname[loop['function']]['blocks']}
            assert set(loop['blocks']) <= blocks, (loop['function'], loop['blocks'])
        artifacts.append({'old_ir': str(old_ir), 'old_ir_sha256': old['sha256'],
            'source': old['source'], 'source_sha256': old['source_sha256'],
            'program': str(program), 'program_sha256': sha(program),
            'original_object': old['original_object'], 'original_object_sha256': sha(old['original_object']),
            'observation_object': str(obj), 'observation_object_sha256': sha(obj),
            'allocated_sections_relocations_symbols_equal': True,
            'function_count': len(functions)})
    result = {'workload': workload, 'status': 'OBSERVATION_OBJECT_EQUIVALENCE_PASS',
        'plugin_sha256': sha(plugin), 'plugin_source_sha256': sha(OUT / 'full_ir.cc'),
        'binary': previous['binary'], 'binary_sha256': previous['binary_sha256'],
        'previous_manifest_sha256': sha(ROOT / 'evidence-v4' / workload / 'manifest.json'),
        'artifacts': artifacts}
    dump(dest / 'manifest.json', result)
    return {'workload': workload, 'translation_units': len(artifacts), 'status': result['status']}


if __name__ == '__main__':
    results = []
    with ThreadPoolExecutor(max_workers=len(WORKLOADS)) as pool:
        tasks = {pool.submit(run, w): w for w in WORKLOADS}
        for task in as_completed(tasks):
            result = task.result()
            results.append(result)
            print(json.dumps(result), flush=True)
    dump(OUT / 'collection-summary.json', sorted(results, key=lambda x: x['workload']))
