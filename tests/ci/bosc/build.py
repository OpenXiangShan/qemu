"""Host preflight and one relocatable TCG build. GPL-2.0-or-later."""
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import importlib.metadata

from common import SOURCE, run_logged, sha256, source_identity, write_json

CONFIGURE = ["--target-list=riscv64-softmmu", "--enable-tcg", "--disable-kvm",
             "--disable-werror", "--disable-docs", "--disable-gtk",
             "--disable-sdl", "--disable-vnc", "--disable-guest-agent",
             "--disable-tools", "--disable-download", "--disable-my-virtio",
             "--disable-io-system"]

LIB_CONFIGURE = [*(v for v in CONFIGURE if v != "--disable-my-virtio"),
                 "--enable-my-virtio", "--enable-libqemu", "--disable-plugins",
                 "--disable-modules", "--disable-opengl", "--disable-rust",
                 "--extra-cflags=-UNDEBUG"]

VIDEO_CONFIGURE = [*(v for v in CONFIGURE if v != "--disable-my-virtio"),
                   "--enable-my-virtio", "--disable-libqemu"]

VDE_CONFIGURE = [*VIDEO_CONFIGURE, "--disable-vde", "--disable-slirp",
                 "--disable-debug-info", "--disable-opengl", "--audio-drv-list=",
                 "--disable-alsa", "--disable-pa", "--disable-jack",
                 "--disable-pipewire", "--disable-sndio", "--disable-oss",
                 "--disable-spice"]

CONSOLE_CONFIGURE = [*VIDEO_CONFIGURE]

BLK_CONFIGURE = [*VDE_CONFIGURE]

KMH_CHECKPOINT_CONFIGURE = [*VIDEO_CONFIGURE, "--enable-zstd", "--disable-debug-info"]


def case_profile(case):
    if case["kind"] == "virtio-blk":
        return "blk"
    if case["kind"] == "virtio-net-vde":
        return "vde"
    if case["kind"] == "virtio-console":
        return "console"
    if case["kind"] == "kmh-checkpoint":
        return "kmh-checkpoint"
    if case["kind"].startswith("libqemu"):
        return "libqemu"
    return "video" if case["kind"] == "virtio-video" else "system"


def bundle_dir(work, case):
    profile = case_profile(case)
    return work / ("bundle" if profile == "system" else "bundle-" + profile)


def case_targets(case):
    if case["kind"].startswith("libqemu"):
        return ["libqemu-system-riscv64.so", "libqemu/" + case["binary"]]
    targets = ["qemu-system-riscv64"]
    if case["kind"] == "appcov":
        targets.append("contrib/plugins/libappcov.so")
    if case["kind"] == "qtest":
        targets.append("tests/qtest/" + case["binary"])
    return targets


