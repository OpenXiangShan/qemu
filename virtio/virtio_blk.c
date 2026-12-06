#include <stddef.h>
#include <string.h>
#include "virtio_perf_internal.h"
#include "virtio_wrapper.h"
#include "virtio.h"
#include "virtio_mmio.h"
#include "virtio_blk.h"
#include "virtio_ids.h"
#include "virtio_ring.h"
#include "utils.h"
#include "fifo.h"
#include "virtio_checkpoint.h"

/**
 * Copyright (c) 2013 Anup Patel.
 * All rights reserved.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 2, or (at your option)
 * any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program; if not, write to the Free Software
 * Foundation, Inc., 675 Mass Ave, Cambridge, MA 02139, USA.
 *
 * @file virtio_blk.c
 * @author Anup Patel (anup@brainfault.org)
 * @brief VirtIO based block device Emulator.
 */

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

#define VIRTIO_BLK_QUEUE_SIZE		128
#define VIRTIO_BLK_IO_QUEUE		0
#define VIRTIO_BLK_NUM_QUEUES		1
#define VIRTIO_BLK_SECTOR_SIZE		512
#define VIRTIO_BLK_DISK_SEG_MAX		(VIRTIO_BLK_QUEUE_SIZE - 2)

struct virtio_blk_dev_req {
	struct virtio_queue		*vq;
	uint16_t			head;
	struct virtio_iovec		*read_iov;
	uint32_t			read_iov_cnt;
	uint32_t			len;
	struct virtio_iovec		status_iov;
	void				*data;
	//struct vdisk_request		r;
};

struct virtio_blk_dev {
	struct virtio_device		*vdev;

	struct virtio_queue		vqs[VIRTIO_BLK_NUM_QUEUES];
	struct virtio_iovec		iov[VIRTIO_BLK_QUEUE_SIZE];
	struct virtio_blk_dev_req	reqs[VIRTIO_BLK_QUEUE_SIZE];
	uint64_t			features;

	struct virtio_blk_config 	config;

	struct fifo *req_process;
};

#define VIRTIO_BLK_CPT_MAGIC 0x324b4c42U /* BLK2 */
#define VIRTIO_BLK_CPT_SIZE  0x500U
#define VIRTIO_BLK_CPT_QUEUE 0x080U
#define VIRTIO_BLK_CPT_PACKED 0x100U

static void blk_put_config(uint8_t *p, const struct virtio_blk_config *c)
{
    my_cpt_put_le64(p + 0x00, c->capacity);
    my_cpt_put_le32(p + 0x08, c->size_max);
    my_cpt_put_le32(p + 0x0c, c->seg_max);
    my_cpt_put_le16(p + 0x10, c->geometry.cylinders);
    p[0x12] = c->geometry.heads;
    p[0x13] = c->geometry.sectors;
    my_cpt_put_le32(p + 0x14, c->blk_size);
    p[0x18] = c->physical_block_exp;
    p[0x19] = c->alignment_offset;
    my_cpt_put_le16(p + 0x1a, c->min_io_size);
    my_cpt_put_le32(p + 0x1c, c->opt_io_size);
    p[0x20] = c->wce;
    my_cpt_put_le16(p + 0x22, c->num_queues);
    my_cpt_put_le32(p + 0x24, c->max_discard_sectors);
    my_cpt_put_le32(p + 0x28, c->max_discard_seg);
    my_cpt_put_le32(p + 0x2c, c->discard_sector_alignment);
    my_cpt_put_le32(p + 0x30, c->max_write_zeroes_sectors);
    my_cpt_put_le32(p + 0x34, c->max_write_zeroes_seg);
    p[0x38] = c->write_zeroes_may_unmap;
}

