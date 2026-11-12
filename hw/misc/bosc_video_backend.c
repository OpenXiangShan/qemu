#include "qemu/osdep.h"
#include "hw/misc/bosc_video_backend.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qom/object_interfaces.h"

struct BoscVideoBackend {
    Object parent_obj;
    virtio_backend_handle_t handle;
    char *socket_path;
};

virtio_backend_handle_t bosc_video_backend_handle(BoscVideoBackend *backend)
{
    return backend->handle;
}

static void video_complete(UserCreatable *object, Error **errp)
{
    BoscVideoBackend *backend = BOSC_VIDEO_BACKEND(object);
    struct virtio_backend_config config = {
        .type = VIRTIO_BACKEND_VIDEO_GROUP,
        .u.video_group.socket_path = backend->socket_path,
    };

    backend->handle = virtio_backend_create(&config);
    if (!backend->handle) {
        error_setg(errp, "cannot create video backend group");
    }
}

static void video_finalize(Object *object)
{
    BoscVideoBackend *backend = BOSC_VIDEO_BACKEND(object);

    virtio_backend_destroy(backend->handle);
    g_free(backend->socket_path);
}

static char *get_socket_path(Object *object, Error **errp)
{
    return g_strdup(BOSC_VIDEO_BACKEND(object)->socket_path);
}

static void set_socket_path(Object *object, const char *value, Error **errp)
{
    BoscVideoBackend *backend = BOSC_VIDEO_BACKEND(object);

    if (backend->handle || !value || !*value || strlen(value) >= 108) {
        error_setg(errp, "socket-path must be set before video backend initialization");
        return;
    }
    g_free(backend->socket_path);
    backend->socket_path = g_strdup(value);
}

static void video_class_init(ObjectClass *klass, const void *data)
{
    UserCreatableClass *user = USER_CREATABLE_CLASS(klass);

    user->complete = video_complete;
    object_class_property_add_str(klass, "socket-path", get_socket_path, set_socket_path);
}

static const TypeInfo video_backend_info = {
    .name = TYPE_BOSC_VIDEO_BACKEND,
    .parent = TYPE_OBJECT,
    .instance_size = sizeof(BoscVideoBackend),
    .class_init = video_class_init,
    .instance_finalize = video_finalize,
    .interfaces = (const InterfaceInfo[]) {
        { TYPE_USER_CREATABLE },
        { }
    },
};

static void video_backend_register_types(void)
{
    type_register_static(&video_backend_info);
}

type_init(video_backend_register_types);
