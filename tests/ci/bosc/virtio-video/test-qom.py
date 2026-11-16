#!/usr/bin/env python3
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time


def main():
    if len(sys.argv) != 3:
        raise SystemExit('usage: test-qom.py QEMU_SYSTEM_RISCV64 LOG_FILE')
    with Path(sys.argv[2]).open('w') as log:
        process = subprocess.Popen(
            [sys.argv[1], '-machine', 'none', '-display', 'none', '-nodefaults',
             '-S', '-qmp', 'stdio', '-object', 'bosc-video-loopback,id=loop'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
        pending = bytearray()

        def receive():
            deadline = time.monotonic() + 5
            while b'\n' not in pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    raise RuntimeError('QMP response timed out')
                data = os.read(process.stdout.fileno(), 65536)
                if not data:
                    raise RuntimeError('QEMU exited before its QMP response; inspect log')
                pending.extend(data)
            line, _, tail = pending.partition(b'\n')
            pending[:] = tail
            return json.loads(line)

        def command(name, arguments=None):
            request = {'execute': name}
            if arguments is not None:
                request['arguments'] = arguments
            process.stdin.write(json.dumps(request).encode() + b'\n')
            process.stdin.flush()
            while True:
                response = receive()
                if 'event' not in response:
                    if 'return' not in response:
                        raise RuntimeError(response)
                    return response['return']

        try:
            if 'QMP' not in receive():
                raise RuntimeError('missing QMP greeting')
            command('qmp_capabilities')
            for iteration in range(8):
                command('cont')
                command('stop')
                command('object-del', {'id': 'loop'})
                command('object-add', {'qom-type': 'bosc-video-loopback', 'id': 'loop'})
            command('object-del', {'id': 'loop'})
            command('quit')
            if process.wait(timeout=5):
                raise RuntimeError('QEMU exited with failure')
            message = 'QEMU_VIDEO_QOM_UNIT_PASS cycles=8 pause_resume=pass'
            print(message)
            log.write(message + '\n')
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


if __name__ == '__main__':
    main()
