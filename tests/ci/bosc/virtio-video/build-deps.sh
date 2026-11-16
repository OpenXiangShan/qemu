#!/usr/bin/env bash
set -euo pipefail
qemu=$(cd -- "$(dirname -- "$0")/../../../../" && pwd)
exec "$qemu/my-virtio-lib/tools/build-video-deps.sh" \
    "$qemu/my-virtio-lib/third_party" "${1:?usage: build-deps.sh BUILD_DIRECTORY}"