static void blk_get_config(struct virtio_blk_config *c, const uint8_t *p)
{
    memset(c, 0, sizeof(*c));
    c->capacity = my_cpt_get_le64(p + 0x00);
    c->size_max = my_cpt_get_le32(p + 0x08);
    c->seg_max = my_cpt_get_le32(p + 0x0c);
    c->geometry.cylinders = my_cpt_get_le16(p + 0x10);
    c->geometry.heads = p[0x12];
    c->geometry.sectors = p[0x13];
    c->blk_size = my_cpt_get_le32(p + 0x14);
    c->physical_block_exp = p[0x18];
    c->alignment_offset = p[0x19];
    c->min_io_size = my_cpt_get_le16(p + 0x1a);
    c->opt_io_size = my_cpt_get_le32(p + 0x1c);
    c->wce = p[0x20];
    c->num_queues = my_cpt_get_le16(p + 0x22);
    c->max_discard_sectors = my_cpt_get_le32(p + 0x24);
    c->max_discard_seg = my_cpt_get_le32(p + 0x28);
    c->discard_sector_alignment = my_cpt_get_le32(p + 0x2c);
    c->max_write_zeroes_sectors = my_cpt_get_le32(p + 0x30);
    c->max_write_zeroes_seg = my_cpt_get_le32(p + 0x34);
    c->write_zeroes_may_unmap = p[0x38];
}

static void blk_put_queue(uint8_t *p, const struct virtio_queue *q)
{
    my_cpt_put_le32(p + 0x00, q->layout);
    my_cpt_put_le16(p + 0x04, q->last_avail_idx);
    my_cpt_put_le16(p + 0x06, q->last_used_signalled);
    p[0x08] = q->last_used_signalled_valid;
    p[0x09] = q->last_avail_wrap_counter;
    p[0x0a] = q->used_wrap_counter;
    my_cpt_put_le16(p + 0x0c, q->used_idx);
    my_cpt_put_le32(p + 0x10, q->desc_count);
    my_cpt_put_le32(p + 0x14, q->align);
    my_cpt_put_le64(p + 0x18, q->guest_pfn);
    my_cpt_put_le64(p + 0x20, q->guest_page_size);
    my_cpt_put_le64(p + 0x28, q->guest_addr);
    my_cpt_put_le64(p + 0x30, q->total_size);
    my_cpt_put_le32(p + 0x38, q->vring.num);
    my_cpt_put_le64(p + 0x40, q->vring.desc_pa);
    my_cpt_put_le64(p + 0x48, q->vring.avail_pa);
    my_cpt_put_le64(p + 0x50, q->vring.used_pa);
    for (unsigned int i = 0; i < VIRTIO_QUEUE_MAX_DESC; i++) {
        uint8_t *e = p - VIRTIO_BLK_CPT_QUEUE + VIRTIO_BLK_CPT_PACKED + i * 4;
        e[0] = q->packed_pending[i].valid;
        my_cpt_put_le16(e + 2, q->packed_pending[i].ndescs);
    }
}

static void blk_get_queue(struct virtio_queue *q, const uint8_t *p,
                          struct virtio_device *dev)
{
    memset(q, 0, sizeof(*q));
    q->layout = my_cpt_get_le32(p + 0x00);
    q->last_avail_idx = my_cpt_get_le16(p + 0x04);
    q->last_used_signalled = my_cpt_get_le16(p + 0x06);
    q->last_used_signalled_valid = p[0x08];
    q->last_avail_wrap_counter = p[0x09];
    q->used_wrap_counter = p[0x0a];
    q->used_idx = my_cpt_get_le16(p + 0x0c);
    q->desc_count = my_cpt_get_le32(p + 0x10);
    q->align = my_cpt_get_le32(p + 0x14);
    q->guest_pfn = my_cpt_get_le64(p + 0x18);
    q->guest_page_size = my_cpt_get_le64(p + 0x20);
    q->guest_addr = my_cpt_get_le64(p + 0x28);
    q->host_addr = 0;
    q->total_size = my_cpt_get_le64(p + 0x30);
    q->vring.num = my_cpt_get_le32(p + 0x38);
    q->vring.desc_pa = my_cpt_get_le64(p + 0x40);
    q->vring.avail_pa = my_cpt_get_le64(p + 0x48);
    q->vring.used_pa = my_cpt_get_le64(p + 0x50);
    for (unsigned int i = 0; i < VIRTIO_QUEUE_MAX_DESC; i++) {
        const uint8_t *e = p - VIRTIO_BLK_CPT_QUEUE + VIRTIO_BLK_CPT_PACKED + i * 4;
        q->packed_pending[i].valid = e[0];
        q->packed_pending[i].ndescs = my_cpt_get_le16(e + 2);
    }
    q->vdev = dev;
}