def doctor(work, cases):
    required = ["git", "python3"]
    if cases:
        required += ["cc", "c++", "make", "ninja", "pkg-config", "ldd"]
    console_linux = any(c["kind"] == "virtio-console" and c["scenario"] == "linux" for c in cases)
    blk_linux = any(c["kind"] == "virtio-blk" and c["scenario"] == "linux" for c in cases)
    if console_linux or blk_linux or any(c["kind"] in ("linux", "mcu", "iommu-linux", "libqemu-linux", "libqemu-compose-linux") for c in cases):
        required += ["dtc", "fdtget", "fdtput"]
    if console_linux or blk_linux:
        required += ["riscv64-linux-gnu-gcc", "riscv64-linux-gnu-objcopy", "riscv64-linux-gnu-ld"]
    if blk_linux:
        required += ["mke2fs", "debugfs", "e2fsck"]
    if any(c["kind"] == "libqemu-compose-linux" and c["devices"] for c in cases):
        required += ["e2fsck", "cp"]
    checkpoint = any(c["kind"] in ("checkpoint", "kmh-checkpoint") for c in cases)
    if checkpoint:
        required += ["riscv64-linux-gnu-gcc", "riscv64-linux-gnu-objcopy", "zstd"]
    if any(c.get("scenario") in ("linux-v2", "linux-litmus", "linux-ext4", "h-stream") for c in cases):
        required += ["debugfs", "mke2fs", "cp", "e2fsck", "riscv64-linux-gnu-ld"]
    appcov = any(c["kind"] == "appcov" for c in cases)
    if appcov:
        required += ["riscv64-linux-gnu-objdump"]
    if any(c["kind"] == "virtio-net-vde" for c in cases):
        cross_host = any(c["kind"] == "virtio-net-vde" and c["hosts"] == 2 for c in cases)
        required += ["readelf", "nm"] + (["ssh"] if cross_host else [])
        from vde_runner import settings
        settings(cross_host)
    tools = {tool: shutil.which(tool) for tool in required}
    errors = [f"missing tool: {key}" for key, value in tools.items() if not value]
    if sys.version_info < (3, 10):
        errors.append("Python >= 3.10 is required")
    versions = {"python": sys.version, "platform": platform.platform()}
    if appcov:
        if sys.version_info < (3, 11):
            errors.append("appcov requires Python >= 3.11")
        try:
            versions["pyelftools"] = importlib.metadata.version("pyelftools")
        except importlib.metadata.PackageNotFoundError:
            errors.append("missing pyelftools (install tests/ci/bosc/requirements.txt)")
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        errors.append("first-phase host profile requires Linux x86_64")
    try:
        versions["PyYAML"] = importlib.metadata.version("PyYAML")
    except importlib.metadata.PackageNotFoundError:
        errors.append("missing PyYAML (install tests/ci/bosc/requirements.txt in a local venv)")
    if cases and tools.get("pkg-config"):
        packages = ["glib-2.0", "pixman-1", "zlib"] + (["libzstd"] if checkpoint else [])
        for package in packages:
            proc = subprocess.run(["pkg-config", "--modversion", package],
                                  capture_output=True, text=True, timeout=10)
            if proc.returncode:
                errors.append(f"missing development package: {package}")
            else:
                versions[package] = proc.stdout.strip()
    if cases:
        try:
            with tempfile.TemporaryDirectory(prefix="bosc-ci-") as tmp:
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.bind(tmp + "/probe.sock")
        except OSError as exc:
            errors.append(f"Unix socket unavailable: {exc}")
    for tool in ("cc", "ninja", "dtc"):
        if shutil.which(tool):
            result = subprocess.run([tool, "--version"], capture_output=True,
                                    text=True, timeout=10)
            versions[tool] = (result.stdout or result.stderr).splitlines()[:1]
    report = {"tools": tools, "versions": versions, "errors": errors,
              "free_bytes": shutil.disk_usage(work).free,
              "docker_required": False, "cross_compiler_required": checkpoint or console_linux or blk_linux}
    write_json(work / "doctor.json", report)
    if errors:
        raise RuntimeError("preflight failed: " + "; ".join(errors))
    return report


def build(work, cases, jobs=8, profile="all"):
    for name in ("system", "libqemu", "video", "vde", "console", "blk", "kmh-checkpoint"):
        if profile not in ("all", name):
            continue
        selected = [c for c in cases if case_profile(c) == name]
        build_profile(work, selected, jobs, name)


def build_profile(work, cases, jobs, profile):
    library = profile == "libqemu"
    bundle = work / ("bundle" if profile == "system" else "bundle-" + profile)
    if not cases:
        write_json(bundle / "build.json", {"status": "NOT_SELECTED", "profile": profile})
        return
    build_dir = work / ("qemu-build" if profile == "system" else profile + "-build")
    if build_dir.exists():
        raise ValueError("build directory already exists; use a fresh --work-dir")
    build_dir.mkdir()
    before = source_identity()
    env = os.environ.copy()
    env.update({"CCACHE_DIR": str(work / "ccache"),
                "PIP_CACHE_DIR": str(work / "pip-cache")})
    options = {"libqemu": LIB_CONFIGURE, "video": VIDEO_CONFIGURE, "vde": VDE_CONFIGURE,
               "console": CONSOLE_CONFIGURE, "blk": BLK_CONFIGURE,
               "kmh-checkpoint": KMH_CHECKPOINT_CONFIGURE,
               "system": [*CONFIGURE, "--disable-libqemu"]}[profile]
    if any(c["kind"] in ("checkpoint", "kmh-checkpoint") for c in cases):
        options = [o for o in options if o != "--enable-zstd"] + ["--enable-zstd"]
    if any(c["kind"] == "appcov" for c in cases):
        options = [*options, "--enable-plugins"]
    prefix = "" if profile == "system" else profile + "-"
    run_logged([SOURCE / "configure", *options], work / (prefix + "configure.log"),
               cwd=build_dir, env=env, timeout=600)
    targets = list(dict.fromkeys(t for c in cases for t in case_targets(c)))
    run_logged(["ninja", "-C", build_dir, "-j", str(jobs), *targets],
               work / (prefix + "build.log"), env=env, timeout=3600)
    after = source_identity()
    if any(before[key] != after[key] for key in ("revision", "tracked_diff_sha256", "untracked_sources")):
        raise RuntimeError("source changed during build")
    bundle.mkdir(exist_ok=True)
    files = {}
    for target in targets:
        dest = bundle / target
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(build_dir / target, dest)
        files[target] = sha256(dest)
        run_logged(["ldd", dest], dest.with_suffix(".ldd.log"), timeout=30)
    # Explicit -L is used by guest commands. qtest does not load default
    # firmware under -accel qtest; its TCG subcase supplies its own raw BIOS.
    firmware = bundle / "share" / "qemu"
    firmware.mkdir(parents=True)
    for name in ("opensbi-riscv64-generic-fw_dynamic.bin", "opensbi-riscv64-xiangshan-kmh-fw_dynamic.bin"):
        shutil.copy2(SOURCE / "pc-bios" / name, firmware / name)
        files[str((firmware / name).relative_to(bundle))] = sha256(firmware / name)
    if not library:
        if profile == "blk":
            from blk_build import build_fixtures as build_blk_fixtures
            files.update(build_blk_fixtures(work, bundle, cases))
        if profile == "console":
            from console_build import build_fixtures as build_console_fixtures
            files.update(build_console_fixtures(work, bundle, cases))
        from checkpoint_build import build_fixtures
        files.update(build_fixtures(work, bundle, [c for c in cases if c["kind"] == "checkpoint"]))
        from kmh_checkpoint_build import build_fixtures as build_kmh_fixtures
        files.update(build_kmh_fixtures(work, bundle, cases))
        run_logged([bundle / "qemu-system-riscv64", "--version"],
                   bundle / "qemu-version.log", timeout=30)
    final_source = source_identity()
    if any(before[key] != final_source[key] for key in ("revision", "tracked_diff_sha256", "untracked_sources")):
        raise RuntimeError("source changed while preparing the build bundle")
    write_json(bundle / "build.json", {"status": "PASS", "source": before,
               "profile": profile, "configure": options, "files": files,
               "host": platform.platform(), "jobs": jobs})


