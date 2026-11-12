#ifndef VIRTIO_VIDEO_H
#define VIRTIO_VIDEO_H

#include "virtio_video_backend.h"
#include "virtio_wrapper.h"

struct virtio_emulator;
struct virtio_video_resources;

struct virtio_emulator *virtio_video_emulator_create(void);
struct virtio_emulator *virtio_video_capture_emulator_create(void);
struct virtio_emulator *virtio_video_tx_emulator_create(void);

#endif
