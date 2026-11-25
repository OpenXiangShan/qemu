# SPDX-License-Identifier: GPL-2.0-or-later
OUT ?= build
CC_HOST ?= cc

.PHONY: all plugin clean
all: plugin
plugin: $(OUT)/libappcov.so

$(OUT):
	mkdir -p $@

$(OUT)/libappcov.so: ../plugins/appcov.c protocol.h \
                     ../../include/qemu/qemu-plugin.h | $(OUT)
	$(CC_HOST) -O2 -g -Wall -Wextra -Werror -Wno-unused-parameter \
		-fPIC -shared -I../../include/qemu $< -o $@ \
		$$(pkg-config --cflags --libs glib-2.0)

clean:
	rm -rf $(OUT)
