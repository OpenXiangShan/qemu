"""Ordered blk replacement acceptance, rechecked by reports. GPL-2.0-or-later."""
import json
from pathlib import Path
import re

from checks import FATAL
from common import HERE, read_json, sha256

ASSETS = {"iommu_kernel", "video_socket_firmware", "vde_guest_initrd"}
SMOKE = "VIRTIO_BLK_REPLACE_PASS legacy=modern=packed rollback=ioerr=flush=capacity64=pass"
CHECKS = {"backend": ["library-backend-replacement"],
          "linux": ["linux-and-network", "busy-rejection", "failed-candidates",
                    "ordered-replacement", "workload-and-durability", "old-image-isolation",
                    "offline-filesystems", "clean-shutdown"]}
DISKS = {"A": (131072, "A:42"), "B": (196608, "B:74"), "C": (196608, "C:106")}


def valid_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def audit_events(case, evidence, events):
    """Verify responses and cutover order, not a driver's PASS summary."""
    specs = read_json(HERE / "images.lock.json")["assets"]
    nonce, images = evidence["nonce"], evidence["images"]
    if not re.fullmatch(r"[a-f0-9]{32}", nonce) or set(images) != {*DISKS, "missing", "invalid"}:
        raise ValueError("invalid blk nonce or image inventory")
    if len(set(images.values())) != len(images) or not all(Path(p).is_absolute() for p in images.values()):
        raise ValueError("blk images must have distinct absolute paths")
    types = set()
    for event in events:
        if event["kind"] == "qmp":
            req, reply = event["request"], event["response"]
            if req.get("id") != reply.get("id"):
                raise ValueError("mismatched QMP reply")
            if req["execute"] == "qom-list":
                types.update(x["type"] for x in reply.get("return", []))
    if not {"child<my-virtio-net>", "child<my-virtio-blk>"} <= types:
        raise ValueError("missing real my-virtio devices")
    stream = iter(events)
    current, target = "A", None
    queried = set()
    outputs = []

    def take(kind, action):
        for event in stream:
            if event["kind"] == "qmp":
                req, reply = event["request"], event["response"]
                name = req["execute"]
                if name in ("qmp_capabilities", "qom-list"):
                    continue
                if name == "qom-get":
                    if (req["arguments"] != {"path": evidence["qomObject"], "property": "backend-file"}
                            or reply.get("return") != images[current]):
                        raise ValueError("incorrect committed backend path")
                    queried.add(current)
                    continue
                actual = name
            else:
                actual = event.get("action", event["kind"])
            if event["kind"] != kind or actual != action:
                raise ValueError(f"blk cutover order: expected {kind}/{action}, got {event}")
            return event
        raise ValueError(f"missing blk event: {kind}/{action}")

    def guest(action, disk=None, bound=True, success=True):
        nonlocal target
        event = take("guest", action)
        value = event["response"]
        if (event["http"] != (200 if success else 409) or value["ok"] is not success
                or value["errno"] != (0 if success else 16)
                or value["bound"] is not bound or value["mounted"] is not bound
                or value["nonce"] != nonce or value["online"] != "0"
                or value["kernel"] != specs["iommu_kernel"]["kernel_release"]
                or not re.fullmatch(r"virtio[0-9]+", value["device"])):
            raise ValueError("incorrect guest blk response, kernel or nonce")
        target = target or value["device"]
        if value["device"] != target:
            raise ValueError("guest switched the transport device")
        if bound:
            sectors, result = DISKS[disk]
            if (value["workload"] != disk or value["sectors"] != sectors
                    or value["packed"] is not case["packed"] or not value["block"]):
                raise ValueError("wrong blk capacity, contents or negotiated packed feature")
            if action == "check":
                if value["result"] != result:
                    raise ValueError("workload execution or persistence failed")
                outputs.append(result)
        elif value["sectors"] != 0 or value["workload"] != "":
            raise ValueError("disk did not remain detached")

    def replace(disk, error=None):
        nonlocal current
        event = take("qmp", "qom-set")
        if event["request"]["arguments"] != {"path": evidence["qomObject"],
                "property": "backend-file", "value": images[disk]}:
            raise ValueError("QMP replaced an unexpected backend")
        reply = event["response"]
        if error:
            if (reply.get("error", {}).get("class") != "GenericError"
                    or error not in reply["error"].get("desc", "")):
                raise ValueError("QMP failure did not prove the expected rejection")
        elif reply.get("return") != {} or "error" in reply:
            raise ValueError("backend replacement failed")
        else:
            current = disk

    guest("status", "A")
    guest("check", "A")
    replace("B", "busy")
    guest("hold", "A")
    guest("unbind", "A", success=False)
    replace("B", "busy")
    guest("release", "A")
    guest("unbind", bound=False)
    replace("missing", "No such file")
    replace("invalid", "Invalid argument")
    guest("bind", "A")
    guest("check", "A")
    previous = "A"
    for disk in ("B", "C", "A"):
        guest("unbind", bound=False)
        replace(disk)
        guest("status", bound=False)
        guest("bind", disk)
        guest("check", disk)
        old = take("old-image", "old-image")
        if (old["image"] != previous or not valid_hash(old["before"])
                or old["before"] != old["after"]):
            raise ValueError("old image changed while using its replacement")
        previous = disk
    guest("unbind", bound=False)
    quit_reply = take("qmp", "quit")["response"]
    if quit_reply.get("return") != {} or "error" in quit_reply:
        raise ValueError("QEMU did not acknowledge quit")
    for disk, (sectors, proof) in DISKS.items():
        image = take("offline-image", "offline-image")
        if (image["image"] != disk or image["proof"] != proof or image["fsck_exit"] != 0
                or image["sectors"] != sectors or not valid_hash(image["sha256"])):
            raise ValueError("incorrect offline filesystem or persisted proof")
    if list(stream) or queried != set(DISKS):
        raise ValueError("unexpected trailing blk events")
    return {"transitions": ["A->B", "B->C", "C->A"], "workloads": outputs,
            "busy_rejections": 2, "candidate_failures": 2, "offline_images": 3}


