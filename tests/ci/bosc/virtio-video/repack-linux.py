#!/usr/bin/env python3
"""Pair a newly built QEMU with immutable, hash-verified Linux guest inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('baseline', 'qemu', 'library', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    baseline = args.baseline.resolve()
    output = args.output.resolve()
    original = json.loads((baseline / 'provenance.json').read_text())
    # Verify the complete baseline manifest, including the old host executable,
    # before retaining its unchanged guest inputs. Never reuse baseline logs.
    for name, info in original['inputs'].items():
        if Path(name).name != name:
            raise RuntimeError('invalid input manifest name: ' + name)
        if digest(baseline / 'inputs' / name) != info['sha256']:
            raise RuntimeError('baseline checksum mismatch: ' + name)
    output.mkdir(parents=True, exist_ok=False)
    inputs = output / 'inputs'
    inputs.mkdir()
    for name in original['inputs']:
        if name != 'qemu-system-riscv64':
            subprocess.run(['cp', '--sparse=always', str(baseline / 'inputs' / name),
                            str(inputs / name)], check=True)
    subprocess.run(['cp', str(args.qemu.resolve()), str(inputs / 'qemu-system-riscv64')], check=True)
    subprocess.run(['strip', '--strip-debug', str(inputs / 'qemu-system-riscv64')], check=True)
    qemu_source = Path(__file__).resolve().parents[4]
    repositories = {}
    for name, path in (('qemu', qemu_source), ('my-virtio-lib', args.library.resolve())):
        repositories[name] = {
            'commit': subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip(),
            'status': subprocess.check_output(['git', '-C', str(path), 'status', '--short'], text=True),
        }
    manifest = {path.name: {'size': path.stat().st_size, 'sha256': digest(path)}
                for path in sorted(inputs.iterdir())}
    provenance = {
        'host_repositories': repositories,
        'guest_inputs': 'unchanged, verified against the recorded baseline manifest',
        'baseline_provenance': original,
        'inputs': manifest,
        'repack_script_sha256': digest(Path(__file__)),
    }
    (output / 'provenance.json').write_text(json.dumps(provenance, indent=2) + '\n')
    (output / 'SHA256SUMS').write_text(''.join(
        info['sha256'] + '  inputs/' + name + '\n' for name, info in manifest.items()))
    print('VIDEO_LINUX_REPACK_PASS ' + str(output))


if __name__ == '__main__':
    main()
