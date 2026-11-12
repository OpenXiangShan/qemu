#ifndef HW_BOSC_VIDEO_BACKEND_H
#define HW_BOSC_VIDEO_BACKEND_H

#include "qom/object.h"
#include "virtio_backend.h"

#define TYPE_BOSC_VIDEO_BACKEND "bosc-video-loopback"
OBJECT_DECLARE_SIMPLE_TYPE(BoscVideoBackend, BOSC_VIDEO_BACKEND)

virtio_backend_handle_t bosc_video_backend_handle(BoscVideoBackend *backend);

#endif
