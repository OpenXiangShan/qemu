# XiangShan Kunminghu checkpoint CI

`kmh-checkpoint` runs current-source QEMU with 1, 2 or 16 Kunminghu harts, TCG,
VLEN=128 and 512 MiB DDR. It exercises native-v3 CPU/platform firmware and
one untranslated slot-0 my-virtio-blk. All eleven cases are manual: normal MR,
schedule, default-branch and `--full` selection exclude them.

| Case | Required checks |
| --- | --- |
| `kmh-checkpoint-cpu` | Ordinary baseline, S and U round trips, selected GPR/FPR/vector/CSR and APLIC/IMSIC/timer checks, real ecall/trap/mret, save-and-continue, second slice after restore, short interval after restore, QMP save |
| `kmh-checkpoint-blk` | Baseline, IRQ-driven read before save with queue index=1, native directory/backing identity, fresh-process Zstd and raw DDR restore, `checkpoint-load` entry, no device reinitialization, write/FLUSH/readback/reset, persisted 512 bytes and immutable frozen disk |
| `kmh-checkpoint-invalid` | Reject truncated/corrupt/trailing Zstd, wrong RAM size, damaged entry/firmware, backing size/SHA256 mismatch, mismatched topology, corrupted last-hart record/VLEN/mode, wrong bitmap/leader/layout, external stub and unsupported M-mode QMP saves; V=1 and active VS files must succeed |
| `kmh-checkpoint-linux-ext4` | Boot and mount ext4, slice with the mount retained, resume ordinary BusyBox shell, real `ls -l`, aligned O_DIRECT read/write/fsync/readback, create a new file, real `umount` and `/proc/mounts` check, offline fsck and persisted file bytes |

Each of the four base cases also runs as `-dual` with `-smp 2`. CPU fixtures
keep different GPR/FPR/vector/CSR/RAM, IMSIC enables, msip and mtimecmp values
on each hart and check a real trap return on both. The blk dual fixture has
both harts at the save boundary, retains queue index 1, targets IRQs and all
subsequent write/FLUSH/readback to hart1, and checks the shared result on hart0.
The Linux dual fixture pins parent/child to CPU0/CPU1 and uses shared memory;
a new epoch published only after the marker requires a fresh CPU1 acknowledgement.
It then runs the same retained-mount shell/direct-I/O/unmount/fsck checks.
`kmh-checkpoint-cpu-16` is a short create/restore check with all 16 harts.

The CPU fixture checks selected architectural values, not every bit of every
register. Device save points are idle: requests have completed and interrupts
have been acknowledged. This suite does not cover in-flight requests, IOMMU,
multiple devices or real XSV/VCS/PLDM execution.

## Run locally or in GitLab

From the QEMU root, use a fresh work directory on a filesystem with space:

```sh
python3 tests/ci/bosc/ci.py all --group kmh-checkpoint \
  --work-dir /absolute/path/to/new-kmh-checkpoint-run --jobs 8
```

Select just one case using `--case kmh-checkpoint-blk` instead of `--group`.
GitLab's independent `bosc:kmh-checkpoint` manual job runs the same command.
It builds its own bundle and does not hold up the automatic report job.

The `kmh-checkpoint` build profile enables my-virtio and Zstd in
`bundle-kmh-checkpoint/`. Other profiles retain their existing configuration.
Guest C/assembly and the unpack utility are built from this checkout, with
source, compiler and output hashes in `kmh-checkpoint/fixtures.json`.
`qemu.log` retains the raw UART; per-command `.stderr.log` retains host
diagnostics. Acceptance reads both streams without interleaving host messages
into guest marker bytes.
No local `tests/checkpoint/` runner is required.

## Fixed software inputs

The Linux case reuses `video_kernel` and `video_socket_firmware` from the
existing immutable JF release. `kmh_checkpoint_initrd` is the unchanged
initramfs already used by the locked IOMMU kernel. Only its static RV64
`bin/busybox` is extracted; the original `/init` is not run. A new initramfs
contains the current shell fixture and the current compiled I/O helper.
Size, SHA256 and exact JF paths are in `images.lock.json`.

Kernel, OpenSBI and BusyBox are fixed inputs, not rebuilt by CI. The Image is
wrapped at `0x80400000` to avoid the native firmware work area. No complete
Linux distribution or SPEC package is needed. SPEC06 gcc remains a separate
long-running workload, outside this short regression group.

The host needs the normal CI build tools, libzstd development files,
`riscv64-linux-gnu-gcc`, `riscv64-linux-gnu-objcopy`,
`riscv64-linux-gnu-ld`, `zstd`, `mke2fs`, `e2fsck` and `debugfs`.
Use the standard JF environment or `--asset ID=PATH` with matching hashes.

## Acceptance and cleanup

Every round trip starts a fresh QEMU process. Restores pass only the slice
and an independently copied backing disk, without the original kernel,
firmware, initrd or guest executable. Zstd and complete raw DDR restore use
the firmware embedded by the producer. The raw path uses `checkpoint-load`
with `-bios none`.

The blk fixture directly submits descriptor chains and checks real IRQs;
there is no guest OS page cache. Linux file-data I/O uses aligned 4096-byte
O_DIRECT buffers, clears the readback buffer, and compares every byte.
Directory metadata may be cached, so `ls` alone is not the device I/O check.
Offline `e2fsck -fn` and debugfs export verify that the new bytes and new file
actually reached the replay disk after successful unmount.

