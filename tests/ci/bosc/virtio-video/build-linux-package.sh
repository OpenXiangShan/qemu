#!/usr/bin/env bash
set -euo pipefail
linux=$(realpath "${1:?usage: build-linux-package.sh LINUX OPENSBI WORKLOAD_BUILDER QEMU OUTPUT BUILD_DIR}")
opensbi=$(realpath "${2:?}")
workload=$(realpath "${3:?}")
qemu_binary=$(realpath "${4:?}")
output=$(realpath -m "${5:?}")
build=$(realpath -m "${6:?}")
qemu_source=$(CDPATH= cd -- "$(dirname -- "$0")/../../../../" && pwd)
cross=${CROSS_COMPILE:-riscv64-linux-gnu-}
jobs=${JOBS:-12}
test ! -e "$output"
test ! -e "$build"
test -f "$linux/.config"
mkdir -p "$output/inputs" "$output/logs" "$build/opensbi-source" "$build/rootfs/sbin" \
    "$build/rootfs/dev" "$build/rootfs/proc" "$build/rootfs/sys" "$build/rootfs/tmp" "$build/rootfs/workload"
cp "$linux/.config" "$build/linux.config.original"
restore_config() {
    cp "$build/linux.config.original" "$linux/.config"
}
trap restore_config EXIT
bash "$workload/packages/virtio-video-abc/build.sh" "$linux" "$build/application" \
    > "$output/logs/application-build.log" 2>&1
(
    cd "$workload"
    python3 build_workload.py config/video-abc.yaml
) > "$output/logs/workload-build.log" 2>&1
cp --sparse=always "$workload/output/video-abc/video-abc.ext4" "$output/inputs/workload.ext4"
cp "$workload/packages/virtio-video-abc/src/build-info.json" "$output/inputs/application-build-info.json"
cp "$workload/trigger.info.video-abc" "$output/inputs/trigger.info"
install -m 0755 "$build/application/video_abc_bootstrap" "$build/rootfs/sbin/video-abc-init"
printf 'BOSC_VIDEO_ROOTFS_V1\n' > "$build/rootfs/format"
truncate -s 16M "$output/inputs/rootfs.ext4"
mke2fs -q -F -t ext4 -d "$build/rootfs" "$output/inputs/rootfs.ext4"
printf 'dir /dev 0755 0 0\nnod /dev/console 0600 0 0 c 5 1\nfile /init %s 0755 0 0\n' \
    "$build/application/video_abc_bootstrap" > "$build/initramfs.list"
"$linux/usr/gen_init_cpio" "$build/initramfs.list" > "$build/bootstrap.cpio"
make -C "$linux" ARCH=riscv CROSS_COMPILE="$cross" -j"$jobs" bosc/kmh-v2-2core-video-abc.dtb \
    > "$output/logs/dtb-build.log" 2>&1
cp "$linux/arch/riscv/boot/dts/bosc/kmh-v2-2core-video-abc.dtb" "$output/inputs/video-abc.dtb"
git -C "$opensbi" archive devel | tar -x -C "$build/opensbi-source"
make -C "$build/opensbi-source" O="$build/opensbi-build" PLATFORM=generic \
    CROSS_COMPILE="$cross" -j"$jobs" FW_TEXT_START=0x80000000 \
    CONFIG_PLATFORM_XIANGSHAN_KMH_V2=n FW_JUMP_OFFSET=0x400000 FW_JUMP_FDT_OFFSET=0x200000 \
    FW_FDT_PATH="$output/inputs/video-abc.dtb" > "$output/logs/opensbi-build.log" 2>&1
cp "$build/opensbi-build/platform/generic/firmware/fw_jump.bin" "$output/inputs/fw_jump.bin"
"$linux/scripts/config" --file "$linux/.config" --set-str INITRAMFS_SOURCE "$build/bootstrap.cpio"
make -C "$linux" ARCH=riscv CROSS_COMPILE="$cross" olddefconfig > "$output/logs/linux-config.log" 2>&1
make -C "$linux" ARCH=riscv CROSS_COMPILE="$cross" -j"$jobs" Image > "$output/logs/linux-build.log" 2>&1
cp "$linux/.config" "$output/inputs/linux.config"
cp "$linux/arch/riscv/boot/Image" "$output/inputs/Image"
cp "$qemu_binary" "$output/inputs/qemu-system-riscv64"
strip --strip-debug "$output/inputs/qemu-system-riscv64"
ldd "$output/inputs/qemu-system-riscv64" > "$output/logs/qemu-ldd.log"
python3 - "$output" "$linux" "$qemu_source" "$opensbi" "$workload" "$cross" <<'PY'
import hashlib
import json
from pathlib import Path
import subprocess
import sys

output = Path(sys.argv[1])
repositories = dict(zip(('linux', 'qemu', 'opensbi', 'workload-builder'), sys.argv[2:6]))
revisions = {name: subprocess.check_output(['git', '-C', path, 'rev-parse',
              'devel' if name == 'opensbi' else 'HEAD'], text=True).strip()
             for name, path in repositories.items()}
inputs = output / 'inputs'
dtb = (inputs / 'video-abc.dtb').read_bytes()
offset = (inputs / 'fw_jump.bin').read_bytes().find(dtb)
if offset < 0:
    raise RuntimeError('firmware does not contain exact repository DTB')
info = {
    'repositories': revisions,
    'opensbi_archive_ref': 'devel',
    'opensbi_options': ['FW_TEXT_START=0x80000000', 'FW_JUMP_OFFSET=0x400000',
                        'FW_JUMP_FDT_OFFSET=0x200000', 'CONFIG_PLATFORM_XIANGSHAN_KMH_V2=n'],
    'firmware_dtb_file_offset': offset,
    'compiler': subprocess.check_output([sys.argv[6] + 'gcc', '--version'], text=True).splitlines()[0],
    'inputs': {path.name: {'size': path.stat().st_size,
                          'sha256': hashlib.file_digest(path.open('rb'), 'sha256').hexdigest()}
               for path in sorted(inputs.iterdir()) if path.is_file()},
}
(output / 'provenance.json').write_text(json.dumps(info, indent=2) + '\n')
(output / 'SHA256SUMS').write_text(''.join(
    value['sha256'] + '  inputs/' + name + '\n' for name, value in info['inputs'].items()))
PY
restore_config
trap - EXIT
rm -r -- "$build"
printf 'VIDEO_LINUX_PACKAGE_BUILT %s\n' "$output"
