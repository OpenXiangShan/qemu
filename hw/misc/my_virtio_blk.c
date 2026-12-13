#include "qemu/osdep.h"
#include "qom/object.h"
#include "qemu/typedefs.h"
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "qemu/main-loop.h"
#include "hw/irq.h"
#include "hw/virtio/virtio-mmio.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "virtio_wrapper.h"
#include "virtio_checkpoint.h"
#include "virtio_backend.h"
#include "hw/misc/my_virtio.h"
#include <sys/stat.h>
#include <fcntl.h>
#ifdef CONFIG_LIBQEMU
#include "system/system.h"
#endif

struct myBlkRequest {
    uint64_t sector;
    void *buf;
    int len;
    uint8_t flags;
    void *priv;
};

struct MyVirtioStateBlk {
    /*< private >*/
    SysBusDevice parent_obj;
    MemoryRegion iomem;

    qemu_irq irq;

    virtio_handle_t handle;
    virtio_backend_handle_t backend;
    QEMUBH *rw_bh;
#ifdef CONFIG_LIBQEMU
    Notifier exit_notifier;
    bool exit_registered;
#endif
    uint64_t mmio_base;
    uint32_t mmio_size;
    char *image_path;
    bool packed;
    void *iommu;
    uint32_t endpoint_id;
};

#define TYPE_MY_VIRTIO_BLK "my-virtio-blk"
OBJECT_DECLARE_SIMPLE_TYPE(MyVirtioStateBlk, MY_VIRTIO_BLK)

static MyVirtioStateBlk *my_blk_instance;

static void my_blk_rw_bh(void *opaque)
{
    MyVirtioStateBlk *s = opaque;

    virtio_process_req(s->handle);
}

static uint64_t my_virtio_mmio_read(void *opaque, hwaddr offset, unsigned size)
{
    MyVirtioStateBlk *s = opaque;
    uint32_t val;

    virtio_mmio_read(s->handle, s->mmio_base + offset, &val, size);
//    printf("%s offset:0x%lx size:%d value:0x%x\n", __FUNCTION__, offset, size, val);
    return (uint64_t)val;
}

static void my_virtio_mmio_write(void *opaque, hwaddr offset, uint64_t value,
                                 unsigned size)
{
    MyVirtioStateBlk *s = opaque;
    int is_doorbell = 0;
    int ret;

//    printf("%s offset:0x%lx size:%d value:0x%lx\n", __FUNCTION__, offset, size, value);
    ret = virtio_mmio_write(s->handle, s->mmio_base + offset,
                           (uint32_t)value, size, &is_doorbell);

    if (!ret && is_doorbell) {
        qemu_bh_schedule(s->rw_bh);
    }
}

static const MemoryRegionOps my_virtio_blk_mmio_ops = {
    .read = my_virtio_mmio_read,
    .write = my_virtio_mmio_write,
    .endianness = DEVICE_NATIVE_ENDIAN,
};
typedef struct MyVirtioStateBlk MyVirtioStateBlk;

static uint64_t my_alloc(int size)
{
    return (uint64_t)g_malloc0(size);
}

static void my_free(uint64_t addr, int size)
{
    g_free((void *)addr);
}

static int my_guest_memory_read(uint64_t gpa, void *dst, uint32_t len,
                                void *priv)
{
    (void)priv;
    cpu_physical_memory_read(gpa, dst, len);

    //printf("%s gpa:0x%lx dst:0x%p len:0x%x\n", __FUNCTION__, gpa, dst, len);

    return len;
}

static int my_guest_memory_write(uint64_t gpa, void *src, uint32_t len,
                                 void *priv)
{
    (void)priv;
    //printf("%s gpa:0x%lx dst:0x%px len:0x%x -- write 0x%lx to 0x%lx\n", __FUNCTION__, gpa, src, len, *(uint64_t *)src, gpa);

    cpu_physical_memory_write(gpa, src, len);

    return len;
}

