#include <stdint.h>
#include <errno.h>
#include <string.h>
#include "virtio_perf_internal.h"
#include "virtio.h"
#include "virtio_wrapper.h"
#include "virtio_mmio.h"
#include "virtio_pci.h"
#include "virtio_blk.h"
#include "virtio_net.h"
#include "virtio_console.h"
#include "virtio_gpu.h"
#include "virtio_input.h"
#include "virtio_genirq.h"
#include "virtio_iommu.h"
#include "virtio_video.h"
#include "virtio_checkpoint.h"

/*
 * Copyright (c) 2026 Beijing Institute of Open Source Chip (BOSC)
 *
 * This program is free software; you can redistribute it and/or modify it
 * under the terms and conditions of the GNU General Public License,
 * version 2 or later, as published by the Free Software Foundation.
 *
 * This program is distributed in the hope it will be useful, but WITHOUT
 * ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
 * FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General Public License for
 * more details.
 *
 * You should have received a copy of the GNU General Public License along with
 * this program.  If not, see <http://www.gnu.org/licenses/>.
 */

struct virtio_wrapper_dev_info {
	const char name[64];
	struct virtio_emulator *(*create)(void);
	struct virtio_pci_dev_type_info pci_info;
};

static struct virtio_wrapper_dev_info virtio_dev_info[] = {
	{
		VIRTIO_EMU_NAME_BLK,
		virtio_blk_emulator_create,
		{ .class_code = 0x01, .subclass = 0x80,
		  .device_cfg_len = sizeof(struct virtio_blk_config) },
	},
	{
		VIRTIO_EMU_NAME_NET,
		virtio_net_emulator_create,
		{ .class_code = 0x02,
		  .device_cfg_len = sizeof(struct virtio_net_config) },
	},
	{
		VIRTIO_EMU_NAME_CONSOLE,
		virtio_console_emulator_create,
		{ .class_code = 0x07, .subclass = 0x80,
		  .device_cfg_len = sizeof(struct virtio_console_config) },
	},
	{
		VIRTIO_EMU_NAME_GPU,
		virtio_gpu_emulator_create,
		{ .class_code = 0x03, .subclass = 0x80,
		  .device_cfg_len = sizeof(struct virtio_gpu_config) },
	},
	{
		VIRTIO_EMU_NAME_KEYBOARD,
		virtio_keyboard_emulator_create,
		{ .class_code = 0x09, .subclass = 0x00,
		  .device_cfg_len = sizeof(struct virtio_input_config) },
	},
	{
		VIRTIO_EMU_NAME_MOUSE,
		virtio_mouse_emulator_create,
		{ .class_code = 0x09, .subclass = 0x02,
		  .device_cfg_len = sizeof(struct virtio_input_config) },
	},
	{
		VIRTIO_EMU_NAME_TABLET,
		virtio_tablet_emulator_create,
		{ .class_code = 0x09, .subclass = 0x02,
		  .device_cfg_len = sizeof(struct virtio_input_config) },
	},
	{
		VIRTIO_EMU_NAME_GENIRQ,
		virtio_genirq_emulator_create,
		{ .class_code = 0xff, .subclass = 0x00,
		  .device_cfg_len = sizeof(struct virtio_genirq_config) },
	},
	{
		VIRTIO_EMU_NAME_IOMMU,
		virtio_iommu_emulator_create,
		{ .class_code = 0x08, .subclass = 0x06,
		  .device_cfg_len = sizeof(struct virtio_iommu_config) },
	},
	{
		VIRTIO_EMU_NAME_VIDEO,
		virtio_video_emulator_create,
		{ .class_code = 0x04, .device_cfg_len = 8 },
	},
	{
		VIRTIO_EMU_NAME_VIDEO_CAPTURE,
		virtio_video_capture_emulator_create,
		{ .class_code = 0x04, .device_cfg_len = 12 }
	},
	{
		VIRTIO_EMU_NAME_VIDEO_TX,
		virtio_video_tx_emulator_create,
		{ .class_code = 0x04, .device_cfg_len = 12 }
	},
};

