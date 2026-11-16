#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import tempfile
import time


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    for name in ('qemu', 'image', 'firmware', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--initrd', type=Path)
    mode.add_argument('--five-inputs', type=Path)
    parser.add_argument('--pause', action='store_true')
    parser.add_argument('--reset', action='store_true')
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--socket-mode', choices=('bad-ack', 'disconnect', 'timeout', 'pending-cancel'))
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    uart = output / 'uart.log'
    stderr = output / 'qemu.log'
    command = [str(args.qemu.resolve()), '-machine',
               ('xiangshan-kunminghu,generated-dtb=off,' if args.five_inputs else
                'xiangshan-kunminghu,generated-dtb=on,') + 'my-virtio-video=on,'
               'my-virtio-devices=video,,video-tx,,video-enc,,video-rx,'
               'my-virtio-video-backend=loop', '-m', '16G' if args.five_inputs else '1G', '-smp', '2',
               '-bios', str(args.firmware.resolve()),
               '-display', 'none', '-serial', 'file:' + str(uart), '-qmp', 'stdio',
               '-S', '-object', 'bosc-video-loopback,id=loop']
    inputs = {name: getattr(args, name) for name in ('qemu', 'image', 'firmware')}
    fixture = None
    fixture_log = None
    socket_directory = None
    if args.socket_mode:
        if args.five_inputs or args.pause or args.reset:
            parser.error('socket fault runs require --initrd and do not use --pause')
        socket_directory = tempfile.TemporaryDirectory(prefix='abc-video-')
        socket_path = Path(socket_directory.name) / 'fault.sock'
        fixture_log = (output / 'socket-fixture.log').open('wb')
        fixture = subprocess.Popen([
            sys.executable, str(Path(__file__).with_name('socket-fault.py')), '--socket',
            str(socket_path), '--mode', args.socket_mode], stdout=fixture_log, stderr=fixture_log)
        deadline = time.monotonic() + 5
        while not socket_path.exists():
            if fixture.poll() is not None or time.monotonic() >= deadline:
                if fixture.poll() is None:
                    fixture.terminate()
                    fixture.wait(timeout=5)
                fixture_log.close()
                socket_directory.cleanup()
                raise RuntimeError('socket fixture failed to start')
            time.sleep(0.01)
        command[-1] += ',socket-path=' + str(socket_path)
    if args.five_inputs:
        for name, filename, address in (('image', None, '0x80400000'),
                                        ('rootfs', 'rootfs.ext4', '0x3c0000000'),
                                        ('workload', 'workload.ext4', '0x3e0000000'),
                                        ('trigger', 'trigger.info', '0x90000000')):
            path = args.five_inputs / filename if filename else args.image
            inputs[name] = path
            command.extend(['-device', 'loader,file=' + str(path.resolve()) + ',addr=' + address])
        inputs['dtb'] = args.five_inputs / 'video-abc.dtb'
    else:
        inputs['initrd'] = args.initrd
        command.extend(['-kernel', str(args.image.resolve()), '-initrd', str(args.initrd.resolve()),
                        '-append', 'console=ttyS0,115200 earlycon=sbi loglevel=6 rdinit=/init cma=128M' +
                        (' abc.socket=' + args.socket_mode if args.socket_mode else '')])
    report = {'command': command, 'inputs': {
        name: {'path': str(path.resolve()), 'sha256': digest(path)}
        for name, path in inputs.items()}, 'result': 'FAIL'}
    report['harness_sha256'] = digest(Path(__file__))
    (output / 'qemu-command.json').write_text(json.dumps(command, indent=2) + '\n')
    # Manual replay starts immediately and does not require a QMP pipe owner.
    replay = command.copy()
    qmp_index = replay.index('-qmp')
    del replay[qmp_index:qmp_index + 2]
    replay.remove('-S')
    (output / 'replay-command.txt').write_text(shlex.join(replay + ['-monitor', 'none']) + '\n')
    pending = bytearray()
    with stderr.open('wb') as errors:
        process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=errors)

        def receive():
            deadline = time.monotonic() + 5
            while b'\n' not in pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    raise RuntimeError('QMP timeout')
                data = os.read(process.stdout.fileno(), 65536)
                if not data:
                    raise RuntimeError('QMP closed unexpectedly')
                pending.extend(data)
            line, _, tail = pending.partition(b'\n')
            pending[:] = tail
            return json.loads(line)

        def qmp(name):
            process.stdin.write(json.dumps({'execute': name}).encode() + b'\n')
            process.stdin.flush()
            while True:
                reply = receive()
                if 'event' in reply:
                    continue
                if 'return' not in reply:
                    raise RuntimeError(str(reply))
                return reply['return']

        try:
            if 'QMP' not in receive():
                raise RuntimeError('missing QMP greeting')
            qmp('qmp_capabilities')
            qmp('cont')
            deadline = time.monotonic() + args.timeout
            paused = False
            reset_done = False
            log_offset = 0
            report['guest_results'] = []
            while time.monotonic() < deadline:
                text = uart.read_bytes()[log_offset:].decode(errors='replace') if uart.exists() else ''
                if any(marker in text for marker in ('ABC_FAIL', 'Kernel panic', 'WARNING:', 'BUG:', 'sbi_trap_error:')):
                    raise RuntimeError('guest failure; inspect uart.log')
                if args.pause and not paused and 'ABC_RX session=' in text:
                    qmp('stop')
                    if qmp('query-status')['running']:
                        raise RuntimeError('VM failed to pause')
                    time.sleep(0.05)
                    size = uart.stat().st_size
                    time.sleep(0.15)
                    if uart.stat().st_size != size:
                        raise RuntimeError('guest delivery continued while stopped')
                    qmp('cont')
                    report['pause_resume'] = 'PASS'
                    paused = True
                if 'ABC_LINUX_SUITE_PASS' in text and 'reboot: Power down' in text:
                    if args.five_inputs and 'ABC_FIVE_INPUT_BOOT_PASS' not in text:
                        raise RuntimeError('missing five-input guest boot result')
                    if args.pause and not paused:
                        raise RuntimeError('pause trigger never ran')
                    report['guest_results'].extend(line for line in text.splitlines() if '_PASS' in line)
                    if args.reset and not reset_done:
                        log_offset = uart.stat().st_size
                        qmp('system_reset')
                        qmp('cont')
                        reset_done = True
                        continue
                    if args.reset:
                        report['system_reset'] = 'PASS'
                    report['result'] = 'PASS'
                    break
                if process.poll() is not None:
                    raise RuntimeError('QEMU exited without complete guest results')
                time.sleep(0.02)
            else:
                raise RuntimeError('guest acceptance timed out')
            qmp('quit')
            if process.wait(timeout=5):
                raise RuntimeError('QEMU failed to exit cleanly')
            if fixture:
                if fixture.wait(timeout=5):
                    raise RuntimeError('socket fault fixture failed')
                fixture_log.close()
                fixture_text = (output / 'socket-fixture.log').read_text()
                if ('SOCKET_FAULT_TRIGGERED mode=' + args.socket_mode not in fixture_text or
                        'SOCKET_FAULT_FIXTURE_PASS' not in fixture_text):
                    raise RuntimeError('socket fault condition was not proved')
                report['socket_fault'] = args.socket_mode
        except Exception as error:
            report['result'] = 'FAIL'
            report['error'] = str(error)
            raise
        finally:
            if fixture and fixture.poll() is None:
                fixture.terminate()
                fixture.wait(timeout=5)
            if fixture_log and not fixture_log.closed:
                fixture_log.close()
            if socket_directory:
                socket_directory.cleanup()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            for name, path in (('uart', uart), ('stderr', stderr)):
                if path.exists():
                    report[name + '_sha256'] = digest(path)
            (output / 'result.json').write_text(json.dumps(report, indent=2) + '\n')
    print('LINUX_VIDEO_RUN_PASS ' + str(output))


if __name__ == '__main__':
    main()
