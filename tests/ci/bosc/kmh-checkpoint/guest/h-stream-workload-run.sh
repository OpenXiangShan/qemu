#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
set -euo pipefail
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
# Linux numbers the cold-boot hart as CPU0. OpenSBI may cold-boot either hart.
# Resolve physical IDs before pinning the host and its future children.
logical_cpu=
host_cpu=
guest_cpu=
while IFS=: read -r key value; do
    key=${key//[[:space:]]/}
    value=${value//[[:space:]]/}
    case "$key" in
        processor) logical_cpu=$value ;;
        hart)
            case "$value" in
                0) host_cpu=$logical_cpu ;;
                1) guest_cpu=$logical_cpu ;;
            esac ;;
    esac
done </proc/cpuinfo
[ -n "$host_cpu" ] && [ -n "$guest_cpu" ] && [ "$host_cpu" != "$guest_cpu" ]
export H_STREAM_HOST_CPU=$host_cpu H_STREAM_GUEST_CPU=$guest_cpu
printf 'H_STREAM_CPU_MAP host_hart=0 host_cpu=%s guest_hart=1 guest_cpu=%s\n' "$host_cpu" "$guest_cpu"
taskset -pc "$host_cpu" 1
taskset -pc "$host_cpu" "$PPID"
taskset -pc "$host_cpu" "$$"
exec taskset -c "$host_cpu" /bin/bash /opt/task_runner.sh --from-cmdline
