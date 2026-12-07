"""Fail-closed assertions for local and cross-host VDE cases.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import re

from common import HERE, read_json
from checks import FATAL, clean

ASSETS = {"iommu_kernel", "vde_guest_initrd"}
CHECKS = ["distinct-hosts-shared-inputs", "dhcp", "bidirectional-ping",
          "slirp-outbound-http", "ep-reconnect", "static-vde-client", "cleanup"]
MACS = ["52:54:00:77:00:11", "52:54:00:77:00:12"]
IPS = ["10.77.0.100", "10.77.0.101"]


def check_ids(case):
    return (["local-host-shared-switch", *CHECKS[1:]] if case["hosts"] == 1 else CHECKS)


def guest_assertions(texts, nonce):
    leases = []
    release = read_json(HERE / "images.lock.json")["assets"]["iommu_kernel"]["kernel_release"]
    for index, (ep, phase) in enumerate((("a", "initial"), ("b", "initial"), ("b", "reconnect"))):
        text = clean(texts[index])
        if FATAL.search(text) or f"VDE_CI_{nonce} FAIL" in text:
            raise AssertionError("fatal VDE guest output")
        n = int(ep == "b")
        boot = f"VDE_CI_{nonce} BOOT ep={ep} phase={phase} cpus=0 kernel={release}"
        count = 2 if ep == "a" else 1
        if (text.splitlines().count(boot) != 1
                or len(re.findall(r"(?m)^3 packets transmitted, 3 (?:packets )?received, 0% packet loss", text)) != count):
            raise AssertionError("missing Linux topology/release or actual ping statistics")
        marker = f"VDE_CI_{nonce} DHCP ep={ep} phase={phase} ip={IPS[n]} mac={MACS[n]} router=10.77.0.2"
        if text.splitlines().count(marker) != 1:
            raise AssertionError("missing, duplicated or incorrect DHCP result")
        leases.append({"ep": ep, "phase": phase, "ip": IPS[n], "mac": MACS[n]})
    for index, ep, phase in ((0, "a", "initial"), (1, "b", "initial"),
                             (0, "a", "reconnect"), (2, "b", "reconnect")):
        lines = clean(texts[index]).splitlines()
        peer = IPS[int(ep == "a")]
        for suffix in (f"PING ep={ep} phase={phase} peer={peer} bytes=1472 count=3",
                       f"HTTP ep={ep} phase={phase}", f"DONE ep={ep} phase={phase}"):
            if lines.count(f"VDE_CI_{nonce} " + suffix) != 1:
                raise AssertionError("missing/duplicate peer ping, HTTP or completion")
    return leases


def evidence_assertions(case, evidence, checks):
    hosts = evidence.get("hosts", [])
    if (len(hosts) != case["hosts"] or len({h.get("boot_id") for h in hosts}) != case["hosts"]
            or any(not h.get("boot_id") or not h.get("hostname") or not h.get("uid") for h in hosts)
            or any(h.get("qemu_sha256") != evidence.get("qemu_sha256") for h in hosts)
            or any(h.get("shared_nonce") != evidence.get("nonce") for h in hosts)):
        raise ValueError("requires distinct non-root hosts and identical shared inputs")
    switches = evidence.get("switches", {})
    if (set(switches) != {"a", "b"} or any(not isinstance(p, str) or not p for p in switches.values())
            or len(set(switches.values())) != case["hosts"]
            or evidence.get("transport") != ("local-switch" if case["hosts"] == 1 else "ssh")):
        raise ValueError("VDE switch/transport evidence disagrees with the case topology")
    required = {name: "PASS" for name in ("dhcp", "peer_ping", "outbound_http", "reconnect", "static_client", "cleanup")}
    leases = [{"ep": ep, "phase": phase, "ip": IPS[int(ep == "b")], "mac": MACS[int(ep == "b")]}
              for ep, phase in (("a", "initial"), ("b", "initial"), ("b", "reconnect"))]
    if (any(evidence.get(k) != v for k, v in required.items())
            or [c.get("id") for c in checks] != check_ids(case)
            or any(c.get("status") != "PASS" for c in checks)
            or evidence.get("peer_ping_checks") != 4
            or evidence.get("http_checks") != 4
            or evidence.get("leases") != leases
            or evidence.get("restart_mac") != MACS[1]
            or not evidence.get("infrastructure_unchanged")):
        raise ValueError("incomplete VDE connectivity/restart/cleanup assertions")
    specs = read_json(HERE / "images.lock.json")["assets"]
    if (set(case["assets"]) != ASSETS
            or evidence.get("input_sha256") != {name: specs[name]["sha256"] for name in ASSETS}
            or not re.fullmatch(r"[a-f0-9]{64}", evidence.get("qemu_sha256", ""))
            or not evidence.get("logs")
            or any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in evidence["logs"].values())):
        raise ValueError("invalid VDE input/log provenance")