static size_t virtio_blk_checkpoint_size(struct virtio_device *dev)
{
    return VIRTIO_BLK_CPT_SIZE;
}

static int virtio_blk_checkpoint_save(struct virtio_device *dev, void *buf,
				      size_t len)
{
	struct virtio_blk_dev *vbdev = dev->emu_data;
    uint8_t *state = buf;

    if (len != VIRTIO_BLK_CPT_SIZE)
		return VIRTIO_EINVALID;
	for (unsigned int i = 0; i < VIRTIO_BLK_QUEUE_SIZE; i++) {
		if (vbdev->reqs[i].read_iov || vbdev->reqs[i].data)
			return VIRTIO_EBUSY;
	}
    memset(state, 0, len);
    my_cpt_put_le32(state + 0x00, VIRTIO_BLK_CPT_MAGIC);
    my_cpt_put_le32(state + 0x04, 2);
    my_cpt_put_le32(state + 0x08, len);
    my_cpt_put_le64(state + 0x10, vbdev->features);
    blk_put_config(state + 0x18, &vbdev->config);
    blk_put_queue(state + VIRTIO_BLK_CPT_QUEUE, &vbdev->vqs[0]);
	return VIRTIO_OK;
}

static int virtio_blk_checkpoint_load(struct virtio_device *dev,
				      const void *buf, size_t len)
{
	struct virtio_blk_dev *vbdev = dev->emu_data;
    const uint8_t *state = buf;

    if (len != VIRTIO_BLK_CPT_SIZE ||
        my_cpt_get_le32(state + 0x00) != VIRTIO_BLK_CPT_MAGIC ||
        my_cpt_get_le32(state + 0x04) != 2 ||
        my_cpt_get_le32(state + 0x08) != len)
        return VIRTIO_EINVALID;
    vbdev->features = my_cpt_get_le64(state + 0x10);
    blk_get_config(&vbdev->config, state + 0x18);
    blk_get_queue(&vbdev->vqs[0], state + VIRTIO_BLK_CPT_QUEUE, dev);
    return VIRTIO_OK;
}

static int virtio_blk_checkpoint_inflight(struct virtio_device *dev)
{
    struct virtio_blk_dev *vbdev = dev->emu_data;
    if (virtio_queue_available(&vbdev->vqs[0])) {
        return 1;
    }
    for (unsigned int i = 0; i < VIRTIO_BLK_QUEUE_SIZE; i++) {
        if (vbdev->reqs[i].read_iov || vbdev->reqs[i].data) {
            return 1;
        }
    }
    return 0;
}

static void virtio_blk_req_complete(struct virtio_device *dev,
				    struct virtio_blk_dev *vbdev,
				    struct virtio_blk_dev_req *req,
				    uint8_t flags, uint8_t status)
{
	int queueid = req->vq - vbdev->vqs;

	if (req->read_iov && req->len && req->data &&
	    (flags == MY_BLK_REQ_READ)) {
		if (virtio_buf_to_iovec_write(dev, req->read_iov,
					      req->read_iov_cnt, req->data,
					      req->len) != req->len)
			status = VMM_VIRTIO_BLK_S_IOERR;
	}

	if (req->read_iov) {
		my_free(dev, (uint64_t)req->read_iov,
			req->read_iov_cnt * sizeof(struct virtio_iovec));
		req->read_iov = NULL;
		req->read_iov_cnt = 0;
	}
	if (req->data) {
		my_free(dev, (uint64_t)req->data, req->len);
		req->data = NULL;
	}

	vperf_phase(dev, VPERF_STATUS);
	virtio_buf_to_iovec_write(dev, &req->status_iov, 1, &status, 1);

	virtio_queue_set_used_elem(req->vq, req->head, req->len);

	if (virtio_queue_should_signal(req->vq)) {
		//my_print(dev, "####### %s need signal!!!\n", __FUNCTION__);
		if (dev->vn && dev->vn->notify) {
			uint64_t perf_start = vperf_now(dev, VPERF_REQUEST);
			int perf_result;

			perf_result = dev->vn->notify(dev, queueid);
			vperf_span(dev, VPERF_NOTIFY, perf_start, 0, 0, 0,
				   perf_result, queueid, 0);
		}
	}
	vperf_req_result(dev, status);
}

