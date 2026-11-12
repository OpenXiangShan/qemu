#include "qemu/osdep.h"
#include "qapi/error.h"
#include "hw/irq.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "hw/misc/bosc_video_backend.h"
#include "qemu/main-loop.h"
#include "qemu/timer.h"
#include "system/address-spaces.h"
#include "system/runstate.h"
#include "migration/vmstate.h"
#include "virtio_wrapper.h"
#include "virtio_backend.h"
#include "standard-headers/linux/virtio_mmio.h"

#define TYPE_MY_VIRTIO_VIDEO "my-virtio-video-enc"
OBJECT_DECLARE_SIMPLE_TYPE(MyVirtioVideo, MY_VIRTIO_VIDEO)

struct MyVirtioVideo {
    SysBusDevice parent_obj;
    MemoryRegion mmio;
    MemoryRegion *dma_memory;
    AddressSpace dma;
    qemu_irq irq;
    BoscVideoBackend *backend;
    virtio_backend_handle_t backend_handle;
    virtio_handle_t handle;
    QEMUBH *bh;
    QEMUTimer *timer;
    VMChangeStateEntry *runstate;
    uint64_t base;
    bool dma_initialized;
    uint32_t endpoint;
};

static uint64_t allocate(int length)
{
    return (uintptr_t)g_malloc0(length);
}

static void release(uint64_t address, int length)
{
    g_free((void *)(uintptr_t)address);
}

static int guest_read(uint64_t address, void *bytes, uint32_t length, void *opaque)
{
    MyVirtioVideo *video = opaque;

    return address_space_read(&video->dma, address, MEMTXATTRS_UNSPECIFIED,
                               bytes, length) == MEMTX_OK ? length : -1;
}

static int guest_write(uint64_t address, void *bytes, uint32_t length, void *opaque)
{
    MyVirtioVideo *video = opaque;

    return address_space_write(&video->dma, address, MEMTXATTRS_UNSPECIFIED,
                                bytes, length) == MEMTX_OK ? length : -1;
}

static int set_irq(void *opaque)
{
    MyVirtioVideo *video = opaque;

    qemu_irq_pulse(video->irq);
    return 0;
}

static int backend_write(const struct virtio_backend_io *io, void *opaque)
{
    MyVirtioVideo *video = opaque;

    return virtio_backend_write(video->backend_handle, io);
}

static struct libvirtio_ops ops = {
    .mm_alloc = allocate, .mm_free = release,
    .guest_mem_read = guest_read, .guest_mem_write = guest_write,
    .set_irq = set_irq, .backend_write = backend_write,
};

static void runtime_update(MyVirtioVideo *video, bool running)
{
    struct virtio_backend_io io = {
        .type = VIRTIO_BACKEND_IO_RUNTIME,
        .u.runtime = {
            .running = running,
            .virtual_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL),
        },
    };

    if (video->backend_handle) {
        virtio_backend_write(video->backend_handle, &io);
    }
}

static void backend_event(void *opaque, virtio_backend_handle_t handle,
                          unsigned events)
{
    MyVirtioVideo *video = opaque;

    /* Workers only schedule; all protocol and DMA work runs in process(). */
    qemu_bh_schedule(video->bh);
}

static const struct virtio_backend_callbacks callbacks = { .event = backend_event };

static void process(void *opaque)
{
    MyVirtioVideo *video = opaque;
    struct virtio_backend_io io;
    unsigned budget;

    if (!video->handle || !runstate_is_running()) {
        return;
    }
    runtime_update(video, true);
    for (budget = 0; budget < 16; budget++) {
        int ret = virtio_backend_read(video->backend_handle, &io);

        if (ret) {
            break;
        }
        ret = virtio_receive(video->handle, io.buf, io.len);
        virtio_backend_read_done(video->backend_handle, io.token, ret != -EAGAIN);
        if (ret == -EAGAIN) {
            break;
        }
    }
    virtio_process_req(video->handle);
}

static void video_runstate(void *opaque, bool running, RunState state)
{
    MyVirtioVideo *video = opaque;

    runtime_update(video, running);
    if (running) {
        qemu_bh_schedule(video->bh);
    }
}

static void tick(void *opaque)
{
    MyVirtioVideo *video = opaque;

    process(video);
    timer_mod(video->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 1000000);
}

static uint64_t mmio_read(void *opaque, hwaddr offset, unsigned size)
{
    MyVirtioVideo *video = opaque;
    uint32_t value = 0;

    virtio_mmio_read(video->handle, video->base + offset, &value, size);
    return value;
}

static void mmio_write(void *opaque, hwaddr offset, uint64_t value, unsigned size)
{
    MyVirtioVideo *video = opaque;
    int doorbell = 0;

    if (!virtio_mmio_write(video->handle, video->base + offset,
                            value, size, &doorbell) && doorbell) {
        qemu_bh_schedule(video->bh);
    }
}

