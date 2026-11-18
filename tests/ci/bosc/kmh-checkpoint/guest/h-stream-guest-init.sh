#!/bin/sh
export PATH=/bin
set -eu
mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
/run-stream
echo H_STREAM_GUEST_PASS
poweroff -f