static void virtio_blk_req_process(void *data)
{
	int rc;
	uint16_t head;
	uint32_t i, iov_cnt, len;
	struct virtio_blk_dev *vbdev = (struct virtio_blk_dev *)data;
	struct virtio_device *dev = vbdev->vdev;
	struct virtio_queue *vq = &vbdev->vqs[VIRTIO_BLK_IO_QUEUE];
	struct virtio_blk_dev_req *req;
	struct virtio_blk_outhdr hdr;

	while (virtio_queue_available(vq)) {
		vperf_req_begin(dev, vq);
		rc = virtio_queue_get_iovec(vq, vbdev->iov,
					    &iov_cnt, &len, &head);
		if (rc) {
			my_print(dev, "%s: failed to get iovec (error %d)\n",
				 __FUNCTION__, rc);
			goto perf_next;
		}

		if (head >= VIRTIO_BLK_QUEUE_SIZE) {
			my_print(dev, "%s: invalid request head=%u\n",
				 __FUNCTION__, head);
			virtio_queue_set_used_elem(vq, head, 0);
			goto perf_next;
		}

		req = &vbdev->reqs[head];

		req->vq = vq;
		req->head = head;
		req->read_iov = NULL;
		req->read_iov_cnt = 0;
		req->len = 0;
		for (i = 1; i < (iov_cnt - 1); i++) {
			req->len += vbdev->iov[i].len;
		}
		req->status_iov.addr = vbdev->iov[iov_cnt - 1].addr;
		req->status_iov.len = vbdev->iov[iov_cnt - 1].len;

		vperf_phase(dev, VPERF_HEADER);
		len = virtio_iovec_to_buf_read(dev, &vbdev->iov[0], 1,
					       &hdr, sizeof(hdr));
		if (len < sizeof(hdr)) {
			virtio_queue_set_used_elem(req->vq, req->head, 0);
			goto perf_next;
		}

		vperf_req_meta(dev, hdr.sector, req->len, hdr.type);
		vperf_phase(dev, VPERF_PAYLOAD);
		switch (hdr.type) {
		case VMM_VIRTIO_BLK_T_IN:
			//my_print(dev, "######## %s VMM_VIRTIO_BLK_T_IN\n", __FUNCTION__);
			req->data = (void *)my_alloc(dev, req->len);
			if (!req->data) {
				my_print(dev, "%s: %s malloc failed, len:%d\n", __FUNCTION__, VMM_VIRTIO_BLK_T_IN, req->len);
				goto perf_next;
			}
			len = sizeof(struct virtio_iovec) * (iov_cnt - 2);
			req->read_iov = (struct virtio_iovec *)my_alloc(dev, len);
			if (!req->read_iov) {
				my_print(dev, "%s: %s malloc failed, len:%d\n", __FUNCTION__, VMM_VIRTIO_BLK_T_IN, req->len);
				goto perf_next;
			}
			req->read_iov_cnt = iov_cnt - 2;
			for (i = 0; i < req->read_iov_cnt; i++) {
				req->read_iov[i].addr = vbdev->iov[i + 1].addr;
				req->read_iov[i].len = vbdev->iov[i + 1].len;
			}
			//my_print(dev, "%s: VIRTIO_BLK_T_IN dev=%s "
			//	 "hdr.sector=0x%lx req->len=%d\n",
			//	 __FUNCTION__, dev->name,
			//	 (u64)hdr.sector, req->len);
			if (my_submit_blk_request(dev, hdr.sector, req->data, req->len, MY_BLK_REQ_READ)) {
				my_print(dev, "%s: submit_blk_request failed\n", __FUNCTION__);
				goto perf_next;
			}
			virtio_blk_req_complete(dev, vbdev, req, MY_BLK_REQ_READ, VMM_VIRTIO_BLK_S_OK);

			break;
		case VMM_VIRTIO_BLK_T_OUT:
			//my_print(dev, "######## %s VMM_VIRTIO_BLK_T_OUT\n", __FUNCTION__);
			req->data = (void *)my_alloc(dev, req->len);
			if (!req->data) {
				my_print(dev, "%s: %s malloc failed, len:%d\n", __FUNCTION__, VMM_VIRTIO_BLK_T_IN, req->len);
				goto perf_next;
			}
			if (virtio_iovec_to_buf_read(dev, &vbdev->iov[1],
						     iov_cnt - 2, req->data,
						     req->len) != req->len) {
				virtio_blk_req_complete(dev, vbdev, req,
					MY_BLK_REQ_WRITE, VMM_VIRTIO_BLK_S_IOERR);
				break;
			}
			//my_print(dev, "%s: VIRTIO_BLK_T_OUT dev=%s "
			//	 "hdr.sector=0x%lx req->len=%d\n",
			//	 __FUNCTION__, dev->name,
			//	 (u64)hdr.sector, req->len);
			if (my_submit_blk_request(dev, hdr.sector, req->data, req->len, MY_BLK_REQ_WRITE)) {
				my_print(dev, "%s: submit_blk_request failed\n", __FUNCTION__);
				goto perf_next;
			}
			virtio_blk_req_complete(dev, vbdev, req, MY_BLK_REQ_WRITE, VMM_VIRTIO_BLK_S_OK);

			break;
		case VMM_VIRTIO_BLK_T_FLUSH:
			//my_print(dev, "######## %s VMM_VIRTIO_BLK_T_FLUSH\n", __FUNCTION__);
			virtio_blk_req_complete(dev, vbdev, req, MY_BLK_REQ_FLUSH, VMM_VIRTIO_BLK_S_OK);
			break;
		case VMM_VIRTIO_BLK_T_GET_ID:
		{
			const char id[VMM_VIRTIO_BLK_ID_BYTES] = "my-virtio-blk";

			if (iov_cnt > 2) {
				virtio_buf_to_iovec_write(dev, &vbdev->iov[1],
							  iov_cnt - 2,
							  (void *)id, sizeof(id));
			}
			virtio_blk_req_complete(dev, vbdev, req, 0,
						VMM_VIRTIO_BLK_S_OK);
			break;
		}
		default:
			my_print(dev, "%s: unhandled hdr.type=%d\n",
				 __FUNCTION__, hdr.type);
			virtio_blk_req_complete(dev, vbdev, req, 0,
						VMM_VIRTIO_BLK_S_UNSUPP);
			break;
		}
perf_next:
		vperf_req_end(dev);
	}
	vperf_req_end(dev);

}

