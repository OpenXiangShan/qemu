#!/usr/bin/env python3
"""Offline YAML and manifest consistency; NOT server-side GitLab CI Lint."""
# SPDX-License-Identifier: GPL-2.0-or-later
import yaml
import re

from common import HERE, SOURCE, catalog, read_json


class UniqueLoader(yaml.SafeLoader):
    pass


def mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError(f"duplicate YAML key: {key}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)


def validate_cases(cases, assets):
    for spec in assets.values():
        if (not isinstance(spec.get("size"), int) or spec["size"] <= 0
                or not re.fullmatch(r"[a-f0-9]{64}", spec.get("sha256", ""))
                or not spec.get("jf_path") and spec.get("publication") != "local-only-not-published"):
            raise ValueError("asset must have fixed size, SHA256 and JF path")
    for case in cases:
        if (case.get("tier") not in ("mr", "extended", "manual")
                or case.get("tier") == "manual" and case["kind"] not in ("checkpoint", "kmh-checkpoint")):
            raise ValueError(f"invalid case tier: {case['id']}")
        if not set(case["assets"]).issubset(assets):
            raise ValueError(f"unknown asset in {case['id']}")
        if case["kind"] == "virtio-blk":
            from blk_checks import ASSETS, CHECKS
            scenario = case.get("scenario")
            linux = scenario == "linux"
            if (scenario not in CHECKS or case["group"] != "virtio-blk" or case["owner"] != "kmh"
                    or case["tier"] != "mr" or case["timeout"] < (240 if linux else 60)
                    or set(case["assets"]) != (ASSETS if linux else set())
                    or linux and (type(case.get("packed")) is not bool or case.get("cpus") != 1)):
                raise ValueError("invalid virtio-blk scenario/assets: " + case["id"])
        if case["kind"] == "virtio-console":
            from console_checks import ASSETS, CHECKS, MANAGED
            scenario = case.get("scenario")
            linux = scenario == "linux"
            if (scenario not in CHECKS or case["group"] != "virtio-console" or case["owner"] != "kmh"
                    or set(case["assets"]) != (ASSETS if linux else set())
                    or case["timeout"] < (180 if linux else 60)
                    or linux and (case.get("backend") not in (*MANAGED, "fd", "external") or case.get("cpus") != 1)
                    or case["tier"] != ("extended" if linux and case["backend"] != "pty+telnet+stdio" else "mr")):
                raise ValueError("invalid virtio-console case/assets: " + case["id"])
        if case["kind"] == "appcov":
            from appcov_checks import ASSETS
            if (case["group"] != "appcov" or case["owner"] != "kmh"
                    or case["tier"] != "mr" or case.get("cpus") != 1
                    or case["timeout"] < 300 or set(case["assets"]) != ASSETS):
                raise ValueError("invalid appcov topology/assets: " + case["id"])
        if case["kind"] == "virtio-net-vde":
            from vde_checks import ASSETS
            if (case["group"] != "virtio-net-vde" or case["owner"] != "kmh"
                    or case["tier"] != "mr" or case.get("cpus") != 1
                    or case.get("hosts") not in (1, 2)
                    or case.get("hosts") != ({"virtio-net-vde-local": 1,
                                               "virtio-net-vde-two-hosts": 2}.get(case["id"]))
                    or case.get("guests") != 2
                    or case["timeout"] < 300 or set(case["assets"]) != ASSETS):
                raise ValueError("invalid VDE topology/assets: " + case["id"])
        if case["kind"] == "virtio-video":
            from video_checks import CHECKS, SOCKET_MODES
            scenario = case.get("scenario")
            required = ({"video_kernel", "video_fw_jump", "video_dtb", "video_rootfs",
                         "video_workload", "video_trigger"} if scenario == "linux" else
                        {"video_kernel", "video_socket_firmware", "video_socket_initrd"}
                        if scenario == "socket" else set())
            if (scenario not in CHECKS or case["group"] != "virtio-video" or case["owner"] != "kmh"
                    or case["tier"] != "mr" or set(case["assets"]) != required
                    or case["timeout"] < {"qom": 60, "linux": 600, "socket": 180}.get(scenario, 0)
                    or scenario == "socket" and case.get("socket_mode") not in SOCKET_MODES):
                raise ValueError("invalid virtio-video case/assets: " + case["id"])
        if case["kind"] == "kmh-checkpoint":
            from kmh_checkpoint_checks import ASSETS, EXPECTED
            from kmh_h_stream import ASSETS as H_STREAM_ASSETS
            if (case["owner"] != "kmh" or case["group"] != "kmh-checkpoint"
                    or case.get("scenario") not in EXPECTED or case["tier"] != "manual"
                    or case["timeout"] < 120 or case.get("harts", 1) not in (1, 2, 16)
                    or set(case["assets"]) != (ASSETS if case["scenario"] == "linux-ext4" else H_STREAM_ASSETS if case["scenario"] == "h-stream" else set())):
                raise ValueError("invalid Kunminghu checkpoint scenario/assets: " + case["id"])
        if case["kind"] == "checkpoint":
            from checkpoint_checks import EXPECTED
            scenario = case.get("scenario")
            required = {"fw_jump", "kernel", "rootfs"} if scenario == "linux-v2" else (
                {"rootfs", "checkpoint_fw_jump", "checkpoint_dtb", "checkpoint_kernel",
                 "checkpoint_workload", "checkpoint_trigger"} if scenario == "linux-litmus" else set())
            if (case["owner"] != "bosc" or case["group"] != "checkpoint"
                    or scenario not in EXPECTED or set(case["assets"]) != required
                    or case["timeout"] < 60
                    or case["tier"] != "manual"
                    or scenario == "linux-v2" and case.get("mode") not in ("single", "multi")
                    or scenario == "linux-litmus" and (case.get("restore_format") not in ("zstd", "raw")
                        or case.get("observe_seconds") != 10)):
                raise ValueError("invalid checkpoint scenario/assets: " + case["id"])
        if case["kind"].startswith("libqemu"):
            linux = case["kind"] == "libqemu-linux"
            compose = case["kind"] == "libqemu-compose-linux"
            inputs = {"fw_jump", "kernel", "rootfs"} if linux else set()
            if compose:
                inputs = {"iommu_kernel"} | ({"rootfs"} if case.get("devices") else set())
            if (case["group"] != "libqemu" or case["owner"] != "kmh"
                    or case["kind"] not in ("libqemu-unit", "libqemu-exit", "libqemu-linux", "libqemu-compose-linux")
                    or not compose and case["tier"] != "mr"
                    or set(case["assets"]) != inputs):
                raise ValueError(f"invalid libqemu case/assets: {case['id']}")
            if compose:
                if (case.get("devices") not in ([], ["vda"], ["nvme0n1"], ["vda", "nvme0n1"])
                        or case.get("builder") not in ("explicit", "profile")
                        or case.get("cpus") != 1 or case.get("binary") != "libqemu-kunminghu"
                        or len(case["devices"]) == 2 and case["tier"] != "extended"):
                    raise ValueError(f"invalid composed Linux topology: {case['id']}")
            elif case["kind"] == "libqemu-unit":
                if (case.get("binary") not in ("libqemu-lifecycle", "libqemu-rom", "libqemu-assemble",
                                              "libqemu-concurrency", "libqemu-compose-test")
                        or not isinstance(case.get("arguments"), list)
                        or case["arguments"] not in ([], ["running"], ["cancel"], ["profile"])
                        or not re.fullmatch(r"[A-Z_]+PASS", case.get("pass_marker", ""))):
                    raise ValueError(f"invalid libqemu native test: {case['id']}")
            elif (case.get("binary") != "libqemu-run"
                  or not isinstance(case.get("split_init"), bool)
                  or linux and case.get("cpus") != 4):
                raise ValueError(f"invalid libqemu host mode: {case['id']}")
        if case["kind"] == "iommu-linux":
            buses = case.get("nvme_buses", [])
            topology = case.get("topology")
            if case.get("mapper_test"):
                profiles = {
                    "single": ("single", "0x1", [0], "positive", "mr"),
                    "single-all-ports": ("single", "0x1", list(range(3)), "positive", "extended"),
                    "multi": ("multi", "0xf", [0, 3, 6, 9], "positive", "extended"),
                    "all-roots": ("multi", "0xf", list(range(12)), "positive", "extended"),
                    "sparse": ("multi", "0x5", [2, 8], "positive", "extended"),
                    "multi-die0": ("multi", "0x1", list(range(3)), "positive", "extended"),
                    "default": ("default", "0x1", [0], "positive", "extended"),
                    "fault-single": ("single", "0x1", [0], "fault", "extended"),
                    "fault-isolation": ("multi", "0xf", list(range(12)), "fault", "extended"),
                }
                profile = profiles.get(topology)
                if not profile:
                    raise ValueError(f"unknown mapper topology: {case['id']}")
                mode, mask, segments, test, tier = profile
                kernel, modules = assets["did_mapper_kernel"], assets["did_mapper_modules"]
                if any(kernel.get(f) != modules.get(f) or not kernel.get(f)
                       for f in ("source_commit", "kernel_release", "config_sha256")):
                    raise ValueError("mapper kernel/modules provenance mismatch")
                if (case["owner"] != "bosc" or case["group"] != "did-mapper"
                        or case.get("machine") != "kmh-bosc-soc"
                        or case.get("mode") != mode or case.get("die_mask") != mask
                        or case.get("core_mask") != "0x1"
                        or case.get("cpus") != (1 if mode == "single" else int(mask, 16).bit_count())
                        or case["tier"] != tier or case["mapper_test"] != test
                        or case.get("kernel_asset") != "did_mapper_kernel"
                        or set(case["assets"]) != {"fw_jump", "did_mapper_kernel", "did_mapper_modules", "rootfs"}
                        or case.get("disks") != len(segments)
                        or buses != [f"pcie-d{s // 3}-p{s % 3}" for s in segments]):
                    raise ValueError(f"invalid DID mapper topology/assets: {case['id']}")
                continue
            expected = {
                ("kmh", "single-root"): ["dw-pcie"],
                ("kmh", "dual-root"): ["dw-pcie", "dw-pcie1"],
                ("bosc", "single-root"): ["pcie-d0-p0"],
                ("bosc", "four-die"): [f"pcie-d{i}-p0" for i in range(4)],
                ("bosc", "all-roots"): [f"pcie-d{d}-p{p}" for d in range(4) for p in range(3)],
            }.get((case["owner"], topology))
            multi = topology in ("four-die", "all-roots")
            if (buses != expected or case.get("disks") != len(buses)
                    or set(case["assets"]) != {"fw_jump", "iommu_kernel", "rootfs"}
                    or case["group"] != "iommu"
                    or case.get("machine") != ("xiangshan-kunminghu" if case["owner"] == "kmh" else "kmh-bosc-soc")
                    or case.get("cpus") != (4 if multi else 1)
                    or multi and case["tier"] != "extended"
                    or case["owner"] == "bosc" and (
                        case.get("mode") != ("multi" if multi else "single")
                        or case.get("die_mask") != ("0xf" if multi else "0x1")
                        or case.get("core_mask") != "0x1")):
                raise ValueError(f"invalid IOMMU Linux topology/assets: {case['id']}")


def main():
    config = yaml.load((SOURCE / ".gitlab-ci.d/bosc.yml").read_text(), Loader=UniqueLoader)
    groups = set()
    for name, job in config.items():
        if not isinstance(job, dict) or name in ("default", "variables", "workflow"):
            continue
        if any(key in job for key in ("image", "services", "allow_failure")):
            raise ValueError(f"unexpected container/waiver key in {name}")
        for dep in job.get("dependencies", []):
            if dep not in config:
                raise ValueError(f"unknown dependency: {dep}")
        if "script" in job and not all(isinstance(line, str) for line in job["script"]):
            raise ValueError(f"invalid script in {name}")
        if "BOSC_CI_GROUP" in job.get("variables", {}):
            groups.add(job["variables"]["BOSC_CI_GROUP"])
    if groups != {case["group"] for case in catalog()}:
        raise ValueError("YAML/test group mismatch")
    assets = read_json(HERE / "images.lock.json")["assets"]
    validate_cases(catalog(), assets)
    if "bosc:iommu" not in config["bosc:report"]["dependencies"]:
        raise ValueError("final report must consume IOMMU results")
    if "bosc:did-mapper" not in config["bosc:report"]["dependencies"]:
        raise ValueError("final report must consume DID mapper results")
    if not {"bosc:build-libqemu", "bosc:libqemu"}.issubset(config["bosc:report"]["dependencies"]):
        raise ValueError("final report must consume libqemu build and results")
    if config["bosc:libqemu"]["dependencies"] != ["bosc:check", "bosc:build-libqemu"]:
        raise ValueError("libqemu job must consume its separate library bundle")
    if (config["bosc:virtio-video"]["dependencies"] != ["bosc:check", "bosc:build-video"]
            or not {"bosc:build-video", "bosc:virtio-video"}.issubset(config["bosc:report"]["dependencies"])):
        raise ValueError("video jobs/report must consume the separate video build and results")
    if (config["bosc:virtio-net-vde"]["dependencies"] != ["bosc:check", "bosc:build-vde"]
            or not {"bosc:build-vde", "bosc:virtio-net-vde"}.issubset(config["bosc:report"]["dependencies"])):
        raise ValueError("VDE jobs/report must consume the separate VDE build and results")
    if (config["bosc:appcov"]["extends"] != ".bosc:test"
            or "bosc:appcov" not in config["bosc:report"]["dependencies"]):
        raise ValueError("appcov must consume the system build and feed the final report")
    if (config["bosc:virtio-console"]["dependencies"] != ["bosc:check", "bosc:build-console"]
            or not {"bosc:build-console", "bosc:virtio-console"}.issubset(config["bosc:report"]["dependencies"])):
        raise ValueError("console jobs/report must consume the separate console build and results")
    if (config["bosc:virtio-blk"]["dependencies"] != ["bosc:check", "bosc:build-blk"]
            or not {"bosc:build-blk", "bosc:virtio-blk"}.issubset(config["bosc:report"]["dependencies"])):
        raise ValueError("blk jobs/report must consume the separate blk build and results")
    checkpoint = config["bosc:checkpoint"]
    if (checkpoint.get("when") != "manual" or checkpoint.get("dependencies") != []
            or checkpoint.get("needs") != []
            or checkpoint.get("extends") or checkpoint.get("script") != [
                'python3 tests/ci/bosc/ci.py all --work-dir "$BOSC_CI_CHECKPOINT_WORK" --group checkpoint --jobs "$BOSC_CI_JOBS"']):
        raise ValueError("checkpoint must be an independent manual-only job")
    if "bosc:checkpoint" in config["bosc:report"]["dependencies"]:
        raise ValueError("automatic report must not wait for optional checkpoint execution")
    kmh = config["bosc:kmh-checkpoint"]
    if (kmh.get("when") != "manual" or kmh.get("dependencies") != [] or kmh.get("needs") != []
            or kmh.get("extends") or kmh.get("script") != [
                'python3 tests/ci/bosc/ci.py all --work-dir "$BOSC_CI_KMH_CHECKPOINT_WORK" --group kmh-checkpoint --jobs "$BOSC_CI_JOBS"']
            or "bosc:kmh-checkpoint" in config["bosc:report"]["dependencies"]):
        raise ValueError("Kunminghu checkpoint must be an independent manual-only job")
    if config["bosc:report"]["when"] != "always":
        raise ValueError("final report must run after failures")
    print("PASS: offline YAML/manifest checks (target GitLab CI Lint still required)")


if __name__ == "__main__":
    main()
