# Overview

The optional host network backend supports slirp (the default) and VDE.
Set `config.u.net.backend = VIRTIO_BACKEND_NET_VDE` and
`config.u.net.vde_url` to a local VDE switch directory, optionally prefixed
with `vde://`. The vendored VDE-2 socket client is compiled from source and
merged into `libMyVirtio_backend.a`; no system VDE library, development
headers, dynamic plugins or `-ldl` are needed for this backend.
`BACKEND_NET=n` omits both net backends and the bundled VDE/slirp builds.
See [VDE client build](tools/vde-client/README.md) for the pinned subtree
and static build details. Other plugin URLs belong in external tools.

Multiple instances can connect to a user-owned `vde_switch` without TAP or
host network privileges. Give each frontend a unique guest-visible MAC and
IP. An external `vde_plug SWITCH slirp://` gateway can supply outbound
network access; configure forwarding on that gateway, not `u.net.hostfwd`.
The backend reports a lost switch connection and requires recreation to
reconnect. Backend callbacks only notify frontend schedulers; guest DMA
must remain on the frontend's device thread.

For configuration-driven deployment, supervision, SSH links and a shared
slirp gateway, see [virtio-netctl](tools/vde-net/README.md). It runs without
root and exposes `up`, `status`, `commands`, `env` and `down` operations.
Each node publishes a local `network.json`; `ep create`, `ep env`,
`ep list`, `ep status` and `ep remove` manage endpoint identities independently
of shared services. Launchers consume a VDE URL and stable MAC. Guest DHCP
setup is printed for execution inside Linux, without changing its image.

For the real-switch backend smoke test, start an isolated VDE switch and
run `make BACKEND_NET=y test-net-vde VDE_TEST_SWITCH=DIR VDE_TEST_PID=PID`.
The test terminates that switch and checks full Ethernet frames, deferred
RX consumption, queue pressure, disconnect reporting and shutdown.

A lightweight, bare-metal virtio backend library that enables developers to quickly
implement virtio devices (e.g., virtio-net, virtio-blk) in hypervisors, VMMs, or
other environments.

# Features
- No OS dependencies — runs directly on physical hardware.
- Virtio 1.0 compliant - Support for split virtqueues.
- Support virtio-blk & virtio-net & virtio-console.
- Include a vendored RISC-V IOMMU reference model and a standard
  virtio-iommu device shell.
- Flexible I/O backend - Support for adding your own custom virtio device module.
- Isolate platform-specific code - The user implements a small set of callbacks
  for memory access, interrupt delivery...

# Usage
## Build

Build the standalone libraries with the default backend set:

```
make clean all
```

Use `BUILD_DIR` and `OUTPUT_DIR` to keep generated files outside the source
tree:

```
make BUILD_DIR=/tmp/my-virtio-build OUTPUT_DIR=/tmp/my-virtio-output clean all
```

Backend modules are enabled by default and can be omitted with Make variables.
For example, on a server that cannot build the bundled VNC backend:

```
make BACKEND_UI_VNC=n clean all
```

Available switches are `BACKEND_BLK`, `BACKEND_NET`, `BACKEND_CONSOLE`,
`BACKEND_GPU`, `BACKEND_INPUT`, and `BACKEND_UI_VNC`. Enabled values are
`1`, `y`, `yes`, or `true`; any other value disables that module.

`BACKEND_NET=n` skips `backend/virtio_backend_net.c` and the bundled
`libslirp` build. `BACKEND_UI_VNC=n` skips
`backend/virtio_backend_ui_vnc.c` and the bundled `libvncserver` build.
Disabled backend types cannot be created at runtime.

When this library is built through the QEMU subtree, pass the equivalent Meson
options from a QEMU build directory:

```
mkdir -p build-myvirtio
cd build-myvirtio
../configure --target-list=riscv64-softmmu --enable-my-virtio --disable-docs \
  -Dmy_virtio_backend_ui_vnc=false
ninja qemu-system-riscv64
```

Multiple backend modules can be disabled together:

```
make BACKEND_NET=n BACKEND_UI_VNC=n clean all
mkdir -p build-myvirtio
cd build-myvirtio
../configure --target-list=riscv64-softmmu --enable-my-virtio --disable-docs \
  -Dmy_virtio_backend_net=false -Dmy_virtio_backend_ui_vnc=false
ninja qemu-system-riscv64
```

## GBUS CSR polling

`virtio_gbus_poll()` reads the 4-byte `UPDATE_SEQ` CSR first. If the sequence
has not changed, it returns without reading the rest of the device. To fetch
the polling state in one buffer transfer when it does change, provide the
optional `virtio_gbus_ops.read_buf` callback:

```c
int read_buf(void *opaque, uint32_t addr, void *buf, uint32_t size);
```

`addr` is a byte offset relative to the device's **GBUS CSR** window, not the
guest virtio-mmio address. `size` is in bytes and both are 4-byte aligned. The
callback must synchronously fill the whole buffer in little-endian CSR order
and return 0. Return a negative error on an incomplete or failed transfer;
returning a byte count is not supported. Reserved locations within the window
must be safe to read. The platform adapter adds its device CSR base address.