CPU-only images have native section `[5]`; blk images have the explicit
native/blk/backing sections `[5, 2, 3]`. Only protocol state and backing size/SHA256 are serialized;
QEMU objects and the disk's contents are not sections in this directory.
The guest's CPU/IRQ/data checks establish functional recovery; a host log
message alone cannot establish hardware portability.

Each case deletes its owned `scratch/<case>/` on success or failure. The
parent also cleans it after worker timeout/cancellation. QMP sockets live
in a short temporary directory under the workspace and are removed on exit.
Reports, source/input hashes, commands, QMP replies, full UART/QEMU logs,
filesystem checks and cleanup records remain in `results/` and `reports/`.
Large RAM images and disk copies are never uploaded as GitLab artifacts.
The build tree and read-only input copies can be removed after preserving
these records; keep the build bundle if immediate replay is needed.

## Virtualized CPU and H + STREAM acceptance

`kmh-checkpoint-cpu-v1` covers VS, VU, two-hart mixed V=0/V=1, two VS harts,
and 16 VS harts. It checks independent HS/VS banks, GPR/FPR/vector/RAM,
Sv39 plus Sv39x4 translation, actual ecall/mret and virtual timer/sret,
selected and unselected guest IMSIC files, continue, QMP, reslice and interval.
A failed output commit must leave live VS execution intact and no valid output;
a loader-seeded nonzero page must be cleared by the saved zero DDR data.
The host independently reads each ABI3 record and its saved V/return mode.
Invalid cases also reject mismatched ABI3/file metadata, return mode, VGEIN,
VSIREG file numbers, operation kinds and selector/address bounds.

`kmh-checkpoint-h-stream` uses five-stage fw_jump, outer Image at 0x80400000,
pmem rootfs/workload at 0x3c0000000/0x3e0000000 and trigger at 0x90000000.
The Image is losslessly ELF-wrapped solely to preserve that fixed load address.
Outer RAM is 16 GiB with two harts; inner RAM is 2 GiB with one vCPU.
Semihosting is disabled in both producer and restore: OpenSBI must retain the
real UART console, without a host file descriptor saved in guest memory.
The locked workload contains the existing static STREAM binary, an inner
Linux Image, KVM-capable QEMU, a small initramfs and the host runner.
It explicitly requires `/dev/kvm`, `-accel kvm -cpu host`, pins the vCPU to
physical hart1 and host tasks to physical hart0, and sets `OMP_NUM_THREADS=1`. The launcher reads `/proc/cpuinfo` to map physical harts
to Linux CPU IDs, including OpenSBI cold-boot on hart1; taskset never assumes
that Linux CPU1 is physical hart1.

A full no-checkpoint baseline must complete first. QMP then stops a second
run and samples both harts with a 120-second bound using the existing monitor
V and PC fields. Hart0 must have V=0; hart1 must have V=1 and a PC inside the
locked STREAM Add/Scale/Triad loop instructions. Wrong samples, M-mode save
attempts and transient pending external IRQs are resumed and retried. Saving
must precede STREAM completion. Independently decoded CPU records must match
both stopped PCs/V, report five guest files, and confirm U/S on hart0 and VU
on hart1 with consistent MPP/MPV. No extra monitor privilege output is needed.
The producer exits, and a new process restores with only `-bios` plus matching
machine/CPU/SMP/RAM. It receives no original kernel, firmware, DTB or disk.
The same recorded PID must exit zero with Copy/Scale/Add/Triad, `Solution
Validates`, guest PASS and successful host task `TEST DONE`. Linux/STREAM
startup banners in the restore log fail acceptance. QMP quits only after
successful host completion, preserving a zero process exit.

The accepted workload was published unchanged on 2026-11-18 under
`hejian-workspace/guoyaxing/qemu-ci/checkpoint/kunminghu/h-stream/20261118/c01efcc14a7c/`.
`images.lock.json` pins its `jf_path`, size and SHA256. With the normal JF
configuration, this manual case downloads all four inputs without local
`--asset` overrides. The existing fw_jump/rootfs and outer XiangShan Image
reuse fixed v0.9.99 inputs. See `ASSETS.md` for publication evidence and
prebuilt-component provenance limits. GitLab's dedicated token/pipeline and
PLDM hardware acceptance are separate from local publication and testing.
Use `kmh-checkpoint/prepare-h-stream.py` with explicit `--stream`,
`--inner-qemu`, `--guest-kernel`, `--busybox-cpio`, `--task-runner`, `--memread`
and a fresh `--out` to assemble a new workload offline. It records every input
and output hash; a rebuilt artifact requires an explicit lock refresh.
The direct preparation sources, software hashes, commands and complete logs
are retained in workspace `test-artifacts/kmh-v1-h-stream-20261117/`.
Set `BOSC_CI_KEEP_CHECKPOINT=1` for a local delivery run to retain the final
compressed image; ordinary CI cleans its DDR image with the owned scratch tree.

XSV validation is host importer and reset-release sequencing only. No PLDM
DUT compilation or hardware run is part of this acceptance.
