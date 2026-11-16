#!/usr/bin/env bash
set -euo pipefail
qemu=$(cd -- "$(dirname -- "$0")/../../../../" && pwd)
build=$(realpath -m "${2:?usage: test-codec.sh LINUX_SOURCE BUILD_DIRECTORY}")
make -C "$qemu/my-virtio-lib" -j"${JOBS:-8}" BACKEND_VIDEO=y PIC=y \
    BUILD_DIR="$build/build" OUTPUT_DIR="$build/output" \
    CFLAGS="-Wall -g -O1 -std=gnu99 ${SANITIZERS:--fsanitize=address,undefined}" all
exec "$qemu/my-virtio-lib/tools/test-video.sh" "$1" "$build" "$build/output"
