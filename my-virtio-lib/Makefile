CC := gcc
AR := ar
CMAKE := cmake
CFLAGS := -Wall -g -O0 -std=gnu99
PIC ?= n
ifeq ($(PIC),y)
override CFLAGS += -fPIC
LIBQEMU_SLIRP_ARGS := CFLAGS="$(CFLAGS)"
endif
GLIB_CFLAGS := $(shell pkg-config --cflags glib-2.0 2>/dev/null)
LIBVNCSERVER_DIR := third_party/libvncserver
LIBSLIRP_DIR := third_party/libslirp
LIBVDEPLUG_DIR := third_party/vde2
BUILD_DIR ?= build
OUTPUT_DIR ?= output
LIBVNCSERVER_BUILD_DIR := $(BUILD_DIR)/libvncserver
LIBVNCSERVER_ARCHIVE := $(LIBVNCSERVER_BUILD_DIR)/libvncserver.a
LIBSLIRP_BUILD_DIR := $(BUILD_DIR)/libslirp
LIBSLIRP_ARCHIVE := $(LIBSLIRP_BUILD_DIR)/libslirp.a
LIBVDEPLUG_BUILD_DIR := $(BUILD_DIR)/vde2
LIBVDEPLUG_ARCHIVE := $(LIBVDEPLUG_BUILD_DIR)/libvdeplug.a
# Only the socket client and its pathname helper are needed by the backend.
# Keep the imported upstream tree unmodified and avoid its shared-only target.
LIBVDEPLUG_SRCS := src/lib/libvdeplug.c src/common/canonicalize.c
LIBVDEPLUG_OBJS := $(addprefix $(LIBVDEPLUG_BUILD_DIR)/,$(LIBVDEPLUG_SRCS:.c=.o))
LIBVDEPLUG_HEADERS := $(wildcard $(LIBVDEPLUG_DIR)/include/*.h)
LIBVDEPLUG_CFLAGS := -I$(LIBVDEPLUG_DIR)/include -Itools/vde-client
BACKEND_MRI := $(BUILD_DIR)/libMyVirtio_backend.mri
LIBVNCSERVER_CFLAGS := -I$(LIBVNCSERVER_DIR)/include -I$(LIBVNCSERVER_BUILD_DIR)/include
LIBSLIRP_CFLAGS := -I$(LIBSLIRP_DIR)/src -I$(LIBSLIRP_BUILD_DIR)/src
LIBVNCSERVER_CMAKE_FLAGS := \
	$(if $(filter y,$(PIC)),-DCMAKE_POSITION_INDEPENDENT_CODE=ON) \
	-S $(LIBVNCSERVER_DIR) \
	-B $(LIBVNCSERVER_BUILD_DIR) \
	-DCMAKE_BUILD_TYPE=Release \
	-DBUILD_SHARED_LIBS=OFF \
	-DLIBVNCSERVER_INSTALL=OFF \
	-DWITH_LIBVNCSERVER=ON \
	-DWITH_LIBVNCCLIENT=OFF \
	-DWITH_THREADS=ON \
	-DWITH_24BPP=ON \
	-DWITH_IPv6=ON \
	-DWITH_ZLIB=OFF \
	-DWITH_LZO=OFF \
	-DWITH_JPEG=OFF \
	-DWITH_PNG=OFF \
	-DWITH_SDL=OFF \
	-DWITH_GTK=OFF \
	-DWITH_QT=OFF \
	-DWITH_LIBSSHTUNNEL=OFF \
	-DWITH_GNUTLS=OFF \
	-DWITH_OPENSSL=OFF \
	-DWITH_SYSTEMD=OFF \
	-DWITH_GCRYPT=OFF \
	-DWITH_FFMPEG=OFF \
	-DWITH_TIGHTVNC_FILETRANSFER=OFF \
	-DWITH_WEBSOCKETS=OFF \
	-DWITH_SASL=OFF \
	-DWITH_XCB=OFF \
	-DWITH_EXAMPLES=OFF \
	-DWITH_TESTS=OFF
VIRTIO_CFLAGS := -Ivirtio -Ibackend
IOMMU_REFMODEL_DIR := third_party/iommu_refmodel
IOMMU_REFMODEL_CFLAGS := -I$(IOMMU_REFMODEL_DIR)/include \
	-I$(IOMMU_REFMODEL_DIR)/libiommu/include

# Backend module switches. Set any of these to n/0/false to omit that
# backend implementation from libMyVirtio_backend.a.
BACKEND_BLK ?= y
BACKEND_NET ?= n
BACKEND_CONSOLE ?= n
BACKEND_GPU ?= n
BACKEND_INPUT ?= n
BACKEND_UI_VNC ?= n
BACKEND_VIDEO ?= n

backend_enabled = $(filter 1 y yes true,$(strip $(1)))
BACKEND_DEFS := \
	-DVIRTIO_BACKEND_HAS_BLK=$(if $(call backend_enabled,$(BACKEND_BLK)),1,0) \
	-DVIRTIO_BACKEND_HAS_NET=$(if $(call backend_enabled,$(BACKEND_NET)),1,0) \
	-DVIRTIO_BACKEND_HAS_CONSOLE=$(if $(call backend_enabled,$(BACKEND_CONSOLE)),1,0) \
	-DVIRTIO_BACKEND_HAS_GPU=$(if $(call backend_enabled,$(BACKEND_GPU)),1,0) \
	-DVIRTIO_BACKEND_HAS_INPUT=$(if $(call backend_enabled,$(BACKEND_INPUT)),1,0) \
	-DVIRTIO_BACKEND_HAS_VIDEO=$(if $(call backend_enabled,$(BACKEND_VIDEO)),1,0) \
	-DVIRTIO_BACKEND_HAS_UI_VNC=$(if $(call backend_enabled,$(BACKEND_UI_VNC)),1,0)
BACKEND_CFLAGS := -Ibackend -Ivirtio $(BACKEND_DEFS)

VIRTIO_SRCS := virtio/virtio_perf.c virtio/fifo.c virtio/utils.c virtio/virtio.c \
	virtio/virtio_blk.c virtio/virtio_console.c virtio/virtio_mmio.c \
	virtio/virtio_gbus.c \
	virtio/virtio_net.c virtio/virtio_gpu.c virtio/virtio_input.c \
	virtio/virtio_genirq.c virtio/virtio_video_resource.c \
	virtio/virtio_video_v10_wire.c virtio/virtio_video_v10_queue.c \
	virtio/virtio_video_v10_stream.c virtio/virtio_video.c \
	virtio/bosc_video_v10_caps.c \
	virtio/virtio_iommu.c \
	virtio/virtio_pci.c \
	virtio/virtio_wrapper.c
VIRTIO_SRCS += $(IOMMU_REFMODEL_DIR)/src/iommu_refmodel_api.c \
	$(IOMMU_REFMODEL_DIR)/src/io_virtio_iommu.c \
	$(sort $(wildcard $(IOMMU_REFMODEL_DIR)/libiommu/src/*.c))
VIRTIO_HEADERS := $(wildcard virtio/*.h)
VIRTIO_OBJS := $(patsubst virtio/%.c,$(BUILD_DIR)/virtio/%.o,$(filter virtio/%.c,$(VIRTIO_SRCS)))
IOMMU_REFMODEL_SRCS := $(filter third_party/iommu_refmodel/%.c,$(VIRTIO_SRCS))
IOMMU_REFMODEL_OBJS := $(patsubst %.c,$(BUILD_DIR)/%.o,$(IOMMU_REFMODEL_SRCS))
VIRTIO_OBJS += $(IOMMU_REFMODEL_OBJS)
BACKEND_SRCS := backend/virtio_backend.c backend/virtio_backend_queue.c \
	backend/virtio_backend_ui.c
BACKEND_ARCHIVES :=
ifneq ($(call backend_enabled,$(BACKEND_BLK)),)
BACKEND_SRCS += backend/virtio_backend_blk.c
endif
ifneq ($(call backend_enabled,$(BACKEND_NET)),)
BACKEND_SRCS += backend/virtio_backend_net.c backend/virtio_backend_net_vde.c
BACKEND_ARCHIVES += $(LIBSLIRP_ARCHIVE) $(LIBVDEPLUG_ARCHIVE)
BACKEND_CFLAGS += -I$(LIBVDEPLUG_DIR)/include
endif
ifneq ($(call backend_enabled,$(BACKEND_CONSOLE)),)
BACKEND_SRCS += backend/virtio_backend_console.c backend/virtio_backend_console_telnet.c
endif
ifneq ($(call backend_enabled,$(BACKEND_GPU)),)
BACKEND_SRCS += backend/virtio_backend_gpu.c
endif
ifneq ($(call backend_enabled,$(BACKEND_INPUT)),)
BACKEND_SRCS += backend/virtio_backend_input.c
endif
ifneq ($(call backend_enabled,$(BACKEND_UI_VNC)),)
BACKEND_SRCS += backend/virtio_backend_ui_vnc.c
BACKEND_ARCHIVES += $(LIBVNCSERVER_ARCHIVE)
endif
VIDEO_INSTALL := $(abspath $(BUILD_DIR)/video-deps/install)
VIDEO_DEPS := $(VIDEO_INSTALL)/lib/libavcodec.a $(VIDEO_INSTALL)/lib/libavutil.a \
	$(VIDEO_INSTALL)/lib/libvpx.a
VIDEO_SOURCE_DIRS := third_party/libvpx third_party/ffmpeg
VIDEO_CONFIGURES := $(addsuffix /configure,$(VIDEO_SOURCE_DIRS))
ifneq ($(call backend_enabled,$(BACKEND_VIDEO)),)
$(foreach configure,$(VIDEO_CONFIGURES),\
	$(if $(wildcard $(configure)),,\
		$(error BACKEND_VIDEO=y requires subtree source $(configure))))
VIDEO_SOURCE_FILES := $(shell find $(VIDEO_SOURCE_DIRS) -type f)
BACKEND_SRCS += backend/virtio_backend_video.c backend/bosc_video_codec.c \
	backend/bosc_video_encoder.c backend/bosc_video_loop.c \
	backend/bosc_video_socket.c backend/bosc_video_bridge.c
BACKEND_ARCHIVES += $(VIDEO_DEPS)
BACKEND_CFLAGS += -I$(VIDEO_INSTALL)/include
endif
BACKEND_ADDLIB_CMDS := $(foreach lib,$(abspath $(BACKEND_ARCHIVES)),echo "ADDLIB $(lib)";)
BACKEND_HEADERS := $(wildcard backend/*.h)
BACKEND_OBJS := $(patsubst backend/%.c,$(BUILD_DIR)/backend/%.backend.o,$(BACKEND_SRCS))
TARGET := $(OUTPUT_DIR)/libMyVirtio.a
BACKEND_TARGET := $(OUTPUT_DIR)/libMyVirtio_backend.a
TEST_SRCS := tests/virtio_perf_test.c tests/virtio_iommu_smoke.c \
	tests/virtio_blk_dma_test.c tests/virtio_video_resource_test.c \
	tests/virtio_video_v10_wire_test.c tests/virtio_video_vq_chain_test.c \
	tests/virtio_video_v10_eventq_test.c tests/virtio_video_v10_stream_test.c
TEST_BINS := $(patsubst tests/%.c,$(BUILD_DIR)/tests/%,$(TEST_SRCS))
ifneq ($(call backend_enabled,$(BACKEND_BLK)),)
TEST_BINS += $(BUILD_DIR)/tests/virtio_blk_replace_test
endif

.PHONY: all clean test force-config

all: $(TARGET) $(BACKEND_TARGET)

$(TARGET): $(VIRTIO_OBJS)
	@mkdir -p $(OUTPUT_DIR)
	$(AR) rcs $@ $^
	@cp virtio/virtio_wrapper.h virtio/virtio_perf.h $(OUTPUT_DIR)/

$(LIBVNCSERVER_ARCHIVE):
	$(CMAKE) $(LIBVNCSERVER_CMAKE_FLAGS)
	$(CMAKE) --build $(LIBVNCSERVER_BUILD_DIR) --target vncserver

$(LIBSLIRP_ARCHIVE):
	$(MAKE) -C $(LIBSLIRP_DIR) BUILD_DIR=$(abspath $(LIBSLIRP_BUILD_DIR)) \
		CC="$(CC)" AR="$(AR)" PKG_CONFIG=pkg-config $(LIBQEMU_SLIRP_ARGS)

$(LIBVDEPLUG_ARCHIVE): $(LIBVDEPLUG_OBJS)
	$(AR) rcs $@ $^

$(LIBVDEPLUG_BUILD_DIR)/%.o: $(LIBVDEPLUG_DIR)/%.c \
		$(LIBVDEPLUG_HEADERS) tools/vde-client/config.h
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) $(LIBVDEPLUG_CFLAGS) -MMD -MP -c $< -o $@

-include $(LIBVDEPLUG_OBJS:.o=.d)

$(VIDEO_INSTALL)/.built: tools/build-video-deps.sh \
	third_party/video/SOURCES.md $(VIDEO_SOURCE_FILES)
	CC="$(CC)" AR="$(AR)" tools/build-video-deps.sh \
		third_party $(abspath $(BUILD_DIR)/video-deps)
	touch $@

$(VIDEO_DEPS): $(VIDEO_INSTALL)/.built
	@test -f $@

$(BACKEND_TARGET): $(BACKEND_OBJS) $(BACKEND_ARCHIVES)
	@mkdir -p $(OUTPUT_DIR) $(BUILD_DIR)
	rm -f $@ $(BACKEND_MRI)
	@{ \
		echo "CREATE $@"; \
		for obj in $(BACKEND_OBJS); do echo "ADDMOD $$obj"; done; \
		$(BACKEND_ADDLIB_CMDS) \
		echo "SAVE"; \
		echo "END"; \
	} > $(BACKEND_MRI)
	$(AR) -M < $(BACKEND_MRI)
	$(AR) s $@
	@cp backend/virtio_backend.h $(OUTPUT_DIR)/

# Reusing a build directory after changing backend switches or compiler flags
# must not silently retain an old dispatch table or non-PIC protocol objects.
$(BUILD_DIR)/.compile-config: force-config
	@mkdir -p $(BUILD_DIR)
	@printf '%s\n' '$(CC) $(CFLAGS) $(BACKEND_CFLAGS)' > $@.tmp
	@cmp -s $@.tmp $@ && rm -f $@.tmp || mv -f $@.tmp $@

$(VIRTIO_OBJS) $(BACKEND_OBJS) $(LIBVDEPLUG_OBJS): $(BUILD_DIR)/.compile-config

$(BUILD_DIR)/virtio/%.o: virtio/%.c $(VIRTIO_HEADERS) backend/virtio_backend.h
	@mkdir -p $(BUILD_DIR)/virtio
	$(CC) $(CFLAGS) $(VIRTIO_CFLAGS) $(IOMMU_REFMODEL_CFLAGS) -c $< -o $@

$(BUILD_DIR)/third_party/iommu_refmodel/%.o: \
		third_party/iommu_refmodel/%.c \
		$(wildcard third_party/iommu_refmodel/include/*.h) \
		$(wildcard third_party/iommu_refmodel/libiommu/include/*.h)
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) $(IOMMU_REFMODEL_CFLAGS) -Wno-unused-parameter \
		-Wno-implicit-fallthrough -Wno-uninitialized -c $< -o $@

$(BUILD_DIR)/backend/%.backend.o: backend/%.c $(BACKEND_HEADERS) $(VIRTIO_HEADERS)
	@mkdir -p $(BUILD_DIR)/backend
	$(CC) $(CFLAGS) $(BACKEND_CFLAGS) $(GLIB_CFLAGS) $(LIBSLIRP_CFLAGS) $(LIBVNCSERVER_CFLAGS) -c $< -o $@

$(BUILD_DIR)/backend/virtio_backend_ui_vnc.backend.o: $(LIBVNCSERVER_ARCHIVE)
$(BUILD_DIR)/backend/virtio_backend_video.backend.o \
$(BUILD_DIR)/backend/bosc_video_codec.backend.o \
$(BUILD_DIR)/backend/bosc_video_bridge.backend.o: $(VIDEO_DEPS)

$(BUILD_DIR)/backend/virtio_backend_net.backend.o: $(LIBSLIRP_ARCHIVE)
$(BUILD_DIR)/backend/virtio_backend_net_vde.backend.o: \
		$(LIBVDEPLUG_DIR)/include/libvdeplug.h

$(BUILD_DIR)/tests/%: tests/%.c $(TARGET)
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) $(VIRTIO_CFLAGS) $< $(TARGET) -o $@

$(BUILD_DIR)/tests/virtio_blk_replace_test: tests/virtio_blk_replace_test.c $(TARGET) \
		backend/virtio_backend.c backend/virtio_backend_blk.c $(BACKEND_HEADERS)
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) $(VIRTIO_CFLAGS) \
		-DVIRTIO_BACKEND_HAS_BLK=1 -DVIRTIO_BACKEND_HAS_NET=0 \
		-DVIRTIO_BACKEND_HAS_CONSOLE=0 -DVIRTIO_BACKEND_HAS_GPU=0 \
		-DVIRTIO_BACKEND_HAS_INPUT=0 -DVIRTIO_BACKEND_HAS_UI_VNC=0 \
		-DVIRTIO_BACKEND_HAS_VIDEO=0 \
		$< backend/virtio_backend.c backend/virtio_backend_blk.c $(TARGET) \
		-pthread -Wl,--wrap=fsync -o $@

test: all $(TEST_BINS)
	@set -e; for test_bin in $(TEST_BINS); do "$$test_bin"; done

# This target terminates the isolated switch to verify disconnect handling.
.PHONY: test-net-vde
test-net-vde: all
	@mkdir -p $(BUILD_DIR)/tests
	$(CC) $(CFLAGS) -Ibackend tests/net_vde_backend_smoke.c \
		$(BACKEND_TARGET) $$(pkg-config --libs glib-2.0) -pthread \
		-o $(BUILD_DIR)/tests/net_vde_backend_smoke
	$(BUILD_DIR)/tests/net_vde_backend_smoke "$(VDE_TEST_SWITCH)" "$(VDE_TEST_PID)"

clean:
	rm -rf $(BUILD_DIR)
	rm -f *.o *.backend.o virtio/*.o backend/*.backend.o
	rm -f $(TARGET) $(BACKEND_TARGET)
	rm -rf $(OUTPUT_DIR)

# Console tests deliberately enable only the backend under test, with no GUI
# or networking-library dependencies.
.PHONY: test-console
test-console:
	@mkdir -p $(BUILD_DIR)/tests
	$(CC) $(CFLAGS) -pthread -Ibackend \
		-DVIRTIO_BACKEND_HAS_BLK=0 -DVIRTIO_BACKEND_HAS_NET=0 \
		-DVIRTIO_BACKEND_HAS_GPU=0 -DVIRTIO_BACKEND_HAS_INPUT=0 \
		-DVIRTIO_BACKEND_HAS_UI_VNC=0 -DVIRTIO_BACKEND_HAS_CONSOLE=1 \
		tests/console_backend_smoke.c backend/virtio_backend.c \
		backend/virtio_backend_queue.c backend/virtio_backend_console.c \
		backend/virtio_backend_console_telnet.c -o $(BUILD_DIR)/tests/console_backend_smoke
	$(BUILD_DIR)/tests/console_backend_smoke
