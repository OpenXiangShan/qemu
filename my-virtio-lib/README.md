# Overview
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

## Source layout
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