#define VIRTIO_DEV_INFO_CNT (sizeof(virtio_dev_info) / sizeof(virtio_dev_info[0]))

static const struct virtio_wrapper_dev_info *virtio_find_dev_info(const char *name)
{
	int i;

	if (!name)
		return NULL;

	for (i = 0; i < VIRTIO_DEV_INFO_CNT; i++) {
		if (!strcmp(virtio_dev_info[i].name, name))
			return &virtio_dev_info[i];
	}

	return NULL;
}

void virtio_process_req(virtio_handle_t handle)
{
	struct virtio_mmio_dev *dev = handle;
	struct libvirtio_callback *cb;

	if (!dev || dev->backend_changing)
		return;

	cb = &dev->cb;
	if (!cb || !cb->process_req)
		return;

	vperf_batch_begin(&dev->dev);
	dev->processing_depth++;
	cb->process_req(cb->data);
	dev->processing_depth--;
	vperf_batch_end(&dev->dev);
}

int virtio_replace_backend(virtio_handle_t handle,
			  const struct virtio_backend_change *change)
{
	struct virtio_mmio_dev *mdev = handle;
	int ret;

	if (!change)
		return -EINVAL;
	ret = virtio_mmio_check_backend_change(handle);
	if (ret)
		return ret;
	if (!mdev->dev.emu || !mdev->dev.emu->replace_backend)
		return -EOPNOTSUPP;
	mdev->backend_changing = true;
	ret = mdev->dev.emu->replace_backend(&mdev->dev, change);
	mdev->backend_changing = false;
	return ret;
}

int virtio_receive(virtio_handle_t handle, void *buf, int len)
{
	struct virtio_mmio_dev *dev = handle;
	struct libvirtio_callback *cb;

	if (!dev)
		return -1;

	cb = &dev->cb;
	if (!cb || !cb->receive)
		return -1;

	return cb->receive(buf, len, cb->data);
}

int virtio_mmio_read(virtio_handle_t handle, uint64_t addr,
		     uint32_t *val, int len)
{
	struct virtio_mmio_dev *dev = handle;

	if (!dev)
		return -1;

	return virtio_dev_mmio_read(dev, (uint32_t)(addr - dev->start), val, len);
}

int virtio_mmio_write(virtio_handle_t handle, uint64_t addr, uint32_t val,
		      int len, int *is_doorbell)
{
	struct virtio_mmio_dev *dev = handle;

	if (!dev)
		return -1;
	if (is_doorbell)
		*is_doorbell = 0;
	if (dev->checkpoint_blocked &&
	    addr - dev->start == VMM_VIRTIO_MMIO_QUEUE_NOTIFY)
		return 0;

	return virtio_dev_mmio_write(dev, (uint32_t)(addr - dev->start), val, len,
				     is_doorbell);
}

void virtio_mmio_show_all(void)
{
	virtio_mmio_dev_show_all();
}

virtio_handle_t virtio_mmio_create_ex(const char *name, uint64_t start, int len,
				      struct libvirtio_ops *ops, void *priv,
				      const struct virtio_mmio_options *opts)
{
	struct virtio_mmio_dev *dev;
	const struct virtio_wrapper_dev_info *dev_info;
	struct virtio_emulator *emu;
	struct virtio_mmio_options iommu_opts;

	if (name && !strcmp(name, VIRTIO_EMU_NAME_IOMMU) &&
	    (!opts || !opts->modern)) {
		memset(&iommu_opts, 0, sizeof(iommu_opts));
		if (opts)
			iommu_opts = *opts;
		iommu_opts.modern = true;
		opts = &iommu_opts;
	}

	dev = virtio_dev_mmio_create_ex(start, start + len, ops, opts);
	if (!dev)
		return NULL;

	dev->priv = priv;

	dev_info = virtio_find_dev_info(name);
	emu = dev_info ? dev_info->create() : NULL;
	if (!emu) {
		list_del(&dev->list);
		if (ops && ops->mm_free)
			ops->mm_free((uint64_t)(uintptr_t)dev, sizeof(*dev));
		return NULL;
	}

	if (virtio_mmio_dev_connect(name, dev, emu)) {
		if (dev->dev.emu && dev->dev.emu->disconnect)
			dev->dev.emu->disconnect(&dev->dev);
		list_del(&dev->list);
		if (ops && ops->mm_free)
			ops->mm_free((uint64_t)(uintptr_t)dev, sizeof(*dev));
		return NULL;
	}

	vperf_auto(&dev->dev);
	return dev;
}