def evidence_assertions(case, evidence, checks, directory=None):
    try:
        scenario = case["scenario"]
        specs = read_json(HERE / "images.lock.json")["assets"]
        if (not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks)
                or evidence.get("scenario") != scenario or evidence.get("exitcode") != 0
                or [c.get("id") for c in checks] != CHECKS[scenario]
                or any(c.get("status") != "PASS" for c in checks)
                or evidence.get("input_sha256") != {n: specs[n]["sha256"] for n in case["assets"]}
                or not valid_hash(evidence.get("qemu_sha256"))
                or not valid_hash(evidence.get("fixture_sha256"))
                or not isinstance(evidence.get("logs"), dict) or not evidence["logs"]
                or not all(valid_hash(v) for v in evidence["logs"].values())):
            raise ValueError("missing blk checks or input/build identity")
        if directory is not None:
            directory = Path(directory)
            for name, digest in evidence["logs"].items():
                path = directory / name
                if (Path(name).is_absolute() or ".." in Path(name).parts
                        or path.is_symlink() or sha256(path) != digest):
                    raise ValueError("changed blk evidence log")
        if scenario == "backend":
            if evidence.get("marker") != SMOKE or "backend.log" not in evidence["logs"]:
                raise ValueError("missing blk backend regression")
            if directory is not None and (directory / "backend.log").read_text().splitlines().count(SMOKE) != 1:
                raise ValueError("backend log does not prove completion")
        else:
            if (evidence.get("forced_shutdown") is not False or evidence.get("packed") is not case["packed"]
                    or not {"events.jsonl", "uart0.log", "qemu.log", "cleanup.json",
                            "fsck-A.log", "fsck-B.log", "fsck-C.log"} <= set(evidence["logs"])):
                raise ValueError("missing Linux blk or lifecycle evidence")
            if directory is not None:
                events = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
                if audit_events(case, evidence, events) != evidence.get("verified"):
                    raise ValueError("blk summary differs from raw responses")
                if FATAL.search((directory / "uart0.log").read_text(errors="replace")):
                    raise ValueError("fatal Linux output")
                cleanup = read_json(directory / "cleanup.json")
                if cleanup.get("exitcode") != 0 or cleanup.get("forced") is not False:
                    raise ValueError("unclean QEMU exit")
    except (KeyError, TypeError, AssertionError) as exc:
        raise ValueError("incomplete blk evidence") from exc