static int my_get_blk_capacity(void *priv)
{
    MyVirtioStateBlk *s = (MyVirtioStateBlk *)priv;
    struct virtio_backend_info info;

    if (virtio_backend_get_info(s->backend, &info) < 0 ||
        info.type != VIRTIO_BACKEND_BLK) {
        return 0;
    }

    return info.u.blk.capacity < 0 ? 0 : info.u.blk.capacity;
}

static int my_get_blk_capacity64(uint64_t *sectors, void *priv)
{
    MyVirtioStateBlk *s = priv;
    struct virtio_backend_info info;
    int ret = virtio_backend_get_info(s->backend, &info);

    if (ret < 0) {
        return ret;
    }
    if (info.type != VIRTIO_BACKEND_BLK || info.u.blk.capacity < 0) {
        return -EINVAL;
    }
    *sectors = info.u.blk.capacity;
    return 0;
}

static int my_replace_blk_backend(
    const struct virtio_blk_backend_config *config,
    uint64_t *sectors, void *priv)
{
    MyVirtioStateBlk *s = priv;
    g_autofree char *path = g_strdup(config->image_path);
    int ret;

    ret = virtio_backend_blk_replace(s->backend, path, sectors);
    if (ret < 0) {
        return ret;
    }
    /* Keep subsequent checkpoint identity queries on the committed image. */
    g_free(s->image_path);
    s->image_path = g_steal_pointer(&path);
    return 0;
}

static int my_submit_blk_io(uint64_t sector, void *buf, int len, uint8_t flags, void *priv)
{
    MyVirtioStateBlk *s = (MyVirtioStateBlk *)priv;
    struct virtio_backend_io io = {
        .type = VIRTIO_BACKEND_IO_BLK,
        .buf = buf,
        .len = len,
        .cap = len,
        .u.blk.sector = sector,
    };

    if (flags == MY_BLK_REQ_READ) {
        io.u.blk.op = VIRTIO_BACKEND_BLK_READ;
        return virtio_backend_read(s->backend, &io);
    } else if (flags == MY_BLK_REQ_WRITE) {
        io.u.blk.op = VIRTIO_BACKEND_BLK_WRITE;
        return virtio_backend_write(s->backend, &io);
    }

    io.u.blk.op = VIRTIO_BACKEND_BLK_FLUSH;
    return virtio_backend_write(s->backend, &io);
}

static int my_set_irq(void *priv)
{
    MyVirtioStateBlk *s = (MyVirtioStateBlk *)priv;

    qemu_irq_pulse(s->irq);

    return 0;
}

static struct libvirtio_ops ops = {
    .vprint = vprintf,
    .mm_alloc = my_alloc,
    .mm_free = my_free,
    .guest_mem_read = my_guest_memory_read,
    .guest_mem_write = my_guest_memory_write,
    .set_irq = my_set_irq,
    .blk_ops = {
        .submit_blk_io = my_submit_blk_io,
        .get_blk_capacity = my_get_blk_capacity,
        .get_capacity = my_get_blk_capacity64,
        .replace_backend = my_replace_blk_backend,
    },
};

void my_virtio_blk_create(hwaddr start, hwaddr size, qemu_irq irq,
                          const char *image_path, bool packed,
                          const MyVirtioDmaConfig *dma)
{
    MyVirtioStateBlk *s = MY_VIRTIO_BLK(qdev_new("my-virtio-blk"));

    qdev_prop_set_uint64(DEVICE(s), "mmio-base", start);
    qdev_prop_set_uint32(DEVICE(s), "mmio-size", size);
    qdev_prop_set_string(DEVICE(s), "image-path",
                         image_path && *image_path ? image_path : "disk.img");
    qdev_prop_set_bit(DEVICE(s), "packed", packed);
    s->iommu = dma ? dma->iommu : NULL;
    s->endpoint_id = dma ? dma->endpoint_id : 0;

    sysbus_realize_and_unref(SYS_BUS_DEVICE(s), &error_fatal);
    my_blk_instance = s;
    sysbus_mmio_map(SYS_BUS_DEVICE(s), 0, start);
    //sysbus_create_simple("my-virtio", start, 0);

    sysbus_connect_irq(SYS_BUS_DEVICE(s), 0, irq);
}