void virtio_mmio_destroy(virtio_handle_t handle)
{
	struct virtio_mmio_dev *dev = handle;

	if (!dev)
		return;
	virtio_perf_close(handle);
	if (dev->dev.emu && dev->dev.emu->disconnect)
		dev->dev.emu->disconnect(&dev->dev);
	virtio_clear_addr_trans_tables(&dev->dev);
	list_del(&dev->list);
	if (dev->ops && dev->ops->mm_free)
		dev->ops->mm_free((uint64_t)(uintptr_t)dev, sizeof(*dev));
}

/* The outer transport record is deliberately a byte ABI.  It contains no
 * pointers and does not depend on host alignment or byte order. */
#define VIRTIO_CPT_CONFIG_SIZE 0x74U
#define VIRTIO_CPT_QUEUE_SIZE  0x28U
#define VIRTIO_CPT_HEADER_SIZE 0x18U

static void cpt_put_config(uint8_t *p, const struct virtio_mmio_config *c)
{
    const uint8_t *v = (const uint8_t *)c;
    for (unsigned int i = 0; i < sizeof(*c) / sizeof(uint32_t); i++) {
        uint32_t n;
        memcpy(&n, v + i * 4, sizeof(n));
        my_cpt_put_le32(p + i * 4, n);
    }
}

static void cpt_get_config(struct virtio_mmio_config *c, const uint8_t *p)
{
    uint8_t *v = (uint8_t *)c;
    memset(c, 0, sizeof(*c));
    for (unsigned int i = 0; i < sizeof(*c) / sizeof(uint32_t); i++) {
        uint32_t n = my_cpt_get_le32(p + i * 4);
        memcpy(v + i * 4, &n, sizeof(n));
    }
}

static void cpt_put_queue(uint8_t *p, const struct virtio_mmio_queue_state *q)
{
    my_cpt_put_le32(p + 0x00, q->num);
    my_cpt_put_le32(p + 0x04, q->align);
    my_cpt_put_le32(p + 0x08, q->pfn);
    my_cpt_put_le32(p + 0x0c, q->ready);
    my_cpt_put_le64(p + 0x10, q->desc);
    my_cpt_put_le64(p + 0x18, q->avail);
    my_cpt_put_le64(p + 0x20, q->used);
}

static void cpt_get_queue(struct virtio_mmio_queue_state *q, const uint8_t *p)
{
    memset(q, 0, sizeof(*q));
    q->num = my_cpt_get_le32(p + 0x00);
    q->align = my_cpt_get_le32(p + 0x04);
    q->pfn = my_cpt_get_le32(p + 0x08);
    q->ready = my_cpt_get_le32(p + 0x0c);
    q->desc = my_cpt_get_le64(p + 0x10);
    q->avail = my_cpt_get_le64(p + 0x18);
    q->used = my_cpt_get_le64(p + 0x20);
}

