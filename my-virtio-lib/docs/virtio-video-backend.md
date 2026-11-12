# Video backend, resources and v10 encoder transport

The `virtio_video` emulator registers draft device ID 50 on modern MMIO.
The embedding VMM creates a generic `VIRTIO_BACKEND_VIDEO_GROUP`, then one
`VIRTIO_BACKEND_VIDEO` handle for each configured role, and separately calls
`virtio_mmio_create_ex()`. The protocol initializes at creation and generates
its own QUERY_CAPS payload. The last `libvirtio_ops` callback, `backend_write`,
forwards opaque requests to `virtio_backend_write()`; no video-specific public
binding or resource accessor is required. The bounded single-stream encoder profile supports OPEN/CLOSE,
raw NV12 and coded VP8 parameter TLVs, guest-page attachment, independent
resource queueing, DRAIN and queue RESET. RESET requires a synchronous backend
`reset_queue` implementation. Closing, aborting and transport reset stop
backend memory access before freeing host allocations. A pending used-ring
write never dispatches a command twice.

The stream owns at most 32 outstanding commands, including responses waiting
for event descriptors. Cookies, including zero, remain reserved until event
delivery. Resource IDs are local to each queue. Input A can be returned before
any output B exists. Imports are bounded to three resources per queue, one
backing buffer per resource and two image planes for NV12. The profile accepts
320x240 and 640x480. Changing resolution after encoding starts requires closing
and reopening the stream. The separately versioned BOSC capture and TX profiles are described in
`bosc-video-v1.md`. Linux acceptance is recorded separately from unit tests.

The resource/backend interfaces are host-side interfaces. The separately
versioned `virtio_video_v10_wire.h` defines the fixed structures from the
virtio-video v10 proposal and its parser checks structural TLV nesting,
single-buffer-profile resource requests, and guest-pages SG bounds and
nonoverlap. It also packs the fixed 96-byte RESOURCE_QUEUE event with zeroed
padding, little-endian fields and distinct error/canceled flags. This does
not claim full v10 conformance: capability payload construction stays inside the protocol library; guest
drivers are outside this library. No legacy V4L2 ioctl
protocol is used.
The caller must supply KEY/P/B frame flags for successful encoder output;
the packer also permits flagless decoder output as allowed by the draft.

The wire reference is Alexander Gordeev's `[PATCH v10 1/1] virtio-video`
sent to virtio-comment on 2026-02-13, Message-ID
`<20260213085306.313348-2-alexander.gordeev@oss.qualcomm.com>`.
The archived raw email is at
`https://lore-kernel.gnuweeb.org/virtio-comment/20260213085306.313348-2-alexander.gordeev%40oss.qualcomm.com/raw`.
Its SHA256 is
`edf20dc39e27752760151bf6c158dd011baa0daf3299aea6a0c8d7d0d016130e`.
The v10 draft explicitly numbers resource IDs from zero; it does not reserve
async cookies equal to zero. The resource manager therefore accepts both.
The parser's `buffers` argument is the number of SG-backed memory buffers in
one resource, while `planes` for RESOURCE_QUEUE is the number of image planes.
The current host resource manager flattens a single-buffer profile; it is
not a general multi-buffer format implementation.

`virtio_video_backend.h` is private to the library. It shares request and
completion layouts between the protocol and backend directories. QEMU includes
only `virtio_wrapper.h` and `virtio_backend.h` and never parses these layouts.
Successful buffer submission transfers a host buffer until completion or a
synchronous cancellation. Any negative return, including `-EAGAIN`, takes no
ownership. Requests cannot complete reentrantly inside `backend_write`.

Backend workers notify the embedding callback, which only schedules its device
thread. That thread calls `virtio_backend_read`, `virtio_receive`,
`virtio_backend_read_done` and `virtio_process_req`, in that order. The backend
read token identifies a queue record and is separate from the resource token
inside the opaque completion. `read_done(..., 0)` retains the record;
`read_done(..., 1)` acknowledges protocol delivery only. Neither acknowledgement
returns a guest resource. Completion DMA and guest events remain protocol work.
A missing eventq buffer retains the completed resource and retries without
repeating DMA. Duplicate and old-generation completions are consumed without
completing any new resource or blocking the backend queue.

Cancel and stop synchronously fence all worker buffer access before mappings
or allocations can be released. Transport reset invalidates the protocol
generation; generations are unique across protocol instances sharing a backend.
Resource tokens never repeat over a resource manager's lifetime, including
reset. Destroy the protocol handle before its endpoint backend. The shared
group is reference counted and can outlive its owner's handle while endpoints
remain. Event callbacks may run on workers, must only schedule work, and must
not reenter backend APIs. Endpoint destruction removes callbacks and joins or
quiesces its workers before returning.