static uint64_t virtio_blk_get_host_features(struct virtio_device *dev)
{
	return	1UL << VMM_VIRTIO_BLK_F_SEG_MAX
		| 1UL << VMM_VIRTIO_BLK_F_BLK_SIZE
		| 1UL << VMM_VIRTIO_BLK_F_FLUSH
		| 1UL << VMM_VIRTIO_RING_F_EVENT_IDX;
#if 0
		| 1UL << VMM_VIRTIO_RING_F_INDIRECT_DESC;
#endif
}

static void virtio_blk_set_guest_features(struct virtio_device *dev,
					  uint32_t select, uint32_t features)
{
	struct virtio_blk_dev *vbdev = dev->emu_data;

	//my_print(dev, "%s select:0x%x features:0x%x\n", __FUNCTION__, select, features);

	if (1 < select)
		return;

	vbdev->features &= ~((u64)UINT_MAX << (select * 32));
	vbdev->features |= ((u64)features << (select * 32));
}

static int virtio_blk_init_vq(struct virtio_device *dev, uint32_t vq,
			      uint32_t page_size, uint32_t align, uint32_t pfn)
{
	int ret;
	struct virtio_blk_dev *vbdev = dev->emu_data;

	// my_print(dev, "%s vq:0x%x page_size:0x%x align:0x%x pfn:0x%x\n",
	// __FUNCTION__, vq, page_size, align, pfn);

	switch (vq) {
	case VIRTIO_BLK_IO_QUEUE:
		ret = virtio_queue_setup(dev, &vbdev->vqs[vq], pfn, page_size,
					 (vbdev->vqs[vq].desc_count
					      ? vbdev->vqs[vq].desc_count
					      : VIRTIO_BLK_QUEUE_SIZE),
					 align);
		break;
	default:
		ret = -1;
		break;
	};

	return ret;
}

