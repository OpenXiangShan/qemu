# Video codec subtrees

The codec versions remain those used by the November 7, 2026 Linux
acceptance. Each unmodified upstream source tree is imported with
`git subtree add --squash`, following the existing libvncserver import.
The source directories and their license/copyright files are tracked
normally; no submodule initialization or build-time download is required.

| Directory | Upstream tag | Upstream commit |
| --- | --- | --- |
| `third_party/libvpx` | `v1.14.1` | `12f3a2ac603e8f10742105519e0cd03c3b8f71dd` |
| `third_party/ffmpeg` | `n6.1.1` | `e38092ef9395d7049f871ef4d5411eb410e283e0` |

Upstream repositories:

- libvpx: https://github.com/webmproject/libvpx.git
- FFmpeg: https://git.ffmpeg.org/ffmpeg.git

The subtree squash commits retain `git-subtree-dir` and
`git-subtree-split` metadata. Import future upstream versions separately
from local build changes, using the same subtree paths and `--squash`.
No local changes are applied inside either upstream directory.

Video defaults to `BACKEND_VIDEO=n`. Enabling it requires both subtree
source directories. `tools/build-video-deps.sh third_party BUILD_DIR/video-deps`
compiles PIC static codec libraries in temporary directories outside the
source trees and removes those temporary directories on exit. Only the
installed libraries and headers remain under `BUILD_DIR/video-deps/install`.
The top-level Makefile rebuilds dependencies when a subtree source changes.
Only VP8 encoding/decoding is enabled; dependency versions are unchanged.

FFmpeg's release archive supplied a generated `VERSION` file, while the
upstream Git tree does not track it. The build exports the tracked `RELEASE`
value as `revision` so version generation remains `6.1.1` in a subtree and
in a source export. The codec build does not inherit top-level make
command-line overrides or sanitizer flags; the embedding library and test
executables can be instrumented independently.
