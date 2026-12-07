# Vendored VDE socket client

`third_party/vde2` is the unmodified VirtualSquare VDE-2 tree imported
with `git subtree add --squash` from
`https://github.com/virtualsquare/vde-2.git` at commit
`51f387bbe32cedd4e86d8aeee4bb815a37a31577`.

The top-level Makefile compiles only `src/lib/libvdeplug.c` and
`src/common/canonicalize.c`, using the upstream headers and this directory's
minimal `config.h`. Those pinned sources do not require optional configure
definitions. They connect directly to a local vde_switch using UNIX sockets,
without plugins or a helper process. Keep future upstream updates separate
from this build adapter and review their configuration requirements.

The resulting `BUILD_DIR/vde2/libvdeplug.a` is merged into
`libMyVirtio_backend.a`. Compiler flags, including `PIC=y`, apply to these
objects. No system VDE headers, libraries, configure-time download or install
step is required. `BACKEND_NET=n` omits the client build.

Only local switch paths and their `vde://` spelling are accepted by the
backend. Plugins such as `slirp://` or `vxlan://` belong in external tools.
The upstream libvdeplug and pathname helper retain their LGPL-2.1-or-later
notices; see `third_party/vde2/COPYING.libvdeplug` and the source headers.
