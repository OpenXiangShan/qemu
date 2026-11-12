#!/usr/bin/env bash
# Build the pinned codec subtrees without changing their source directories.
set -euo pipefail

source=$(realpath "${1:?usage: build-video-deps.sh THIRD_PARTY_DIR BUILD_DIR}")
root=$(realpath -m "${2:?}")
jobs=${JOBS:-8}

for dependency in libvpx ffmpeg; do
	if [[ ! -f "$source/$dependency/configure" ]]; then
		printf 'Missing video subtree source: %s/configure\n' \
			"$source/$dependency" >&2
		exit 1
	fi
done

# Codec configure/make must retain their own flags rather than inherit the
# embedding library's command-line make overrides or sanitizer flags.
unset MAKEFLAGS MFLAGS MAKEOVERRIDES CFLAGS CXXFLAGS CPPFLAGS LDFLAGS

mkdir -p "$root"
build=$(mktemp -d "$root/build.XXXXXX")
trap 'rm -r -- "$build"' EXIT
mkdir "$build/libvpx" "$build/ffmpeg"

(
	cd "$build/libvpx"
	"$source/libvpx/configure" --prefix="$root/install" \
		--target=generic-gnu --enable-pic --disable-examples \
		--disable-tools --disable-docs --disable-unit-tests --disable-vp9
	make -j"$jobs"
	make install
)

(
	cd "$build/ffmpeg"
	# The subtree has no separate .git directory or generated VERSION file.
	# Prevent version.sh from using the embedding repository's revision.
	revision=$(cat "$source/ffmpeg/RELEASE")
	export revision
	PKG_CONFIG_PATH="$root/install/lib/pkgconfig" \
		"$source/ffmpeg/configure" --prefix="$root/install" \
		--disable-everything --disable-programs --disable-doc \
		--disable-network --disable-autodetect --disable-x86asm \
		--enable-pic --enable-libvpx --enable-encoder=libvpx_vp8 \
		--enable-decoder=vp8 --enable-parser=vp8 --disable-avdevice \
		--disable-avfilter --disable-swscale --disable-swresample \
		--disable-avformat
	make -j"$jobs"
	make install
)
printf 'PKG_CONFIG_PATH=%s/install/lib/pkgconfig\n' "$root"