static void my_virtio_blk_release(MyVirtioStateBlk *s)
{
    if (s->rw_bh) {
        qemu_bh_delete(s->rw_bh);
        s->rw_bh = NULL;
    }
    if (s->handle) {
        virtio_mmio_destroy(s->handle);
        s->handle = NULL;
    }
    if (s->backend) {
        virtio_backend_destroy(s->backend);
        s->backend = NULL;
    }
}

#ifdef CONFIG_LIBQEMU
static void my_virtio_blk_exit(Notifier *notifier, void *data)
{
    MyVirtioStateBlk *s = container_of(notifier, MyVirtioStateBlk,
                                     exit_notifier);
    my_virtio_blk_release(s);
}
#endif

static void my_virtio_blk_realize(DeviceState *dev, Error **errp)
{
    MyVirtioStateBlk *s = MY_VIRTIO_BLK(dev);
    SysBusDevice *sbd = SYS_BUS_DEVICE(s);
    struct virtio_mmio_options opts = {
        .packed = s->packed,
        .iommu = s->iommu,
        .endpoint_id = s->endpoint_id,
    };
    struct virtio_backend_config backend_config = {
        .type = VIRTIO_BACKEND_BLK,
    };

    memory_region_init_io(&s->iomem, OBJECT(dev), &my_virtio_blk_mmio_ops, s,
        "my-virtio-blk-regs", s->mmio_size);

    sysbus_init_mmio(sbd, &s->iomem);

    sysbus_init_irq(sbd, &s->irq);

    s->rw_bh = qemu_bh_new(my_blk_rw_bh, s);

    backend_config.u.blk.image_path = s->image_path;
    s->backend = virtio_backend_create(&backend_config);
    if (!s->backend) {
        error_setg(errp, "failed to create my-virtio-blk backend image=%s",
                   s->image_path ? s->image_path : "");
        return;
    }

    s->handle = virtio_mmio_create_ex(VIRTIO_EMU_NAME_BLK,
                                      s->mmio_base, s->mmio_size, &ops,
                                      (void *)s, &opts);
    if (s->handle) {
#ifdef CONFIG_LIBQEMU
        s->exit_notifier.notify = my_virtio_blk_exit;
        qemu_add_exit_notifier(&s->exit_notifier);
        s->exit_registered = true;
#endif
        return;
    }

    error_setg(errp, "failed to create my-virtio-blk protocol device");
}

static void my_virtio_blk_unrealize(DeviceState *dev)
{
    MyVirtioStateBlk *s = MY_VIRTIO_BLK(dev);

#ifdef CONFIG_LIBQEMU
    if (s->exit_registered) {
        qemu_remove_exit_notifier(&s->exit_notifier);
        s->exit_registered = false;
    }
#endif
    my_virtio_blk_release(s);
    if (my_blk_instance == s) {
        my_blk_instance = NULL;
    }
}

size_t my_virtio_blk_checkpoint_size(void)
{
    return my_blk_instance ? virtio_checkpoint_size(my_blk_instance->handle) : 0;
}

int my_virtio_blk_checkpoint_save(void *buf, size_t len)
{
    return my_blk_instance ? virtio_checkpoint_save(my_blk_instance->handle, buf, len) : VIRTIO_CHECKPOINT_EINVALID;
}

int my_virtio_blk_checkpoint_load(const void *buf, size_t len)
{
    return my_blk_instance ? virtio_checkpoint_load(my_blk_instance->handle, buf, len) : VIRTIO_CHECKPOINT_EINVALID;
}

int my_virtio_blk_checkpoint_inflight(void)
{
    return my_blk_instance ? virtio_checkpoint_inflight(my_blk_instance->handle) : 1;
}

int my_virtio_blk_checkpoint_quiesce(void)
{
    return my_blk_instance ? virtio_checkpoint_quiesce(my_blk_instance->handle) : VIRTIO_CHECKPOINT_EINVALID;
}

