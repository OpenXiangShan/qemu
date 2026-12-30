#!/usr/bin/env python3
"""Functional GCPT restore test in QEMU; never a performance/ROI accuracy test."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import subprocess

PASS = 'LOCK_FIXTURE_PASS owner=1 waiter=1 result=42 iterations=200000'


def run(command, root, name, timeout=30):
    (root / f'{name}.command.json').write_text(json.dumps(command, indent=2) + '\n')
    with (root / f'{name}.out').open('w') as out, (root / f'{name}.err').open('w') as err:
        result = subprocess.run(command, stdout=out, stderr=err, timeout=timeout)
    text = (root / f'{name}.out').read_text()
    if result.returncode:
        raise RuntimeError(f'{name} exited {result.returncode}: see {root}')
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, required=True)
    parser.add_argument('--restorer', type=Path, required=True,
                        help='LibCheckpoint dual_core prefix, UART 0x310b0000')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if (root / 'result.json').exists():
        raise ValueError('choose a new output directory; preserve prior evidence')
    guest = Path(__file__).resolve().parent / 'guest'
    run(['riscv64-linux-gnu-gcc', '-march=rv64gc', '-mabi=lp64d',
         '-mcmodel=medany', '-O2', '-g', '-ffreestanding', '-fno-pie',
         '-fno-stack-protector', '-nostdlib', '-static', '-Wl,--build-id=none',
         f'-Wl,-T,{guest / "link.ld"}', str(guest / 'start.S'),
         str(guest / 'lock.c'), '-o', str(root / 'lock.elf')], root, 'compile')
    run(['riscv64-linux-gnu-objcopy', '-O', 'binary', str(root / 'lock.elf'),
         str(root / 'lock.bin')], root, 'objcopy')
    nm = subprocess.check_output(['riscv64-linux-gnu-nm', '-n',
                                   str(root / 'lock.elf')], text=True)
    (root / 'symbols.txt').write_text(nm)
    symbols = {parts[2]: int(parts[0], 16) for line in nm.splitlines()
               if len(parts := line.split()) == 3}
    marker = symbols['owner_marker']
    disassembly = subprocess.check_output(
        ['riscv64-linux-gnu-objdump', '-d', str(root / 'lock.elf')], text=True)
    import re
    branch_match = re.search(
        r'^\s*([0-9a-f]+):.*\b(?:bnez|beqz|bne|beq)\b.*<owner_marker>',
        disassembly, re.MULTILINE)
    if not branch_match:
        raise AssertionError('could not find owner loop backward-branch marker')
    branch_marker = int(branch_match.group(1), 16)
    base = [str(args.qemu.resolve()), '-m', '64M', '-smp', '2',
            '-cpu', 'rv64,v=false,h=false,smstateen=true',
            '-nographic', '-monitor', 'none']
    baseline = run(base + ['-M', 'nemu', '-bios', str(root / 'lock.bin')],
                   root, 'baseline')
    if PASS not in baseline or 'Hit BAD TRAP' in baseline:
        raise AssertionError('baseline did not complete correctly')
    targets = root / 'targets.tsv'
    counts = [100, 1000]
    targets.write_text(''.join(f'{i}\t{branch_marker:#x}\t{count}\ttaken\n'
                               for i, count in enumerate(counts)))
    machine = (f'nemu,workload=lock,output-base-dir={root},config-name=cpt,'
               f'checkpoint-mode=LoopPointCheckpoint,looppoint-targets={targets}')
    # A busy arrival barrier requires a host thread for each vCPU.
    with (root / 'single-thread-rejection.out').open('w') as out, \
            (root / 'single-thread-rejection.err').open('w') as err:
        rejected = subprocess.run(base + ['-M', machine, '-bios', str(root / 'lock.bin'),
                                          '-accel', 'tcg,thread=single'],
                                  stdout=out, stderr=err, timeout=5)
    if (rejected.returncode == 0 or 'requires MTTCG' not in
            (root / 'single-thread-rejection.err').read_text()):
        raise AssertionError('single-thread TCG must be rejected before execution')
    run(base + ['-M', machine, '-bios', str(root / 'lock.bin')], root, 'generate')
    snapshots = []
    for region, count in enumerate(counts):
        cpt = root / f'cpt/lock/{region}/_{region}_1.zstd'
        sidecar = cpt.with_name(cpt.name + '.markers.json')
        if not cpt.is_file() or not sidecar.is_file():
            raise AssertionError(f'missing GCPT/sidecar: {cpt}')
        marker_counts = json.loads(sidecar.read_text())['pc_counts']
        if marker_counts.get(f'{branch_marker:#x}') != count:
            raise AssertionError('taken-branch sidecar count was not inclusive')
        if marker_counts.get(f'{marker:#x}') != count:
            raise AssertionError('sidecar marker occurrence is inconsistent')
        data = subprocess.check_output(['zstd', '-dc', str(cpt)])
        if len(data) != 64 * 1024 * 1024:
            raise AssertionError('wrong RAM extent')
        def u64(address):
            return struct.unpack_from('<Q', data, address - 0x80000000)[0]
        harts = []
        for hart in range(2):
            state = 0x80300000 + hart * 0x100000
            harts.append({'hart': hart, 'pc': u64(state + 0xecdb8),
                          'priv': u64(state + 0xecdc0),
                          's2': u64(state + 0xedde0 + 18 * 8)})
            if harts[-1]['s2'] != 0x12345000 + hart or harts[-1]['priv'] != 1:
                raise AssertionError('per-hart register canary/privilege mismatch')
        if harts[0]['pc'] != marker:
            raise AssertionError('owner did not pause at taken branch destination')
        waiting_pc = symbols['waiter_lock'] <= harts[1]['pc'] < symbols['main']
        lock, waiting, result = [u64(symbols[x]) for x in
                                  ('lock_word', 'waiting', 'shared_result')]
        iterations = u64(symbols['owner_iterations'])
        if not waiting_pc or (lock, waiting, result) != (1, 1, 41):
            raise AssertionError('checkpoint was not captured during lock contention')
        if iterations != count:
            raise AssertionError(f'taken-branch count mismatch: {iterations=} vs {count}')
        text = run(base + ['-M', f'nemu,checkpoint={cpt},'
                           f'gcpt-restore={args.restorer.resolve()}'],
                   root, f'restore-{region}')
        if PASS not in text or 'Hit BAD TRAP' in text:
            raise AssertionError(f'restore-{region} did not complete correctly')
        snapshots.append({'region': region, 'marker_count': count,
                          'owner_iterations': iterations, 'harts': harts,
                          'lock': lock, 'waiting': waiting,
                          'shared_result_before': result, 'shared_result_after': 42})
    negative_targets = root / 'non-taken-targets.tsv'
    negative_targets.write_text(f'9\t{branch_marker:#x}\t200000\ttaken\n')
    negative_machine = (
        f'nemu,workload=lock,output-base-dir={root},config-name=negative,'
        f'checkpoint-mode=LoopPointCheckpoint,looppoint-targets={negative_targets}')
    with (root / 'non-taken.out').open('w') as out, \
            (root / 'non-taken.err').open('w') as err:
        subprocess.run(base + ['-M', negative_machine, '-bios', str(root / 'lock.bin')],
                       stdout=out, stderr=err, timeout=15, check=False)
    negative_error = (root / 'non-taken.err').read_text()
    if 'was not reached with the profiled trigger semantics' not in negative_error:
        raise AssertionError('checkpoint accepted a profiled marker that was not taken')
    if (root / 'negative/lock/9/_9_1.zstd').exists():
        raise AssertionError('non-taken marker unexpectedly produced a checkpoint')
    # Negative control: the guest must detect a wrong restored register.
    damaged = bytearray(data)
    struct.pack_into('<Q', damaged, 0x400000 + 0xedde0 + 18 * 8, 0)
    broken = root / 'wrong-register.zstd'
    compressed = subprocess.run(['zstd', '-q', '-c'], input=damaged,
                                 stdout=subprocess.PIPE, check=True).stdout
    broken.write_bytes(compressed)
    text = run(base + ['-M', f'nemu,checkpoint={broken},'
                       f'gcpt-restore={args.restorer.resolve()}'], root, 'negative')
    if 'LOCK_FIXTURE_FAIL' not in text or 'Hit BAD TRAP 99' not in text:
        raise AssertionError('negative control did not detect corrupt hart register')
    result = {'functional_restore': 'pass', 'emu_modified': False,
              'sampling_accuracy': 'not_tested', 'performance': 'not_measured',
              'snapshots': snapshots, 'negative_control': 'pass',
              'non_taken_marker_rejected': True,
              'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
              'restorer_sha256': hashlib.sha256(args.restorer.read_bytes()).hexdigest()}
    (root / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
