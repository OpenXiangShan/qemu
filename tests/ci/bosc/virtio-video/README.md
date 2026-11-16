# BOSC virtio-video Linux loopback

The opt-in backend exposes a narrow virtio-video v10 encoder (proposed ID
50), two BOSC capture instances (local ID 0xff01) and a TX endpoint (local
ID 0xff02). The BOSC extension is version 1; its wire definition is in
`my-virtio-lib/docs/bosc-video-v1.md`. This is not a complete general-purpose
v10 implementation: one stream, NV12/VP8, 320x240 or 640x480, three resources
per queue, one backing buffer per image, split rings and direct DMA only.
Changing encoder resolution after starting requires close/reopen.
Migration and packed/IOMMU video attachment are rejected.

The wire reference is Alexander Gordeev's v10 specification proposal,
posted on February 13, 2026, Message-ID:
`<20260213085306.313348-2-alexander.gordeev@oss.qualcomm.com>`.
The raw email is archived in the workspace acceptance artifacts.
Main/input/output are logical command queues; only commandq and eventq
are virtqueues. QUERY_CAPS completes on commandq. Stream commands retain
cookies until their asynchronous events are delivered.

## Unified CI

The `virtio-video` group participates in normal `ci.py all` selection.
All six cases are MR-tier KMH tests: `virtio-video-qom`,
`virtio-video-linux`, and `virtio-video-socket-{bad-ack,disconnect,timeout,pending-cancel}`.
The `video` build profile enables my-virtio and produces `bundle-video/`.
The ordinary system build continues to disable my-virtio.
GitLab uses `bosc:build-video` and `bosc:virtio-video`; the common report
includes the video assertions and rejects missing or stale results.

From the QEMU source root:

```sh
python3 tests/ci/bosc/ci.py all --group virtio-video --jobs 8
```

This runs the existing QOM lifecycle test, two full Linux boots separated
by system reset (640 actual RX pixel checks), pause/resume, both Binder
FD hops, early A return, all eleven cleanup/backpressure cases twice,
and the four guest/socket fixture fault pairs. Logs, replay commands,
input hashes, JSON and JUnit reports are retained under the run directory.
The common worker bounds each process group and cleans up on timeout/cancel.
The ASan/UBSan library test remains a separate host-side developer test.

CI consumes eight fixed guest assets from `images.lock.json` rather than
building guest firmware or workloads. Their offline paths are
`qemu-ci/virtio-video/20261107/five-inputs/{Image,fw_jump.bin,video-abc.dtb,rootfs.ext4,workload.ext4,trigger.info}`
and `qemu-ci/virtio-video/20261107/socket/{fw_dynamic.bin,initramfs.cpio}`.
All eight were published on 2026-11-16 under
`hejian-workspace/guoyaxing/qemu-ci/virtio-video/20261107/`.
Configure `BOSC_CI_JF_BASE_URL` and `BOSC_CI_JF_TOKEN`; private HTTP also
requires the matching `BOSC_CI_ALLOW_HTTP_ORIGIN`. CI downloads the locked
`jf_path` and verifies size/SHA256. For offline use, supply the layout via
`--assets-dir`, or use `--asset video_kernel=/path/to/Image` etc.
Missing or mismatched inputs fail.
Asset provenance and publication status are recorded in [../ASSETS.md](../ASSETS.md).
The tools below remain available for explicitly rebuilding those inputs
or running individual developer checks.

## Build

```
mkdir /path/to/qemu-build
cd /path/to/qemu-build
/path/to/qemu/configure --target-list=riscv64-softmmu \
  --enable-my-virtio --disable-docs
ninja qemu-system-riscv64
/path/to/qemu/tests/ci/bosc/virtio-video/test-codec.sh /path/to/linux /path/to/tests
```

On Linux, `--enable-my-virtio` builds the video QOM devices and enables
`BACKEND_VIDEO=y` for the bundled library. The machine properties below
select which video endpoints are instantiated at runtime. Disabling
my-virtio also omits its video devices and codec build.

Dependencies are pinned libvpx 1.14.1 and FFmpeg 6.1.1, imported as squashed
subtrees under `my-virtio-lib/third_party/libvpx` and
`my-virtio-lib/third_party/ffmpeg`. Their upstream tags and commits are recorded
in `my-virtio-lib/third_party/video/SOURCES.md`. The library builds PIC static
dependencies in temporary directories under the QEMU build directory without
changing upstream sources or downloading during a build. Missing subtree
sources fail a video-enabled build. VP8 encoding disables lookahead, alt-ref
and frame dropping.
The library backend never runs the Linux checker or reads expected images.

## Machine configuration