int my_virtio_blk_checkpoint_resume(void)
{
    return my_blk_instance ? virtio_checkpoint_resume(my_blk_instance->handle) : VIRTIO_CHECKPOINT_EINVALID;
}

const char *my_virtio_blk_checkpoint_image_path(void)
{
    return my_blk_instance ? my_blk_instance->image_path : NULL;
}

int my_virtio_blk_checkpoint_backing(uint64_t *bytes, uint8_t sha256[32])
{
    g_autoptr(GChecksum) sum = NULL;
    uint8_t buf[1 << 20];
    gsize digest_len = 32;
    struct stat st;
    int fd;
    if (!my_blk_instance || !bytes || !sha256 || stat(my_blk_instance->image_path, &st) < 0) return -errno;
    fd = open(my_blk_instance->image_path, O_RDWR | O_BINARY);
    if (fd < 0) return -errno;
    if (fsync(fd) < 0) { int ret = -errno; close(fd); return ret; }
    sum = g_checksum_new(G_CHECKSUM_SHA256);
    for (;;) {
        ssize_t nr = read(fd, buf, sizeof(buf));
        if (nr < 0) { int ret = -errno; close(fd); return ret; }
        if (!nr) break;
        g_checksum_update(sum, buf, nr);
    }
    close(fd);
    g_checksum_get_digest(sum, sha256, &digest_len);
    *bytes = st.st_size;
    return digest_len == 32 ? 0 : -EINVAL;
}

static char *my_virtio_blk_get_backend_file(Object *obj, Error **errp)
{
    MyVirtioStateBlk *s = MY_VIRTIO_BLK(obj);

    return g_strdup(s->image_path ? s->image_path : "");
}

static void my_virtio_blk_set_backend_file(Object *obj, const char *value,
                                         Error **errp)
{
    MyVirtioStateBlk *s = MY_VIRTIO_BLK(obj);
    struct virtio_backend_change change = {
        .type = VIRTIO_BACKEND_CHANGE_BLK,
        .u.blk.image_path = value,
    };
    int ret;

    assert(bql_locked());
    if (!s->handle) {
        error_setg(errp, "my-virtio-blk is not realized; "
                   "use image-path at startup");
        return;
    }
    ret = virtio_replace_backend(s->handle, &change);
    if (ret == -EBUSY) {
        error_setg(errp, "my-virtio-blk is busy: unmount all users and unbind "
                   "the guest virtio_blk driver before replacing its backend");
    } else if (ret < 0) {
        error_setg_errno(errp, -ret,
                         "my-virtio-blk backend replacement failed");
    }
}

static const Property my_virtio_blk_properties[] = {
    DEFINE_PROP_UINT64("mmio-base", MyVirtioStateBlk, mmio_base, 0),
    DEFINE_PROP_UINT32("mmio-size", MyVirtioStateBlk, mmio_size, 0x1000),
    DEFINE_PROP_STRING("image-path", MyVirtioStateBlk, image_path),
    DEFINE_PROP_BOOL("packed", MyVirtioStateBlk, packed, false),
};

static void my_virtio_blk_class_init(ObjectClass *klass, const void* data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);

    device_class_set_props(dc, my_virtio_blk_properties);
    object_class_property_add_str(klass, "backend-file",
                                 my_virtio_blk_get_backend_file,
                                 my_virtio_blk_set_backend_file);
    object_class_property_set_description(klass, "backend-file",
        "Current raw backing file; replace only after guest driver unbind");
    dc->realize = my_virtio_blk_realize;
    dc->unrealize = my_virtio_blk_unrealize;
}

static const TypeInfo my_virtio_blk_info = {
    .name = TYPE_MY_VIRTIO_BLK,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(MyVirtioStateBlk),
    .class_init = my_virtio_blk_class_init,
};

static void my_virtio_blk_types(void)
{
    type_register_static(&my_virtio_blk_info);
}

type_init(my_virtio_blk_types);
