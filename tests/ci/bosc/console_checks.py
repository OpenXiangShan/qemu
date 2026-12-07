"""Console endpoint and Linux acceptance. SPDX-License-Identifier: GPL-2.0-or-later."""
import hashlib
import re

from common import HERE, read_json

MANAGED = ("pty", "telnet", "stdio", "pty+telnet", "pty+stdio", "telnet+stdio",
           "pty+telnet+stdio")
VALID = (*MANAGED, "none", "external", "fd")
INVALID = ("pty+pty", "pty+", "unknown", "fd+pty", "external+telnet", "none+stdio")
ASSETS = {"iommu_kernel", "video_socket_firmware", "kmh_checkpoint_initrd"}
CHECKS = {"backend": ["backend-combinations", "backend-boundaries"],
          "config": ["qemu-backend-selection", "qemu-invalid-selection", "qemu-lifecycle"],
          "linux": ["linux-console", "output-equality", "endpoint-input", "binary-concurrent-input",
                    "telnet-reconnect", "clean-shutdown"]}
SMOKE = ("CONSOLE_BACKEND_SMOKE_PASS combinations=8 binary=1 rx=1 reconnect=1 "
         "slow_client=1 file_offsets=1 backpressure=1")


def endpoints(selection):
    return selection.split("+") if selection != "none" else []


def payloads(names):
    ranges = {"pty": 0, "telnet": 192, "stdio": 64, "fd": 0, "external": 128}
    return {name: bytes(range(ranges[name], ranges[name] + 64)) * 4 for name in names}


class Telnet:
    """Decode negotiation across arbitrary socket read boundaries."""
    def __init__(self):
        self.state = "data"

    def decode(self, data):
        out = bytearray()
        for byte in data:
            if self.state == "data":
                if byte == 255:
                    self.state = "iac"
                else:
                    out.append(byte)
            elif self.state == "iac":
                if byte == 255:
                    out.append(byte)
                    self.state = "data"
                elif byte in (251, 252, 253, 254):
                    self.state = "option"
                else:
                    self.state = "sub" if byte == 250 else "data"
            elif self.state == "option":
                self.state = "data"
            elif self.state == "sub":
                if byte == 255:
                    self.state = "sub-iac"
            else:
                self.state = "data" if byte == 240 else "sub"
        return bytes(out)


def raw_assertions(streams, token, names):
    """Check actual binary echo and per-source input order on every output."""
    expected = payloads(names)
    count = sum(map(len, expected.values()))
    collected = []
    for name, stream in streams.items():
        start = stream.index(token + b":RAW_ECHO\n") + len(token + b":RAW_ECHO\n")
        raw = stream[start:start + count]
        if len(raw) != count or stream[start + count:start + count + 1] != b"\n":
            raise AssertionError("incomplete binary echo on " + name)
        for source, payload in expected.items():
            allowed = set(payload)
            if bytes(b for b in raw if b in allowed) != payload:
                raise AssertionError("lost/reordered input from " + source)
        collected.append(raw)
    if not collected or any(raw != collected[0] for raw in collected):
        raise AssertionError("binary guest output differs between endpoints")
    return count, hashlib.sha256(collected[0]).hexdigest()


def evidence_assertions(case, evidence, checks):
    scenario = case["scenario"]
    if (evidence.get("scenario") != scenario
            or [c.get("id") for c in checks] != CHECKS[scenario]
            or any(c.get("status") != "PASS" for c in checks)):
        raise ValueError("missing console checks")
    if scenario == "backend":
        valid = evidence.get("marker") == SMOKE and evidence.get("exitcode") == 0
    elif scenario == "config":
        valid = (evidence.get("valid") == list(VALID) and evidence.get("invalid") == list(INVALID)
                 and evidence.get("clean_cycles") == len(VALID))
    else:
        names = endpoints(case["backend"])
        hashes = evidence.get("output_sha256", {})
        specs = read_json(HERE / "images.lock.json")["assets"]
        valid = (evidence.get("backend") == case["backend"]
                 and evidence.get("endpoints") == names
                 and evidence.get("kernel") == specs["iommu_kernel"]["kernel_release"]
                 and evidence.get("online") == "0"
                 and evidence.get("input_sources") == names
                 and evidence.get("common_output_bytes", 0) >= 1024
                 and set(hashes) == set(names) and len(set(hashes.values())) == 1
                 and evidence.get("concurrent_bytes") == 256 * len(names)
                 and evidence.get("source_order") is True and evidence.get("binary_echo") is True
                 and re.fullmatch(r"[a-f0-9]{64}", evidence.get("raw_sha256", ""))
                 and evidence.get("telnet_reconnect") == ("telnet" in names)
                 and evidence.get("exitcode") == 0 and evidence.get("forced_shutdown") is False
                 and evidence.get("dt", {}).get("stdout_path") == "/soc/virtio0@310a0000"
                 and bool(evidence.get("dt", {}).get("sha256"))
                 and all(re.fullmatch(r"[a-f0-9]{64}", h) for h in hashes.values()))
    specs = read_json(HERE / "images.lock.json")["assets"]
    if (not valid or evidence.get("input_sha256") != {n: specs[n]["sha256"] for n in case["assets"]}
            or not re.fullmatch(r"[a-f0-9]{64}", evidence.get("qemu_sha256", ""))
            or not evidence.get("logs")
            or any(not re.fullmatch(r"[a-f0-9]{64}", h) for h in evidence["logs"].values())):
        raise ValueError("incomplete console evidence/provenance")
