#!/usr/bin/env python3
import argparse
from pathlib import Path
import socket
import struct


def exact(connection, length):
    result = bytearray()
    while len(result) < length:
        data = connection.recv(length - len(result))
        if not data:
            raise RuntimeError('incomplete socket payload')
        result.extend(data)
    return bytes(result)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--socket', type=Path, required=True)
    parser.add_argument('--mode', choices=('bad-ack', 'disconnect', 'timeout', 'pending-cancel'), required=True)
    args = parser.parse_args()
    if args.socket.exists():
        raise RuntimeError('socket already exists')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(args.socket))
        server.listen(1)
        server.settimeout(20)
        print('SOCKET_FAULT_READY', flush=True)
        with server.accept()[0] as connection:
            connection.settimeout(10)
            magic, version, sequence, width, height, fourcc, length = struct.unpack('<IIQIIII', exact(connection, 32))
            if (magic, version, width, height, fourcc, length) != (0x5854564D, 1, 320, 240, 0x56595559, 153600):
                raise RuntimeError('unexpected socket header')
            exact(connection, length)
            print(f'SOCKET_FAULT_TRIGGERED mode={args.mode} sequence={sequence} bytes={length}', flush=True)
            if args.mode == 'bad-ack':
                connection.sendall(struct.pack('<IIQ', 0x4B41564D, 0, sequence + 1))
            elif args.mode in ('timeout', 'pending-cancel'):
                print('SOCKET_ACK_WITHHELD', flush=True)
                if connection.recv(1) != b'':
                    raise RuntimeError('unexpected payload while awaiting cancellation')
                print('SOCKET_PEER_CLOSED', flush=True)
    args.socket.unlink()
    print('SOCKET_FAULT_FIXTURE_PASS', flush=True)


if __name__ == '__main__':
    main()