Poll currently reads a fixed `0x200` bytes for every device, covering GBUS
offsets `0x000` through `0x1ff`. This includes the common/configuration CSR
area and all three queue shadow windows in the current GBUS v2 layout. The
IRQ write CSR at `0x200` is excluded. The length is defined by the private
`VIRTIO_GBUS_POLL_CSR_SIZE` constant; it does not depend on queue counts or
the size of the guest MMIO mapping. Platform adapters must support reading
the entire window, including reserved locations.

The C transport expects GBUS v2 with a queue stride of `0x40`. The existing
net RTL template still uses GBUS v1 with a stride of `0x20`; it needs a
matching register map before use with this transport. Increasing the read
length does not translate between layouts or add missing device CSR fields.

After a successful buffer read, the library parses the snapshot locally and
uses the existing feature/status/queue synchronization flow. A failed buffer
read returns an error without updating cached state or processing requests;
it is not retried through scalar reads. The next poll can retry the same
sequence. The original pre-read sequence is retained so that a newer update
observed during transfer is polled again. A single buffer transfer does not
by itself provide an atomic hardware snapshot.

The original `read` and `write` signatures and the `virtio_gbus_poll()` entry
point remain unchanged. Zero-initialize `virtio_gbus_ops`; leaving `read_buf`
NULL keeps the original scalar path. Rebuild platform adapters with the new
header because the ops structure has grown. With `read_buf`, a changed poll
uses two read callbacks instead of the previous 39: one sequence read and one
buffer read. The adapter should use a real platform buffer transfer to reduce
FPGA communication round trips. The example in
`template/virtio_gbus/src/virtio_gbus_template.c` includes a
`fpga_gbus_read_buf()` hardware hook to fill in; omit its `read_buf` initializer
when using a platform that only implements scalar access.

When performance tracing is enabled, the buffer transfer produces one
`VPERF_CSR_READ` span with its actual address, byte length, result and duration.
Local snapshot decoding produces no additional CSR read spans.

## Source layout

For coordinated offline virtio-blk image replacement, the typed public API,
callback contract and Linux unbind/bind procedure are documented in
[docs/blk-backend-replacement.md](docs/blk-backend-replacement.md).

```
virtio/                         # Sources and internal headers for libMyVirtio.a
backend/                        # Sources and internal headers for libMyVirtio_backend.a
third_party/iommu_refmodel/     # Vendored RISC-V IOMMU model and adapter
template/                       # Integration template showing both libraries
```

## Output
After building, the following files are generated under the output/ directory:
```
output/
├── libMyVirtio.a      # Static library
├── libMyVirtio_backend.a
├── virtio_wrapper.h   # Public header for libMyVirtio.a
└── virtio_backend.h   # Public header for libMyVirtio_backend.a
```

# Acknowledgements
Core virtqueue and device state machine logic derived from xvisor
(see https://github.com/xvisor/xvisor.git). Thank you to the xvisor team for
their pioneering open-source hypervisor work.

# License
GPLv2 License -- see LICENSE.

Console backends accept the existing `EXTERNAL`, `FD`, `PTY` and `STDIO`
configurations. `TELNET` starts a TCP listener; `MULTI` selects an `outputs`
mask containing `VIRTIO_BACKEND_CONSOLE_OUTPUT_PTY`, `_TELNET` and/or `_STDIO`.
A zero mask disables host endpoints. `virtio_backend_console_parse()` converts
`pty+telnet+stdio` (or a subset, `none`, `external`, `fd`) to this configuration.
`telnet_listen` is an IPv4 address and port, default `0.0.0.0:0`;
`virtio_backend_get_info()` reports both the PTY path and actual TCP address.

Managed console writes enqueue data for independent output endpoints. Each
endpoint has a byte limit (`tx_buffer_size`, default 1 MiB); an endpoint which
cannot keep up is disabled with an error event and log, without blocking the
other endpoints. TCP clients can reconnect; at most ten clients are accepted.
All host inputs are merged into the backend RX queue, retaining each source's
byte order. RX retains up to 256 packets of 4096 bytes each; managed endpoints
pause reads when that queue is full. Explicit `push_readable()` injection
returns `-ENOSPC` when full and `-EMSGSIZE` above 4096 bytes. Input is not
echoed by the backend. Only one console per process
may own stdio. A successful write reports queued bytes, not physical delivery.
Destroy stops input and gives pending output up to two seconds to drain.
Callers must stop invoking the backend before destroying it, and keep callback
targets alive until destroy returns. Guest-facing receive adapters must retain
unconsumed bytes if `virtio_receive()` accepts only part of a backend packet;
`read_done(token, 1)` acknowledges the entire packet.

Run `make test-console` for dependency-free console fanout, input, protocol,
stdio ownership, reconnection and slow-client tests.
