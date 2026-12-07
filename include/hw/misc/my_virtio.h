#ifndef __MY_VIRTIO_H__
#define __MY_VIRTIO_H__

#include <stddef.h>
#include <stdint.h>
#include "hw/irq.h"

#define MY_VIRTIO_IOMMU_RELAY_BASE 0x311e0000ULL
#define MY_VIRTIO_IOMMU_RELAY_SIZE 0x1000ULL

typedef struct MyVirtioDmaConfig {
    void *iommu;
    uint32_t endpoint_id;
} MyVirtioDmaConfig;

void *my_virtio_iommu_create(hwaddr start, hwaddr size, qemu_irq irq,
                             int mode);

void my_virtio_blk_create(hwaddr start, hwaddr size, qemu_irq irq,
                          const char *image_path, bool packed,
                          const MyVirtioDmaConfig *dma);

size_t my_virtio_blk_checkpoint_size(void);
int my_virtio_blk_checkpoint_save(void *buf, size_t len);
int my_virtio_blk_checkpoint_load(const void *buf, size_t len);
int my_virtio_blk_checkpoint_inflight(void);
int my_virtio_blk_checkpoint_quiesce(void);
int my_virtio_blk_checkpoint_resume(void);
const char *my_virtio_blk_checkpoint_image_path(void);
int my_virtio_blk_checkpoint_backing(uint64_t *bytes, uint8_t sha256[32]);
void my_virtio_net_create(hwaddr start, hwaddr size, qemu_irq irq,
                          const char *hostfwd, const char *network,
                          const char *netmask, const char *host_ip,
                          const char *dhcp_start, const char *dns_ip,
                          const char *backend, const char *vde_url,
                          const char *mac, bool packed, const MyVirtioDmaConfig *dma);
void my_virtio_console_create(hwaddr start, hwaddr size, qemu_irq irq,
                              const char *backend, const char *input_path,
                              const char *output_path,
                              const char *telnet_listen, bool packed,
                              const MyVirtioDmaConfig *dma);
void *my_virtio_gpu_create(hwaddr start, hwaddr size, qemu_irq irq,
                           const char *vnc_listen, bool packed,
                           const MyVirtioDmaConfig *dma);
void my_virtio_keyboard_create(hwaddr start, hwaddr size, qemu_irq irq,
                               const char *backend, const char *evdev_path,
                               void *ui, bool packed,
                               const MyVirtioDmaConfig *dma);
void my_virtio_mouse_create(hwaddr start, hwaddr size, qemu_irq irq,
                            const char *backend, const char *evdev_path,
                            void *ui, bool packed,
                            const MyVirtioDmaConfig *dma);
void my_virtio_tablet_create(hwaddr start, hwaddr size, qemu_irq irq,
                             const char *backend, const char *evdev_path,
                             void *ui, bool packed,
                             const MyVirtioDmaConfig *dma);
void my_virtio_genirq_create(hwaddr start, hwaddr size, qemu_irq irq,
                             bool packed, const MyVirtioDmaConfig *dma);

#endif
