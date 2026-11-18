#!/bin/bash
set -euo pipefail
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
[ -c /dev/kvm ]
: "${H_STREAM_HOST_CPU:?missing host hart mapping}"
: "${H_STREAM_GUEST_CPU:?missing guest hart mapping}"
taskset -pc "$H_STREAM_HOST_CPU" "$$"
echo H_STREAM_HOST_KVM_READY
/opt/bin/qemu-system-riscv64 -name h-stream,debug-threads=on -M virt -accel kvm -cpu host -smp 1 -m 2G -bios none -kernel /opt/guest.Image -initrd /opt/guest.cpio -append 'console=ttyS0,115200 earlycon root=/dev/ram rdinit=/init nokaslr random.trust_cpu=on' -display none -serial stdio -monitor none -no-reboot </dev/null >/dev/console 2>&1 &
qpid=$!
found=0
for ((attempt=0; attempt<100; attempt++)); do
    for comm in /proc/$qpid/task/*/comm; do
        [ -f "$comm" ] || continue
        name=$(cat "$comm" 2>/dev/null || true)
        case "$name" in
            CPU*|vcpu*) tid=${comm%/comm}; tid=${tid##*/}; taskset -pc "$H_STREAM_GUEST_CPU" "$tid"; echo H_STREAM_VCPU_AFFINITY tid=$tid cpu=$H_STREAM_GUEST_CPU hart=1; found=1 ;;
        esac
    done
    [ "$found" = 1 ] && break
    sleep .1
done
[ "$found" = 1 ]
wait "$qpid"
echo H_STREAM_HOST_PASS guest_qemu_exit=0
exit 0
