"""A test /init layered over fixed BusyBox and its RV64 shared libraries.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import argparse
import hashlib
from pathlib import Path
import struct

from common import HERE, read_json


def entries(raw):
    pos = 0
    while pos + 110 <= len(raw) and raw[pos:pos + 6] == b"070701":
        values = [int(raw[pos + 6 + i * 8:pos + 14 + i * 8], 16) for i in range(13)]
        end = pos + 110 + values[11]
        start = (end + 3) & ~3
        if values[11] < 1 or end > len(raw) or raw[end - 1] != 0 or start + values[6] > len(raw):
            raise ValueError("truncated VDE userland archive")
        name = raw[pos + 110:end - 1].decode().removeprefix("./")
        if name == "TRAILER!!!":
            return
        yield name, values[1], raw[start:start + values[6]]
        pos = (start + values[6] + 3) & ~3
    raise ValueError("invalid VDE userland archive")


def pack(files):
    data = bytearray()
    for name, mode, payload, major, minor in [*files, ("TRAILER!!!", 0, b"", 0, 0)]:
        fields = [1, mode, 0, 0, 1, 0, len(payload), 0, 0, major, minor, len(name) + 1, 0]
        data.extend(b"070701" + b"".join(f"{v:08x}".encode() for v in fields))
        data.extend(name.encode() + b"\0")
        data.extend(b"\0" * (-len(data) % 4))
        data.extend(payload)
        data.extend(b"\0" * (-len(data) % 4))
    data.extend(b"\0" * (-len(data) % 512))
    return data


def userland(archive):
    raw = archive.read_bytes()
    spec = read_json(HERE / "images.lock.json")["assets"]["vde_guest_initrd"]
    if len(raw) != spec["size"] or hashlib.sha256(raw).hexdigest() != spec["sha256"]:
        raise ValueError("VDE userland size/hash mismatch")
    files = {name: (mode, data) for name, mode, data in entries(raw)}
    if set(files) != {"bin", "lib", *spec["files_sha256"]}:
        raise ValueError("unexpected/missing files in VDE userland")
    for name, digest in spec["files_sha256"].items():
        data = files[name][1]
        if (hashlib.sha256(data).hexdigest() != digest or data[:6] != b"\x7fELF\x02\x01"
                or len(data) < 64 or struct.unpack_from("<H", data, 18)[0] != 243):
            raise ValueError("VDE userland requires the locked RV64 executable and complete libraries")
    return raw


def prepare_input(source, output):
    spec = read_json(HERE / "images.lock.json")["assets"]["vde_guest_initrd"]
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != spec["source_cpio_sha256"]:
        raise ValueError("source rootfs-net.cpio does not match the recorded baseline")
    selected = [(name, mode, data, 0, 0) for name, mode, data in entries(raw) if name in spec["files_sha256"]]
    selected.sort()
    raw = pack([("bin", 0o040755, b"", 0, 0), ("lib", 0o040755, b"", 0, 0), *selected])
    if hashlib.sha256(raw).hexdigest() != spec["sha256"] or len(raw) != spec["size"]:
        raise ValueError("reconstructed VDE userland differs from the lock")
    output.write_bytes(raw)


def create(archive, output, nonce, ep, phase, address, peer, http):
    init = r'''#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
set -eu
trap 'printf "\nVDE_CI_%s FAIL ep=%s\n" "$nonce" "$ep"; exec sleep 100000' EXIT
nonce=@NONCE@
ep=@EP@
phase=@PHASE@
expected=@ADDRESS@
peer=@PEER@
http=@HTTP@
[ "$(cat /sys/devices/system/cpu/online)" = 0 ]
printf '\nVDE_CI_%s BOOT ep=%s phase=%s cpus=0 kernel=%s\n' "$nonce" "$ep" "$phase" "$(uname -r)"
ifconfig eth0 up
udhcpc -i eth0 -n -q -t 15 -T 2 -r "$expected" -s /dhcp
. /lease
[ "$ip" = "$expected" ]
[ "$router" = 10.77.0.2 ]
mac=$(cat /sys/class/net/eth0/address)
printf '\nVDE_CI_%s DHCP ep=%s phase=%s ip=%s mac=%s router=%s\n' "$nonce" "$ep" "$phase" "$ip" "$mac" "$router"
verify() {
    stage=$1
    n=0
    until ping -c 3 -W 3 -s 1472 "$peer" >/ping.log 2>&1 &&
          grep -Eq '3 packets transmitted, 3 (packets )?received, 0% packet loss' /ping.log; do
        n=$((n+1)); [ "$n" -lt 15 ]; sleep 1
    done
    cat /ping.log
    printf '\nVDE_CI_%s PING ep=%s phase=%s peer=%s bytes=1472 count=3\n' "$nonce" "$ep" "$stage" "$peer"
    [ "$(wget -q -T 10 -O - "http://$http/fixture/$nonce/$ep/$stage")" = "$nonce" ]
    printf '\nVDE_CI_%s HTTP ep=%s phase=%s\n' "$nonce" "$ep" "$stage"
    printf '\nVDE_CI_%s DONE ep=%s phase=%s\n' "$nonce" "$ep" "$stage"
}
verify "$phase"
if [ "$phase" = initial ]; then
    n=0
    until [ "$(wget -q -T 5 -O - "http://$http/phase/$nonce")" = reconnect ]; do
        n=$((n+1)); [ "$n" -lt 120 ]; sleep 1
    done
    verify reconnect
fi
while :; do sleep 1; done
'''
    for name, value in dict(NONCE=nonce, EP=ep, PHASE=phase, ADDRESS=address, PEER=peer, HTTP=http).items():
        init = init.replace("@" + name + "@", "'" + value + "'")
    dhcp = r'''#!/bin/sh
[ "$1" = bound ] || [ "$1" = renew ] || exit 0
ifconfig "$interface" "$ip" netmask "$subnet"
route add default gw "$router" "$interface"
printf 'ip=%s\nrouter=%s\n' "$ip" "$router" >/lease
'''
    files = [(name, 0o040755, b"", 0, 0) for name in ("bin", "dev", "proc", "sys")]
    for name in ("sh", "mount", "ifconfig", "udhcpc", "ping", "wget", "printf",
                 "cat", "uname", "sleep", "grep", "route"):
        files.append(("bin/" + name, 0o120777, b"busybox", 0, 0))
    files += [("init", 0o100755, init.encode(), 0, 0), ("dhcp", 0o100755, dhcp.encode(), 0, 0),
              ("dev/console", 0o020600, b"", 5, 1)]
    output.write_bytes(userland(archive) + pack(files))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Reconstruct the locked network userland without rebuilding it")
    parser.add_argument("source_cpio", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    prepare_input(args.source_cpio, args.output)