static int virtio_blk_init_vq_addr(struct virtio_device *dev, uint32_t vq,
				   uint64_t desc_addr, uint64_t avail_addr,
				   uint64_t used_addr, uint32_t size)
{
	int ret;
	struct virtio_blk_dev *vbdev = dev->emu_data;

	switch (vq) {
	case VIRTIO_BLK_IO_QUEUE:
		ret = virtio_queue_setup_addr(dev, &vbdev->vqs[vq], desc_addr,
					  avail_addr, used_addr, size);
		break;
	default:
		ret = -1;
		break;
	};

	return ret;
}

static void virtio_blk_reset_vq(struct virtio_device *dev, uint32_t vq)
{
	struct virtio_blk_dev *vbdev = dev->emu_data;

	if (!vbdev || vq >= VIRTIO_BLK_NUM_QUEUES)
		return;

	my_virtio_queue_reset(&vbdev->vqs[vq]);
}

static int virtio_blk_get_pfn_vq(struct virtio_device *dev, uint32_t vq)
{
	int ret = 0;
	struct virtio_blk_dev *vbdev = dev->emu_data;

	//my_print(dev, "%s vq:0x%x\n", __FUNCTION__, vq);

	switch (vq) {
	case VIRTIO_BLK_IO_QUEUE:
		ret = virtio_queue_guest_pfn(&vbdev->vqs[vq]);
		break;
	default:
		ret = -1;
		break;
	};
	return ret;
}

static int virtio_blk_get_size_vq(struct virtio_device *dev, uint32_t vq)
{
	int ret;

	//my_print(dev, "%s vq:0x%x\n", __FUNCTION__, vq);

	switch (vq) {
	case VIRTIO_BLK_IO_QUEUE:
		ret = VIRTIO_BLK_QUEUE_SIZE;
		break;
	default:
		ret = 0;
		break;
	};

	return ret;
}

static int virtio_blk_set_size_vq(struct virtio_device *dev, uint32_t vq,
				  int size)
{
	struct virtio_blk_dev *vbdev = dev ? dev->emu_data : NULL;

	if (!vbdev || vq >= VIRTIO_BLK_NUM_QUEUES || size <= 0 ||
	    size > VIRTIO_BLK_QUEUE_SIZE || (size & (size - 1)))
		return -1;
	vbdev->vqs[vq].desc_count = size;
	return size;
}

static int virtio_blk_notify_vq(struct virtio_device *dev, uint32_t vq)
{
	int ret = 0;

	//my_print(dev, "%s vq:0x%x\n", __FUNCTION__, vq);

	switch (vq) {
	case VIRTIO_BLK_IO_QUEUE:
		ret = 0;
		break;
	default:
		ret = -1;
		break;
	};

	return ret;
}

static void virtio_blk_status_changed(struct virtio_device *dev,
				      uint32_t new_status)
{
	//my_print(dev, "%s new_status:0x%x\n", __FUNCTION__, new_status);
}

static int virtio_blk_reset(struct virtio_device *dev)
{
	uint32_t i;
	struct virtio_blk_dev *vbdev = dev->emu_data;

	if (!vbdev)
		return 0;

	for (i = 0; i < VIRTIO_BLK_NUM_QUEUES; i++)
		virtio_blk_reset_vq(dev, i);

	for (i = 0; i < VIRTIO_BLK_QUEUE_SIZE; i++) {
		struct virtio_blk_dev_req *req = &vbdev->reqs[i];

		if (req->read_iov) {
			my_free(dev, (uint64_t)(uintptr_t)req->read_iov,
				req->read_iov_cnt * sizeof(struct virtio_iovec));
		}
		if (req->data) {
			my_free(dev, (uint64_t)(uintptr_t)req->data, req->len);
		}
		memset(req, 0, sizeof(*req));
	}

	vbdev->features = 0;
	fifo_clear(vbdev->req_process);

	return 0;
}

