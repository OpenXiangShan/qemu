# Controlled virtio-blk backend replacement

`virtio_replace_backend()` replaces the storage behind an existing software
virtio-mmio block device after the guest has unbound its driver. The guest
subsequently binds the driver again to discover the new capacity and contents.
The guest's virtio transport device and MMIO address remain allocated.

This is a coordinated backend replacement, not an MMIO hotplug discovery
protocol. Virtio-mmio has no generic discovery notification. Linux
`virtblk_config_changed_work()` updates capacity; it does not detach the old
medium and invalidate all its filesystem state. Changing DeviceID or emitting
a config interrupt therefore cannot replace the guest coordination below.

## Public interface and ownership

```c
struct virtio_backend_change change = {
    .type = VIRTIO_BACKEND_CHANGE_BLK,
    .u.blk = { .image_path = "/path/to/new-workload.ext4" },
};
int ret = virtio_replace_backend(device, &change);
```

The common entry accepts a tagged request and delegates device-specific
configuration to `virtio_emulator.replace_backend`. The block implementation
calls the optional `libvirtio_blk_ops.replace_backend` platform callback.
This keeps the protocol library independent of the file backend library.
No socket, management daemon, K3s client or network protocol is added to
either replacement API.

An adapter using the supplied file backend implements the callback as follows:

```c
static int replace_blk(const struct virtio_blk_backend_config *config,
                       uint64_t *capacity_sectors, void *opaque)
{
    struct adapter *s = opaque;
    return virtio_backend_blk_replace(s->backend, config->image_path,
                                      capacity_sectors);
}
```

Initialize `.blk_ops.replace_backend = replace_blk`. The callback is synchronous:
on failure it must leave the original backend untouched; on success it must
commit the backend and return its valid, positive capacity in 512-byte sectors.
There is no fallible protocol operation after a successful callback.
Arguments are borrowed until return. The supplied file backend duplicates the
path and owns the opened file; it supports raw regular files and block devices.
Images must have positive, 512-byte-aligned sizes within signed 64-bit byte
offsets. Identical path strings are reopened, allowing a path to name a new
file. The library does not interpret ext4 or check a workload manifest.

For capacities above the legacy signed-int limit, supply
`.blk_ops.get_capacity(uint64_t *, void *)`. It is preferred over
`get_blk_capacity`; the old callback remains available. Callback structures
have grown: rebuild all platform adapters and both static libraries using the
new headers. Zero-initialize optional callback structures.

Both replacement APIs return zero or a negative **errno**, unlike some older
protocol entry points using `VIRTIO_E*` constants. Important errors are:

| Result | Meaning |
| --- | --- |
| `-EINVAL` | Missing arguments or invalid candidate image |
| `-EOPNOTSUPP` | Unsupported transport, device/request type or missing callback |
| `-EBUSY` | Device/queues still enabled, processing active, or checkpoint/replacement conflict |
| other negative errno | Candidate open/validation or old-backend flush failure |

The common API currently supports software MMIO blk only. PCI and gbus/RTL
transports are rejected; changing C shadow state would not update hardware
configuration registers.

## Serialization and safe cutover

Invoke all device operations on its owner thread, or under the same external
serialization. This includes MMIO, request processing, reset, replacement,
checkpoint and destroy. QEMU uses its BQL. The library does not introduce a
worker thread or wait for the guest to become idle. Do not reenter device APIs
from the replacement callback. Custom block I/O callbacks must complete their
I/O synchronously before returning, as required by the existing interface.

The entry point requires status zero or ACKNOWLEDGE only, reset queues, no
active processing and no pending interrupt or checkpoint conflict. The
ACKNOWLEDGE case matters because Linux's virtio core sets it again after
`virtblk_remove()` resets the device. A queue that is temporarily empty while
DRIVER_OK remains set is not eligible. Pausing a VM or freezing a filesystem
alone is not a safe medium change.

The file backend first opens and validates a candidate without modifying the
current backend, then fsyncs the old disk. Only after success does it exchange
the backend and capacity and close the old file. Preparation/fsync failure
keeps the old backend active. Normal FLUSH requests are also forwarded to
fsync, and failed READ/WRITE/FLUSH requests complete with IOERR instead of
leaving requests outstanding. Failed reads do not copy invalid data to guest
buffers. No old I/O is replayed against the new image.

Guest dirty caches and active users cannot be detected by the host library.
The caller must enforce the guest-side procedure; successful host fsync cannot
flush data that has not left the guest.

## Guest and host procedure

1. Reserve the node against other tasks. Stop all users of the workload disk,
   including Pods, swap, raw-device users and mounts in other namespaces.
2. Unmount the workload filesystem. A busy unmount is a failed preparation;
   do not force/lazily unmount it and proceed to replacement.
3. Write the target `virtioN` to
   `/sys/bus/virtio/drivers/virtio_blk/unbind`. Wait for success.
4. Ask the process hosting libvirtio to call `virtio_replace_backend()` and
   wait for its response. Socket handling belongs to that hosting process.
5. On success write the same `virtioN` to
   `/sys/bus/virtio/drivers/virtio_blk/bind`. Rediscover its block-device name;
   do not assume `/dev/vda` stays the same.
6. Mount the new filesystem, check its workload identity and manifest, and
   only then expose it to new tasks. Binding reloads the device instance,
   not the entire virtio_blk module, and also works with a built-in driver.

Keep guest root, K3s/container-runtime state and the management program on
storage independent of the workload disk. A failed preparation leaves the
old backend; a failed replacement permits rebinding it. If replacement
committed but bind/mount/validation failed, report that state and keep the node
unavailable. After a connection timeout, query both sides before retrying.
An empty callback response is not proof of Linux mount/workload readiness.

For a future VDE/K3s controller, K3s exec over its reverse agent connection can
invoke a narrowly scoped guest helper; K3s agent has no native disk-swap RPC.
The controller needs a separate mapping from node identity to the owning
runtime's control endpoint. Cordon alone does not stop existing Pods. Change
the workload label and persistent node configuration only after validation,
then restore scheduling. These orchestration functions are outside this library.

## Validation

`make test` includes `virtio_blk_replace_test`: legacy, modern split and packed
requests, failed candidate/fsync rollback, active-state rejection, errors and
allocation failures, actual FLUSH forwarding and a sparse image above the
legacy capacity limit. `template/virtio_template.c` shows adapter wiring.

The QEMU consumer provides a real Linux/network/QMP test under
`tests/virtio-blk-hotplug/`. Its guest control service is an isolated fixture,
not a production deployment component.
