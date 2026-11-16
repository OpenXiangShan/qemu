#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later
export PATH=/bin
set -eu
trap 'echo LINUX_EXT4_FAIL; /cpt-io finish 1' EXIT
mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mkdir -p /mnt/blk
mount -t ext4 /dev/vda /mnt/blk
# Warm the small BusyBox and filesystem paths before entering the checkpoint.
ls -l /mnt/blk
cat /mnt/blk/checkpoint-visible.txt
/cpt-io sync
/cpt-io checkpoint
# These are real shell commands on the mount retained across the checkpoint.
echo LINUX_EXT4_SHELL_RESUMED
set -x
ls -l /mnt/blk
[ -f /mnt/blk/checkpoint-visible.txt ]
[ -f /mnt/blk/direct-read.bin ]
[ -f /mnt/blk/restore-write.bin ]
echo LINUX_EXT4_LS_PASS
/cpt-io verify
echo 'created after checkpoint restore' > /mnt/blk/created-after.txt
/cpt-io sync
[ "$(cat /mnt/blk/created-after.txt)" = "created after checkpoint restore" ]
umount /mnt/blk
while read -r device mountpoint rest; do
    if [ "$mountpoint" = /mnt/blk ]; then
        echo 'LINUX_EXT4_FAIL still mounted'
        exit 1
    fi
done < /proc/mounts
echo LINUX_EXT4_UMOUNT_PASS /dev/vda
echo LINUX_EXT4_SHELL_PASS
echo LINUX_EXT4_PASS
trap - EXIT
exec /cpt-io finish 0