```
-object bosc-video-loopback,id=loop
-machine xiangshan-kunminghu,my-virtio-video=on,\
my-virtio-video-backend=loop,\
my-virtio-devices=video,,video-tx,,video-enc,,video-rx
```

The four slots are source capture, TX, encoder and loopback capture.
`my-virtio-video-enc=on,my-virtio-devices=video-enc` also supports a single
encoder smoke run. Each wrapper holds a normal QOM backend link, separate protocol and backend
handles, and its own DMA AddressSpace. Workers receive host buffers and tokens; only the
device thread touches guest RAM, completes resources or signals IRQs.
Workers schedule device BHs through the generic backend event callback. Device
threads drain opaque records with read/receive/read_done before processing
protocol work. Virtual timers send generic runtime updates and pace capture. Source time stops with the
VM. This source generates a deterministic NV12 pattern when a buffer is
available and paces successful captures at 30 fps; it does not synthesize
unbuffered sensor frames or report physical-sensor drop counts.

RX opens the shared loopback session before TX. TX copies the actual
VP8 packet into the bounded decoder queue before releasing B. The decoder
uses that packet and RX writes the resulting NV12 image through the normal
resource/DMA path. Queues hold at most three packets and three images,
with one decoder task. RX stop/unbind, TX reset and decoder error terminate
the session. Restart requires a new RX session and a new encoder keyframe.
Encoder A is returned independently of B availability. Session generations
and monotonic resource tokens reject old completions.

The optional QOM `socket-path` selects the legacy per-frame socket sink for
TX fault tests. Its header/ACK format is unchanged. A bounded worker sends
host buffers, validates ACK identity, times out, and stops synchronously
before cancellation frees storage. `socket-fault.py` only injects faults
and proves that full payload reception / ACK withholding occurred; it
never judges image correctness or writes successful image artifacts.

## Linux acceptance

Enable VIDEO_VIRTIO_V10, VIDEO_DEV, VIDEOBUF2_DMA_SG, DMA heaps/CMA and
Binder/Binderfs. The repository DTB is `bosc/kmh-v2-2core-video-abc.dtb`.
Linux discovers V4L2 endpoints by their DT identities, not video numbers.
`video_abc_loopback` uses three processes, an independent RX thread, two
Binder FD hops and independently allocated A/B/C pools of three buffers.
It extracts session/frame identity from C pixels, matches submitted frames,
generates its own reference, checks each NV12 plane against 35 dB, and
compares YUYV bytes exactly. Both sizes run 64 frames; a further 64-frame
VP8 run proves restart after fault teardown. Only Linux emits acceptance.

`run-linux.py` launches either an initrd run or the dedicated five-input
package, bounds runtime, exercises pause/resume, records hashes and collects
Linux markers. Example:

```
python3 tests/ci/bosc/virtio-video/run-linux.py --qemu /path/to/qemu-system-riscv64 \
  --image /bundle/inputs/Image --firmware /bundle/inputs/fw_jump.bin \
  --five-inputs /bundle/inputs --pause --output /fresh/run
```

The five inputs load firmware at 0x80000000, Image at 0x80400000, rootfs at
0x3c0000000, workload at 0x3e0000000 and trigger at 0x90000000. Firmware
contains the exact repository DTB and passes it at 0x80200000. The dedicated
rootfs bootstrap reads the trigger and executes the workload-builder app.
It uses a minimal static rootfs rather than the general shell task runner.

Host ASan/UBSan codec/resource/socket tests are supplementary. They do not
establish guest DMA-BUF/Binder acceptance. PPM sources, arbitrary formats,
free-running sensor-drop regression and general v10 dynamic parameter
changes are outside this narrow profile and must not be claimed as tested.

For a host-only backend refactor, retain unchanged guest images by verifying
and repacking the recorded baseline, then run fresh guest/QOM/socket tests:

```
tests/ci/bosc/virtio-video/repack-linux.py --baseline /path/to/baseline/bundle \
  --qemu /path/to/new/qemu-system-riscv64 --library /path/to/my-virtio-lib \
  --output /path/to/new/bundle
tests/ci/bosc/virtio-video/validate-package.py --bundle /path/to/new/bundle \
  --socket-firmware /path/to/baseline/socket-faults/fw_dynamic.bin \
  --socket-initrd /path/to/baseline/socket-faults/initramfs.cpio \
  --output /path/to/new/regression
```

The repack manifest distinguishes the newly built host from unchanged guest
inputs. The validator checks 640 actual RX pixel results across two boots,
all ten scenarios, early A return, both Binder FD hops, all eleven previously
accepted cleanup/backpressure cases twice, pause/reset, and four socket faults.
PPM, free-running sensor drops and unrun legacy categories remain uncovered.
