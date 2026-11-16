#!/usr/bin/env python3
"""Rerun the previously accepted Linux video cases using a supplied package."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('bundle', 'socket-firmware', 'socket-initrd', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    inputs = args.bundle.resolve() / 'inputs'
    provenance = json.loads((args.bundle / 'provenance.json').read_text())
    for name, info in provenance['inputs'].items():
        if Path(name).name != name:
            raise RuntimeError('invalid manifest name')
        with (inputs / name).open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != info['sha256']:
                raise RuntimeError('bundle checksum mismatch: ' + name)
    args.output.mkdir(parents=True, exist_ok=False)
    tools = Path(__file__).resolve().parent
    summary = {'result': 'FAIL'}
    try:
        subprocess.run([sys.executable, str(tools / 'test-qom.py'),
                        str(inputs / 'qemu-system-riscv64'), str(args.output / 'qom.log')], check=True)
        common = [sys.executable, str(tools / 'run-linux.py'), '--qemu',
                  str(inputs / 'qemu-system-riscv64'), '--image', str(inputs / 'Image')]
        acceptance = args.output / 'acceptance'
        subprocess.run(common + ['--firmware', str(inputs / 'fw_jump.bin'),
                       '--five-inputs', str(inputs), '--pause', '--reset', '--output',
                       str(acceptance)], check=True)
        text = (acceptance / 'uart.log').read_text()
        summary['pixel_frames'] = sum(line.startswith('ABC_RX session=') and
                                      line.endswith('pixel=pass') for line in text.splitlines())
        summary['boots'] = text.count('ABC_FIVE_INPUT_BOOT_PASS')
        summary['suites'] = text.count('ABC_LINUX_SUITE_PASS')
        summary['scenarios'] = text.count('ABC_LINUX_CASE_PASS')
        summary['early_a'] = text.count('ABC_EARLY_A_PASS B_queued=0 input_DQBUF=done')
        summary['binder_tx'] = text.count('ABC_TX_PASS binder_fd_identity=pass ownership=pass')
        summary['binder_encoder'] = text.count('ABC_ENCODER_PASS binder_fd_identity=pass independent_A_B=pass')
        required_faults = ('pending-RX-cancel', 'RX-unbind-pending', 'decode-failure',
                           'TX-reset', 'RX-no-buffer', 'encoder-backpressure', 'encoder-exit',
                           'sender-exit', 'capture-restart', 'capture-unbind', 'sender-SIGKILL')
        summary['fault_cases'] = {name: text.count('ABC_FAULT_PASS case=' + name + ' ')
                                 for name in required_faults}
        report = json.loads((acceptance / 'result.json').read_text())
        if (summary['pixel_frames'] != 640 or summary['boots'] != 2 or summary['suites'] != 2 or
                summary['scenarios'] != 10 or summary['early_a'] != 6 or
                summary['binder_tx'] != 10 or summary['binder_encoder'] != 6 or
                any(count != 2 for count in summary['fault_cases'].values()) or
                report.get('pause_resume') != 'PASS' or report.get('system_reset') != 'PASS'):
            raise RuntimeError('incomplete acceptance evidence')
        summary['socket_faults'] = {}
        for mode in ('bad-ack', 'disconnect', 'timeout', 'pending-cancel'):
            path = args.output / mode
            subprocess.run(common + ['--firmware', str(args.socket_firmware.resolve()),
                           '--initrd', str(args.socket_initrd.resolve()), '--socket-mode', mode,
                           '--output', str(path)], check=True)
            summary['socket_faults'][mode] = json.loads((path / 'result.json').read_text())['result']
        summary['pause_resume'] = summary['system_reset'] = 'PASS'
        summary['result'] = 'PASS'
    finally:
        (args.output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print('VIDEO_PACKAGE_REGRESSION_PASS frames=640 socket_faults=4')


if __name__ == '__main__':
    main()
