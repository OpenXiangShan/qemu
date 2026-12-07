#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later
set -eu
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
echo
echo CONSOLE_CI_SHELL_READY
export PS1= PS2=
exec /bin/sh