The backend owns pattern production, NV12/YUYV conversion, VP8 codecs, bounded
encoder/decoder queues and socket transport. A group holds shared TX/RX loopback
state and an optional socket; each of encoder, source, TX and RX has its own
backend handle. Generic `VIRTIO_BACKEND_IO_RUNTIME` messages carry virtual
nanoseconds and running state. Completion delivery freezes when paused; source
capture is paced at 30 fps by virtual time and available host buffers.

Video is disabled by default (`BACKEND_VIDEO=n`). Enable it with
`make BACKEND_VIDEO=y PIC=y`. Upstream libvpx 1.14.1 and FFmpeg 6.1.1 are
vendored as squashed subtrees in `third_party/libvpx` and `third_party/ffmpeg`.
Pinned tags and commits are recorded in `third_party/video/SOURCES.md`.
Both build PIC static dependencies in temporary directories under
`BUILD_DIR/video-deps`; the upstream source directories remain unchanged.
Temporary build trees are removed on exit. The backend archive bundles these
dependencies, so callers need only the two normal library archives plus
pthreads and libm. No system codec package or network download is used during
builds. Missing subtree sources fail a video-enabled build.

All resource functions and DMA/event callbacks run on one owning device thread.
DMA callbacks return zero only for a complete transfer, and an error otherwise;
the transport adapter must use its device DMA/IOMMU address space, not global
physical memory. Imported scatterlists are validated and copied, and transfer
length excludes capacity padding. An event callback returns `-EAGAIN` when no
event descriptor is available. In the raw resource API completed resources
remain busy until their event callback accepts them. The stream additionally
reserves their identities until guest event delivery. A retry never repeats
DMA. Errors remain observable.

Limits: six resources per instance (three input and three output), 64 segments
per resource, 2 MiB total SG span and host allocation per resource. This is a
bounded experimental profile, not a general codec resource-limit claim.

The shared split-ring descriptor reader now rejects cyclic chains, out-of-range
next indices, indirect descriptors, chain lengths beyond the negotiated queue
size, and accumulated-length overflow. This matters before exposing any video
commandq or eventq to a guest: parsing malformed chains must not walk outside
the caller's iovec array. `virtio_video_vq_chain_test` exercises these cases
under ASan/UBSan. The checked avail-ring pop now leaves the index unchanged
on a DMA read failure and reports invalid descriptor heads rather than
silently treating them as descriptor zero. It does not by itself implement
the video virtqueues.

The split-ring v10 eventq helper consumes only guest device-writable
descriptors and publishes an event only after its DMA and used-ring update
succeed. On starvation or a short/read-only/malformed descriptor it returns
`-EAGAIN` so the caller retains the event; unusable descriptors are returned
with zero used length when DMA permits. Failed avail-ring or used-ring DMA
keeps the submission retryable. This helper runs only on the device owner
thread. The registered emulator uses it to publish stream replies.

A separate QUERY_CAPS commandq helper serves a supplied capability payload
starting in the first writable descriptor and continuing over writable
segments, or an eight-byte ERROR result if the combined capacity is too short.
Read-only command bytes and writable response bytes
remain separated; DMA failure leaves the descriptor retryable. Other command
types are handled by the stream dispatcher. The helper and registered MMIO
emulator have synthetic guest-memory tests, including an OPEN whose used-ring
DMA fails repeatedly without repeating the operation. The stream test covers
independent completions, bounded event starvation, cookie exhaustion, invalid
resources, ordered cancellation, reset and stale callbacks. These tests do
not establish Linux guest acceptance.

To exercise the real codec and dual-handle bridge, build the two archives with
`BACKEND_VIDEO=y` and run `tools/test-video.sh LINUX_SOURCE BUILD_DIR OUTPUT_DIR`.
`LINUX_SOURCE` supplies the independent `video_abc_image.c` checker from
`tools/testing/selftests/media_tests`; it is linked into tests only. Build the
library itself with `CFLAGS='-Wall -g -O1 -std=gnu99 -fsanitize=address,undefined'`
to instrument both protocol and backend code. The script enables sanitizers for
test executables by default. Set `ASAN_OPTIONS=detect_leaks=1` for these video
tests. Full `make test` retains the known preexisting IOMMU teardown leak, so
its sanitizer run uses `detect_leaks=0`; stream/eventq are also checked separately
with leak detection enabled.