size_t virtio_checkpoint_size(virtio_handle_t handle)
{
	struct virtio_mmio_dev *dev = handle;
	size_t emu_size = 0;

	if (!dev)
		return 0;
	if (dev->dev.emu && dev->dev.emu->checkpoint_size)
		emu_size = dev->dev.emu->checkpoint_size(&dev->dev);
	return VIRTIO_CPT_HEADER_SIZE + VIRTIO_CPT_CONFIG_SIZE +
		VMM_VIRTIO_MMIO_MAX_VQ * VIRTIO_CPT_QUEUE_SIZE + 16 + emu_size;
}

int virtio_checkpoint_save(virtio_handle_t handle, void *buf, size_t len)
{
	struct virtio_mmio_dev *dev = handle;
	size_t need = virtio_checkpoint_size(handle);
	size_t emu_size = need - VIRTIO_CPT_HEADER_SIZE - VIRTIO_CPT_CONFIG_SIZE -
		VMM_VIRTIO_MMIO_MAX_VQ * VIRTIO_CPT_QUEUE_SIZE - 16;
	uint8_t *p = buf;

	if (!dev || !buf || len < need)
		return VIRTIO_EINVALID;
	memset(buf, 0, need);
	my_cpt_put_le32(p + 0x00, MY_VIRTIO_CPT_MAGIC);
	my_cpt_put_le32(p + 0x04, MY_VIRTIO_CPT_VERSION);
	my_cpt_put_le32(p + 0x08, need);
	my_cpt_put_le32(p + 0x0c, emu_size);
	my_cpt_put_le32(p + 0x10, VIRTIO_CPT_CONFIG_SIZE);
	my_cpt_put_le32(p + 0x14, VMM_VIRTIO_MMIO_MAX_VQ);
	p += VIRTIO_CPT_HEADER_SIZE;
	cpt_put_config(p, &dev->config);
	p += VIRTIO_CPT_CONFIG_SIZE;
	for (unsigned int i = 0; i < VMM_VIRTIO_MMIO_MAX_VQ; i++) {
		cpt_put_queue(p, &dev->queues[i]);
		p += VIRTIO_CPT_QUEUE_SIZE;
	}
	my_cpt_put_le64(p + 0x00, dev->dev.guest_features);
	my_cpt_put_le64(p + 0x08, dev->dev.transport_features);
	p += 16;
	if (emu_size && dev->dev.emu->checkpoint_save)
		return dev->dev.emu->checkpoint_save(&dev->dev, p, emu_size);
	return VIRTIO_OK;
}

int virtio_checkpoint_load(virtio_handle_t handle, const void *buf, size_t len)
{
	struct virtio_mmio_dev *dev = handle;
	const uint8_t *p = buf;
	size_t expected, emu_size;

	if (!dev || !buf || len < VIRTIO_CPT_HEADER_SIZE +
	    VIRTIO_CPT_CONFIG_SIZE + VMM_VIRTIO_MMIO_MAX_VQ * VIRTIO_CPT_QUEUE_SIZE + 16 ||
	    my_cpt_get_le32(p + 0x00) != MY_VIRTIO_CPT_MAGIC ||
	    my_cpt_get_le32(p + 0x04) != MY_VIRTIO_CPT_VERSION ||
	    my_cpt_get_le32(p + 0x08) != len ||
	    my_cpt_get_le32(p + 0x10) != VIRTIO_CPT_CONFIG_SIZE ||
	    my_cpt_get_le32(p + 0x14) != VMM_VIRTIO_MMIO_MAX_VQ)
		return VIRTIO_EINVALID;
	expected = dev->dev.emu && dev->dev.emu->checkpoint_size ?
		dev->dev.emu->checkpoint_size(&dev->dev) : 0;
	emu_size = my_cpt_get_le32(p + 0x0c);
	if (emu_size != expected || len != VIRTIO_CPT_HEADER_SIZE +
	    VIRTIO_CPT_CONFIG_SIZE + VMM_VIRTIO_MMIO_MAX_VQ * VIRTIO_CPT_QUEUE_SIZE +
	    16 + emu_size)
		return VIRTIO_EINVALID;
	p += VIRTIO_CPT_HEADER_SIZE;
	cpt_get_config(&dev->config, p);
	p += VIRTIO_CPT_CONFIG_SIZE;
	for (unsigned int i = 0; i < VMM_VIRTIO_MMIO_MAX_VQ; i++) {
		cpt_get_queue(&dev->queues[i], p);
		p += VIRTIO_CPT_QUEUE_SIZE;
	}
	dev->dev.guest_features = my_cpt_get_le64(p + 0x00);
	dev->dev.transport_features = my_cpt_get_le64(p + 0x08);
	p += 16;
	if (expected && dev->dev.emu->checkpoint_load)
		return dev->dev.emu->checkpoint_load(&dev->dev, p, expected);
	return VIRTIO_OK;
}