static const MemoryRegionOps mmio_ops = {
    .read = mmio_read,
    .write = mmio_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
    .impl.min_access_size = 4,
    .impl.max_access_size = 4,
};

static void unrealize(DeviceState *dev)
{
    MyVirtioVideo *video = MY_VIRTIO_VIDEO(dev);

    if (video->runstate) {
        qemu_del_vm_change_state_handler(video->runstate);
        video->runstate = NULL;
    }
    if (video->timer) {
        timer_free(video->timer);
        video->timer = NULL;
    }
    /* Protocol teardown synchronously cancels backend access before DMA frees. */
    virtio_mmio_destroy(video->handle);
    video->handle = NULL;
    virtio_backend_destroy(video->backend_handle);
    video->backend_handle = NULL;
    if (video->bh) {
        qemu_bh_delete(video->bh);
        video->bh = NULL;
    }
    if (video->dma_initialized) {
        address_space_destroy(&video->dma);
        video->dma_initialized = false;
    }
}

static void device_reset(DeviceState *dev)
{
    MyVirtioVideo *video = MY_VIRTIO_VIDEO(dev);
    int doorbell = 0;

    if (video->bh) {
        qemu_bh_cancel(video->bh);
    }
    if (video->handle) {
        virtio_mmio_write(video->handle, video->base + VIRTIO_MMIO_STATUS,
                         0, 4, &doorbell);
    }
}

static void realize(DeviceState *dev, Error **errp)
{
    MyVirtioVideo *video = MY_VIRTIO_VIDEO(dev);
    struct virtio_mmio_options options = { .modern = true };
    struct virtio_backend_config config = {
        .type = VIRTIO_BACKEND_VIDEO,
        .callbacks = &callbacks, .callback_opaque = video,
        .u.video.role = video->endpoint,
    };

    if (!video->backend || video->endpoint > 3) {
        error_setg(errp, "my-virtio-video-enc requires a video backend link and endpoint 0..3");
        return;
    }
    config.u.video.group = bosc_video_backend_handle(video->backend);
    video->bh = qemu_bh_new(process, video);
    video->backend_handle = virtio_backend_create(&config);
    if (!video->backend_handle) {
        error_setg(errp, "cannot create video backend endpoint (already in use?)");
        unrealize(dev);
        return;
    }
    runtime_update(video, runstate_is_running());
    address_space_init(&video->dma, video->dma_memory ? video->dma_memory :
                       get_system_memory(), "my-virtio-video-dma");
    video->dma_initialized = true;
    video->handle = virtio_mmio_create_ex(video->endpoint == 2 ? VIRTIO_EMU_NAME_VIDEO_TX :
        video->endpoint ? VIRTIO_EMU_NAME_VIDEO_CAPTURE : VIRTIO_EMU_NAME_VIDEO,
        video->base, 0x1000, &ops, video, &options);
    if (!video->handle) {
        error_setg(errp, "cannot create video protocol device");
        unrealize(dev);
        return;
    }
    sysbus_mmio_map(SYS_BUS_DEVICE(video), 0, video->base);
    video->runstate = qemu_add_vm_change_state_handler(video_runstate, video);
    video->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, tick, video);
    timer_mod(video->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 1000000);
}

static void instance_init(Object *object)
{
    MyVirtioVideo *video = MY_VIRTIO_VIDEO(object);

    memory_region_init_io(&video->mmio, object, &mmio_ops, video,
                          "my-virtio-video", 0x1000);
    sysbus_init_mmio(SYS_BUS_DEVICE(object), &video->mmio);
    sysbus_init_irq(SYS_BUS_DEVICE(object), &video->irq);
}

static const Property properties[] = {
    DEFINE_PROP_UINT32("endpoint", MyVirtioVideo, endpoint, 0),
    DEFINE_PROP_UINT64("mmio-base", MyVirtioVideo, base, 0),
    DEFINE_PROP_LINK("backend", MyVirtioVideo, backend,
                      TYPE_BOSC_VIDEO_BACKEND, BoscVideoBackend *),
    DEFINE_PROP_LINK("dma-memory", MyVirtioVideo, dma_memory,
                      TYPE_MEMORY_REGION, MemoryRegion *),
};

static const VMStateDescription vmstate = {
    .name = TYPE_MY_VIRTIO_VIDEO,
    .unmigratable = true,
};

static void class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *device = DEVICE_CLASS(klass);

    device->realize = realize;
    device->unrealize = unrealize;
    device_class_set_legacy_reset(device, device_reset);
    device->vmsd = &vmstate;
    device_class_set_props(device, properties);
}

static const TypeInfo type = {
    .name = TYPE_MY_VIRTIO_VIDEO,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(MyVirtioVideo),
    .instance_init = instance_init,
    .class_init = class_init,
};

static void register_types(void)
{
    type_register_static(&type);
}

type_init(register_types);