static int virtio_blk_write_config(struct virtio_device *dev,
				   uint32_t offset, void *src, uint32_t src_len)
{
	uint32_t i;
	struct virtio_blk_dev *vbdev = dev->emu_data;
	uint8_t *dst = (uint8_t *)&vbdev->config;

	//my_print(dev, "%s: dev=%s offset=%d src=%p src_len=%d\n",
	//	 __FUNCTION__, dev->name, offset, src, src_len);

	for (i = 0; (i < src_len) && ((offset + i) < sizeof(vbdev->config)); i++) {
		dst[offset + i] = ((uint8_t *)src)[i];
	}

	return 0;
}

static int virtio_blk_read_config(struct virtio_device *dev,
				  uint32_t offset, void *dst, uint32_t dst_len)
{
	uint32_t i;
	struct virtio_blk_dev *vbdev = dev->emu_data;
	uint8_t *src = (uint8_t *)&vbdev->config;

	//my_print(dev, "%s: dev=%s offset=%d dst=%p dst_len=%d\n",
	//	 __FUNCTION__, dev->name, offset, dst, dst_len);

	for (i = 0; (i < dst_len) && ((offset + i) < sizeof(vbdev->config)); i++) {
		((uint8_t *)dst)[i] = src[offset + i];
	}

	return 0;
}

static int virtio_blk_connect(struct virtio_device *dev,
			      struct virtio_emulator *emu)
{
	struct virtio_blk_dev *vbdev;
	struct virtio_mmio_dev *mdev = container_of(dev, struct virtio_mmio_dev, dev);

	vbdev = (struct virtio_blk_dev *)my_alloc(dev, sizeof(struct virtio_blk_dev));
	if (!vbdev)
		return -1;
	memset(vbdev, 0, sizeof(*vbdev));

	vbdev->vdev = dev;

	vbdev->config.capacity = my_get_blk_capacity(dev);
	if (vbdev->config.capacity == -1)
		vbdev->config.capacity = 1 * 1024 * 1024 * 1024 / VIRTIO_BLK_SECTOR_SIZE;
	vbdev->config.seg_max = VIRTIO_BLK_DISK_SEG_MAX,
	vbdev->config.blk_size = VIRTIO_BLK_SECTOR_SIZE;

	vbdev->req_process = fifo_alloc(dev, sizeof(uint16_t), VIRTIO_BLK_QUEUE_SIZE);
	if (!vbdev->req_process) {
		my_print(dev, "%s -- fifo alloc failed\n", __FUNCTION__);
		my_free(dev, (uint64_t)vbdev, sizeof(struct virtio_blk_dev));
		return -1;
	}

	dev->emu_data = vbdev;

	mdev->cb.process_req = virtio_blk_req_process;
	mdev->cb.data = vbdev;

	return 0;
}

static void virtio_blk_disconnect(struct virtio_device *dev)
{
}

static struct virtio_device_id virtio_blk_emu_id[] = {
	{ .type = VMM_VIRTIO_ID_BLOCK },
	{ },
};

static struct virtio_emulator virtio_blk = {
	.name = "virtio_blk",
	.id_table = virtio_blk_emu_id,

	/* VirtIO operations */
	.get_host_features      = virtio_blk_get_host_features,
	.set_guest_features     = virtio_blk_set_guest_features,
	.checkpoint_size        = virtio_blk_checkpoint_size,
	.checkpoint_save        = virtio_blk_checkpoint_save,
	.checkpoint_load        = virtio_blk_checkpoint_load,
	.checkpoint_inflight    = virtio_blk_checkpoint_inflight,
	.init_vq                = virtio_blk_init_vq,
	.init_vq_addr           = virtio_blk_init_vq_addr,
	.reset_vq               = virtio_blk_reset_vq,
	.get_pfn_vq             = virtio_blk_get_pfn_vq,
	.get_size_vq            = virtio_blk_get_size_vq,
	.set_size_vq            = virtio_blk_set_size_vq,
	.notify_vq              = virtio_blk_notify_vq,
	.status_changed         = virtio_blk_status_changed,

	/* Emulator operations */
	.read_config = virtio_blk_read_config,
	.write_config = virtio_blk_write_config,
	.reset = virtio_blk_reset,
	.connect = virtio_blk_connect,
	.disconnect = virtio_blk_disconnect,
};

struct virtio_emulator *virtio_blk_emulator_create(void)
{
	return &virtio_blk;
}