int virtio_checkpoint_quiesce(virtio_handle_t handle)
{
	struct virtio_mmio_dev *dev = handle;
	if (!dev || !dev->dev.emu_data) {
		return VIRTIO_EINVALID;
	}
	dev->checkpoint_blocked = true;
	if (virtio_checkpoint_inflight(handle)) {
		dev->checkpoint_blocked = false;
		return VIRTIO_EBUSY;
	}
	return VIRTIO_OK;
}

int virtio_checkpoint_resume(virtio_handle_t handle)
{
	struct virtio_mmio_dev *dev = handle;
	if (!dev)
		return VIRTIO_EINVALID;
	dev->checkpoint_blocked = false;
	return VIRTIO_OK;
}

int virtio_checkpoint_inflight(virtio_handle_t handle)
{
	struct virtio_mmio_dev *dev = handle;
	if (!dev) {
		return 1;
	}
	if (dev->config.interrupt_state || dev->processing_depth ||
	    dev->backend_changing) {
		return 1;
	}
	if (dev->dev.emu && dev->dev.emu->checkpoint_inflight) {
		return dev->dev.emu->checkpoint_inflight(&dev->dev);
	}
	return 0;
}

virtio_handle_t virtio_mmio_create(const char *name, uint64_t start, int len,
				   struct libvirtio_ops *ops, void *priv)
{
	return virtio_mmio_create_ex(name, start, len, ops, priv, NULL);
}

virtio_handle_t virtio_pci_ecam_create(const char *name, uint64_t ecam_base,
				       uint64_t ecam_size,
				       uint64_t bar_base, uint64_t bar_size,
				       struct libvirtio_ops *ops, void *priv)
{
	return virtio_pci_ecam_dev_create(name, ecam_base, ecam_size, bar_base,
					  bar_size, ops, priv);
}

int virtio_pci_ecam_read(virtio_handle_t handle, uint64_t offset,
			 void *dst, int len)
{
	return virtio_pci_ecam_dev_read(handle, offset, dst, len);
}

int virtio_pci_ecam_write(virtio_handle_t handle, uint64_t offset,
			  void *src, int len)
{
	return virtio_pci_ecam_dev_write(handle, offset, src, len);
}

int virtio_pci_bar_read(virtio_handle_t ecam_handle,
			uint64_t offset, void *dst, int len)
{
	return virtio_pci_ecam_dev_bar_read(ecam_handle, offset, dst, len);
}

int virtio_pci_bar_write(virtio_handle_t ecam_handle,
			 uint64_t offset, void *src, int len,
			 int *is_doorbell)
{
	return virtio_pci_ecam_dev_bar_write(ecam_handle, offset, src, len,
					     is_doorbell);
}

virtio_handle_t virtio_pci_create(const char *name, virtio_handle_t ecam_handle,
				  uint32_t bdf)
{
	const struct virtio_wrapper_dev_info *dev_info;
	struct virtio_emulator *emu;

	dev_info = virtio_find_dev_info(name);
	if (!dev_info)
		return NULL;

	emu = dev_info->create();
	if (!emu)
		return NULL;

	return virtio_pci_dev_create(name, ecam_handle, bdf, emu,
				     &dev_info->pci_info);
}