def verify_bundle(work, case):
    from common import read_json
    bundle = bundle_dir(work, case)
    manifest = read_json(bundle / "build.json")
    if manifest.get("status") != "PASS":
        raise ValueError("missing successful build")
    if case["kind"].startswith("libqemu") and manifest.get("profile") != "libqemu":
        raise ValueError("libqemu requires a library build")
    if case["kind"] == "virtio-video" and (
            manifest.get("profile") != "video"
            or "--enable-my-virtio" not in manifest.get("configure", [])):
        raise ValueError("virtio-video requires a video-enabled build")
    if case["kind"] == "virtio-net-vde" and (
            manifest.get("profile") != "vde"
            or not {"--enable-my-virtio", "--disable-vde", "--disable-slirp"}.issubset(manifest.get("configure", []))):
        raise ValueError("VDE requires a my-virtio build with native QEMU VDE/slirp disabled")
    if case["kind"] == "virtio-blk":
        needed = "virtio-blk/" + ("agent" if case["scenario"] == "linux" else "backend-test")
        if (manifest.get("profile") != "blk" or "--enable-my-virtio" not in manifest.get("configure", [])
                or needed not in manifest.get("files", {})):
            raise ValueError("virtio-blk requires a blk-enabled build and current fixtures")
    if case["kind"] == "virtio-console" and (
            manifest.get("profile") != "console"
            or "--enable-my-virtio" not in manifest.get("configure", [])):
        raise ValueError("virtio-console requires a console-enabled build")
    if case["kind"] == "kmh-checkpoint" and (
            manifest.get("profile") != "kmh-checkpoint"
            or not {"--enable-my-virtio", "--enable-zstd"}.issubset(manifest.get("configure", []))):
        raise ValueError("Kunminghu checkpoint requires my-virtio and Zstd build")
    if case["kind"] == "appcov" and (manifest.get("profile") != "system"
            or "--enable-plugins" not in manifest.get("configure", [])):
        raise ValueError("appcov requires a plugin-enabled system build")
    current = source_identity()
    for key in ("revision", "tracked_diff_sha256", "untracked_sources"):
        if manifest["source"][key] != current[key]:
            raise ValueError("build does not match current tracked source")
    for target in case_targets(case):
        path = bundle / target
        if sha256(path) != manifest["files"][target]:
            raise ValueError(f"build artifact hash mismatch: {target}")
        proc = subprocess.run(["ldd", path], capture_output=True, text=True, timeout=30)
        if proc.returncode or "not found" in proc.stdout:
            raise RuntimeError(f"missing shared libraries for {target}")
    for name, digest in manifest["files"].items():
        if name.startswith(("share/", "checkpoint/", "kmh-checkpoint/", "virtio-console/", "virtio-blk/")) and sha256(bundle / name) != digest:
            raise ValueError(f"firmware/fixture bundle hash mismatch: {name}")
    if case["kind"] == "checkpoint":
        from checkpoint_build import verify_fixtures
        verify_fixtures(bundle)

    if case["kind"] == "kmh-checkpoint":
        from kmh_checkpoint_build import verify_fixtures as verify_kmh_fixtures
        verify_kmh_fixtures(bundle)
