"""Construct a small deterministic initramfs from a locked static BusyBox.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import struct


def busybox_from_cpio(raw):
    pos = 0
    while pos + 110 <= len(raw) and raw[pos:pos + 6] == b"070701":
        fields = [int(raw[pos + 6 + i * 8:pos + 14 + i * 8], 16) for i in range(13)]
        size, namesize = fields[6], fields[11]
        end = pos + 110 + namesize
        start = (end + 3) & ~3
        if (namesize < 1 or end > len(raw) or start + size > len(raw)
                or raw[end - 1] != 0):
            raise ValueError("truncated BusyBox input archive")
        name = raw[pos + 110:end - 1].decode()
        if name.removeprefix("./") == "bin/busybox":
            data = raw[start:start + size]
            # A RISC-V ELF64 executable without PT_INTERP is self-contained.
            if len(data) < 64 or data[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", data, 18)[0] != 243:
                raise ValueError("BusyBox must be a little-endian RV64 ELF")
            phoff = struct.unpack_from("<Q", data, 32)[0]
            stride, count = struct.unpack_from("<HH", data, 54)
            if stride < 56 or phoff + count * stride > len(data):
                raise ValueError("invalid BusyBox ELF program headers")
            if any(struct.unpack_from("<I", data, phoff + i * stride)[0] == 3 for i in range(count)):
                raise ValueError("BusyBox must be static")
            return data
        pos = (start + size + 3) & ~3
    raise ValueError("locked archive contains no static bin/busybox")


def create(archive, init, helper, output):
    data = bytearray()
    inode = 0

    def add(name, mode, payload=b"", major=0, minor=0):
        nonlocal inode
        inode += 1
        fields = [inode, mode, 0, 0, 1, 0, len(payload), 0, 0, major, minor, len(name) + 1, 0]
        data.extend(b"070701" + b"".join(f"{value:08x}".encode() for value in fields))
        data.extend(name.encode() + b"\0")
        data.extend(b"\0" * (-len(data) % 4))
        data.extend(payload)
        data.extend(b"\0" * (-len(data) % 4))

    for name in ("bin", "dev", "proc", "mnt", "mnt/blk"):
        add(name, 0o040755)
    add("bin/busybox", 0o100755, busybox_from_cpio(archive.read_bytes()))
    for name in ("sh", "mount", "umount", "ls", "cat", "mkdir"):
        add("bin/" + name, 0o120777, b"busybox")
    add("init", 0o100755, init.read_bytes())
    add("cpt-io", 0o100755, helper.read_bytes())
    add("dev/console", 0o020600, major=5, minor=1)
    add("TRAILER!!!", 0)
    data.extend(b"\0" * (-len(data) % 512))
    output.write_bytes(data)
