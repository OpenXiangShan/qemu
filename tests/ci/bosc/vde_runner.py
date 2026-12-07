"""Two QEMUs on one switch or two NFS-sharing hosts, with a slirp gateway.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import time
import uuid

from build import bundle_dir
from checks import FATAL, clean
from common import HERE, read_json, sha256, write_json
from vde_checks import IPS, MACS, check_ids, evidence_assertions, guest_assertions
from vde_initrd import create

HELPER = HERE / "vde_process.py"
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ProxyCommand=none"]


def automatic_peer():
    addresses = {info[4][0] for info in socket.getaddrinfo(
        socket.gethostname(), None, socket.AF_INET)}
    pair = {"172.19.20.31": "172.19.20.32", "172.19.20.32": "172.19.20.31"}
    local = addresses & pair.keys()
    if len(local) != 1:
        raise ValueError("VDE auto peer requires a Runner on 172.19.20.31 or 172.19.20.32; "
                         "set BOSC_CI_VDE_PEER for another host")
    return "guoyaxing@" + pair[local.pop()]


def settings(cross_host=True):
    peer = os.environ.get("BOSC_CI_VDE_PEER", "auto") if cross_host else None
    if peer == "auto":
        peer = automatic_peer()
    if peer is not None and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", peer):
        raise ValueError("BOSC_CI_VDE_PEER must be one SSH user@host or alias")
    runtime = Path(os.environ.get("BOSC_CI_VDE_RUNTIME", str(
        Path.home() / ".local/share/my-virtio-vde-runtime/runtime/usr"))).expanduser().resolve()
    library = runtime / "lib/x86_64-linux-gnu"
    for name in ("bin/vde_switch", "bin/vde_plug", "lib/x86_64-linux-gnu/vdeplug/libvdeplug_slirp.so"):
        if not (runtime / name).is_file():
            raise ValueError(f"missing private VDE runtime: {runtime / name}; see VDE.md")
    return peer, runtime, {"LD_LIBRARY_PATH": str(library), "VDEPLUGIN_PATH": str(library / "vdeplug")}


def command(peer, mode, config):
    argv = ["python3", str(HELPER), mode, str(config)]
    return [*SSH, peer, shlex.join(argv)] if peer else argv


def cleanup(work, case, directory):
    """Also called by the common parent after worker timeout/cancellation."""
    manifest = directory / "vde-services.json"
    if not manifest.exists():
        return
    data = read_json(manifest)
    errors = []
    for spec in reversed(data["services"]):
        try:
            result = subprocess.run(command(spec["peer"], "cleanup", spec["config"]),
                                    capture_output=True, text=True, timeout=20)
            if result.returncode:
                errors.append(f"{spec['name']}: cleanup exited {result.returncode}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{spec['name']}: {type(exc).__name__}")
    if not errors:
        runtime = Path(data["runtime"])
        if runtime.parent != Path.home() / ".my-virtio-net" or not runtime.name.startswith("ci-"):
            raise ValueError("unexpected VDE scratch path")
        if runtime.exists():
            shutil.rmtree(runtime)
    write_json(directory / "cleanup.json", {"cleaned": not errors, "errors": errors})
    if errors:
        raise RuntimeError("VDE cleanup failed: " + "; ".join(errors))


class Services:
    def __init__(self, directory, runtime):
        self.directory, self.runtime = directory, runtime
        self.entries, self.running = [], {}
        write_json(directory / "vde-services.json", {"runtime": str(runtime), "services": []})

    def add(self, name, peer, argv, env=None, log=None, start=True, clean=False):
        config = self.directory / (name + ".config.json")
        spec = {"argv": list(map(str, argv)), "env": env or {},
                "clean_network_environment": clean,
                "log": str(self.directory / (log or name + ".log")),
                "pidfile": str(self.directory / (name + ".pid.json")),
                "cleanup": str(self.directory / (name + ".cleanup.json"))}
        write_json(config, spec)
        self.entries.append({"name": name, "peer": peer, "config": str(config)})
        write_json(self.directory / "vde-services.json", {"runtime": str(self.runtime), "services": self.entries})
        if start:
            with (self.directory / (name + ".supervisor.log")).open("wb") as log_file:
                self.running[name] = subprocess.Popen(command(peer, "run", config), stdin=subprocess.PIPE,
                                                      stdout=log_file, stderr=log_file)
        return config

    def healthy(self):
        for name, proc in self.running.items():
            if proc.poll() is not None:
                raise RuntimeError(f"VDE service exited before verification: {name} ({proc.returncode})")

    def stop(self, name):
        proc = self.running.pop(name)
        proc.stdin.close()
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def close(self):
        for name in reversed(list(self.running)):
            self.stop(name)


def execute(work, case, paths, directory):
    peer, tools, tool_env = settings(case["hosts"] == 2)
    nonce = uuid.uuid4().hex
    runtime = Path.home() / ".my-virtio-net" / ("ci-" + nonce[:12])
    runtime.mkdir(parents=True, mode=0o700)
    for node in (("a", "b") if peer else ("a",)):
        (runtime / node).mkdir(parents=True, mode=0o700)
    services = Services(directory, runtime)
    try:
        evidence = execute_network(work, case, paths, directory, peer, tools, tool_env,
                                   nonce, runtime, services)
    finally:
        cleanup(work, case, directory)
    evidence["cleanup"] = "PASS"
    logs = ["uart0.log", "uart1.log", "uart2.log", "hosts.json", "http-requests.jsonl", "cleanup.json", "qemu-dynamic.txt"]
    evidence["logs"] = {name: sha256(directory / name) for name in logs}
    checks = [{"id": name, "status": "PASS"} for name in check_ids(case)]
    evidence_assertions(case, evidence, checks)
    return evidence, checks


def execute_network(work, case, paths, directory, peer, tools, tool_env, nonce, runtime, services):
    binary = bundle_dir(work, case) / "qemu-system-riscv64"
    deadline = time.monotonic() + case["timeout"] - 30

    def wait_for(predicate):
        while time.monotonic() < deadline:
            services.healthy()
            for log in directory.glob("uart*.log"):
                output = clean(log.read_text(errors="replace"))
                if FATAL.search(output) or f"VDE_CI_{nonce} FAIL" in output:
                    raise AssertionError("fatal guest output; inspect " + log.name)
            if predicate():
                return
            time.sleep(.2)
        raise TimeoutError("VDE readiness/guest assertion deadline exceeded")

    def text(name):
        path = directory / name
        return path.read_text(errors="replace") if path.exists() else ""

    def marker(log, suffix):
        return f"VDE_CI_{nonce} {suffix}" in text(log).splitlines()

    probe_file = directory / "shared-nfs-probe"
    probe_file.write_text(nonce)
    probe = directory / "probe.json"
    write_json(probe, {"probe_file": str(probe_file), "qemu": str(binary)})
    hosts = []
    for target in ((None, peer) if peer else (None,)):
        result = subprocess.run(command(target, "probe", probe), capture_output=True, text=True, timeout=30)
        label = "peer" if target else "local"
        (directory / (label + "-probe.log")).write_text(result.stderr)
        (directory / (label + "-probe.json")).write_text(result.stdout)
        if result.returncode:
            raise RuntimeError(label + " shared-NFS/SSH host probe failed; inspect " + label + "-probe.log")
        hosts.append(json.loads(result.stdout))
    write_json(directory / "hosts.json", hosts)
    if peer and hosts[0]["boot_id"] == hosts[1]["boot_id"]:
        raise ValueError(f"VDE controller {hosts[0]['hostname']} and peer {peer} are the same host")
    if (any(h["uid"] == 0 for h in hosts)
            or any(h["shared_nonce"] != nonce or h["qemu_sha256"] != sha256(binary) for h in hosts)):
        raise ValueError("VDE requires non-root hosts sharing this exact bundle/work directory")
    needed = subprocess.check_output(["readelf", "-d", str(binary)], text=True)
    (directory / "qemu-dynamic.txt").write_text(needed)
    symbols = subprocess.check_output(["nm", "--defined-only", str(binary)], text=True)
    if "libvdeplug" in needed or not all(re.search(r" [Tt] " + name + r"$", symbols, re.M)
                                            for name in ("vde_open_real", "vde_send", "vde_recv")):
        raise AssertionError("QEMU does not contain the bundled static VDE client")

    phase_file = directory / "phase"
    phase_file.write_text("initial")
    ready = directory / "http-ready.json"
    http_config = directory / "http-fixture.json"
    write_json(http_config, {"nonce": nonce, "phase_file": str(phase_file),
                            "ready": str(ready), "requests": str(directory / "http-requests.jsonl")})
    evidence = {}
    try:
        services.add("http", peer, ["python3", HELPER, "http", http_config])
        wait_for(ready.exists)
        port = read_json(ready)["port"]
        http_host = peer.rsplit("@", 1)[-1] if peer else socket.gethostname()
        http_address = socket.gethostbyname(http_host) + ":" + str(port)
        switches = {ep: runtime / (ep if peer else "a") / "sw" for ep in ("a", "b")}
        for node, target in ((("a", None), ("b", peer)) if peer else (("a", None),)):
            services.add("switch-" + node, target, [tools / "bin/vde_switch", "-s", runtime / node / "sw",
                         "-f", "/dev/null"], env=tool_env)
        wait_for(lambda: all((switch / "ctl").exists() for switch in switches.values()))
        services.add("gateway", None, [tools / "bin/vde_plug", runtime / "a/sw",
                     "slirp:///v4/addr='10.77.0.2/24'/dhcp=10.77.0.100/vnameserver=10.77.0.3"], env=tool_env)
        if peer:
            remote_plug = services.add("remote-plug", peer, [tools / "bin/vde_plug", switches["b"]],
                                       env=tool_env, start=False)
            services.add("link", None, [tools / "bin/vde_plug", "--", switches["a"], "=",
                         *SSH, peer, shlex.join(["python3", str(HELPER), "exec", str(remote_plug)])], env=tool_env)
            wait_for(lambda: (directory / "remote-plug.pid.json").exists())

        def start_guest(ep, stage, log):
            n = int(ep == "b")
            initrd = directory / (ep + "-" + stage + ".cpio")
            create(Path(paths["vde_guest_initrd"]), initrd, nonce, ep, stage,
                   IPS[n], IPS[1 - n], http_address)
            bundle = bundle_dir(work, case)
            machine = ("xiangshan-kunminghu,generated-dtb=on,autotest-dtb=off,dw-pcie=off,iommu-sys=off,"
                       "my-virtio-net=on,my-virtio-devices=net,my-virtio-net-backend=vde,my-virtio-net-vde-url=" +
                       str(switches[ep]) + ",my-virtio-net-mac=" + MACS[n])
            argv = [binary, "-M", machine, "-cpu", "xiangshan-kunminghu", "-smp", "1", "-m", "512M",
                    "-accel", "tcg,thread=single", "-display", "none", "-serial", "mon:stdio", "-no-reboot",
                    "-bios", bundle / "share/qemu/opensbi-riscv64-xiangshan-kmh-fw_dynamic.bin",
                    "-kernel", paths["iommu_kernel"], "-initrd", initrd,
                    "-append", "console=ttyS0,115200 earlycon=sbi rdinit=/init panic=-1 loglevel=6"]
            services.add("guest-" + ep + "-" + stage, peer if n else None, argv, log=log, clean=True)

        start_guest("a", "initial", "uart0.log")
        wait_for(lambda: marker("uart0.log", f"DHCP ep=a phase=initial ip={IPS[0]} mac={MACS[0]} router=10.77.0.2"))
        start_guest("b", "initial", "uart1.log")
        wait_for(lambda: marker("uart0.log", "DONE ep=a phase=initial") and marker("uart1.log", "DONE ep=b phase=initial"))
        names = ["switch-a", "gateway", "http"]
        if peer:
            names += ["switch-b", "link", "remote-plug"]
        infrastructure = {name: read_json(directory / (name + ".pid.json")) for name in names}
        services.stop("guest-b-initial")
        start_guest("b", "reconnect", "uart2.log")
        wait_for(lambda: marker("uart2.log", f"DHCP ep=b phase=reconnect ip={IPS[1]} mac={MACS[1]} router=10.77.0.2"))
        phase_file.write_text("reconnect")
        wait_for(lambda: marker("uart0.log", "DONE ep=a phase=reconnect") and marker("uart2.log", "DONE ep=b phase=reconnect"))
        leases = guest_assertions([text(name) for name in ("uart0.log", "uart1.log", "uart2.log")], nonce)
        requests = [json.loads(line) for line in text("http-requests.jsonl").splitlines()]
        expected = {f"/fixture/{nonce}/{ep}/{stage}" for ep in ("a", "b") for stage in ("initial", "reconnect")}
        if {r["path"] for r in requests} != expected or any(r["client"].startswith("10.77.") for r in requests):
            raise AssertionError("missing host TCP evidence for slirp outbound traffic")
        if infrastructure != {name: read_json(directory / (name + ".pid.json")) for name in infrastructure}:
            raise AssertionError("infrastructure was recreated during endpoint restart")
        evidence = {"nonce": nonce, "hosts": hosts, "transport": "ssh" if peer else "local-switch",
                    "switches": {ep: str(path) for ep, path in switches.items()},
                    "leases": leases, "dhcp": "PASS", "peer_ping": "PASS",
                    "peer_ping_checks": 4, "outbound_http": "PASS", "http_checks": 4, "http_address": http_address,
                    "reconnect": "PASS", "restart_mac": MACS[1], "infrastructure_unchanged": True,
                    "static_client": "PASS", "qemu_sha256": sha256(binary),
                    "input_sha256": {name: sha256(path) for name, path in paths.items()}}
    finally:
        services.close()
    return evidence
