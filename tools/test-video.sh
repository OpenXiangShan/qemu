#!/usr/bin/env bash
set -euo pipefail

lib=$(cd -- "$(dirname -- "$0")/.." && pwd)
linux=$(realpath "${1:?usage: test-video.sh LINUX_SOURCE BUILD_DIR OUTPUT_DIR}")
build=$(realpath -m "${2:?}")
output=$(realpath -m "${3:?}")

mkdir -p "$build/tests"

read -r -a sanitizers <<< "${SANITIZERS:--fsanitize=address,undefined}"
common=(
	-std=gnu11 -Wall -Wextra -Werror -Wno-unused-parameter -O1 -g
	"${sanitizers[@]}"
	-I"$lib/backend" -I"$lib/virtio"
	-I"$linux/tools/testing/selftests/media_tests"
)
checker="$linux/tools/testing/selftests/media_tests/video_abc_image.c"

for unit in codec encoder socket v10-caps; do
	"${CC:-cc}" "${common[@]}" "$lib/tests/test-bosc-video-$unit.c" \
		"$checker" "$output/libMyVirtio.a" "$output/libMyVirtio_backend.a" \
		-pthread -lm -o "$build/tests/test-bosc-video-$unit"
	timeout 90 "$build/tests/test-bosc-video-$unit"
done

"${CC:-cc}" "${common[@]}" "$lib/tests/virtio_video_backend_test.c" \
	"$checker" "$output/libMyVirtio.a" "$output/libMyVirtio_backend.a" \
	-pthread -lm -o "$build/tests/virtio_video_backend_test"
timeout 90 "$build/tests/virtio_video_backend_test"
