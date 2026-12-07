"""Negative tests for cross-host identity, evidence and cancellation cleanup.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import build
from common import HERE, catalog, read_json, write_json
from lint_ci import validate_cases
from report import aggregate
from selection import choose, select
from vde_checks import ASSETS, CHECKS, IPS, MACS, check_ids, evidence_assertions, guest_assertions


class VdeTests(unittest.TestCase):
    case = next(c for c in catalog() if c["id"] == "virtio-net-vde-two-hosts")
    local_case = next(c for c in catalog() if c["id"] == "virtio-net-vde-local")

    def test_selection_build_profile_and_schema(self):
        specs = read_json(HERE / "images.lock.json")["assets"]
        validate_cases([self.case, self.local_case], specs)
        for name in ("hw/misc/my_virtio_net.c", "my-virtio-lib/backend/virtio_backend_net_vde.c",
                     "hw/riscv/xiangshan_kmh.c", "tests/ci/bosc/vde_runner.py"):
            self.assertIn(self.case["id"], choose([name])["selected"])
            self.assertIn(self.local_case["id"], choose([name])["selected"])
        self.assertNotIn(self.case["id"], choose(["docs/system/riscv/xiangshan-kunminghu.rst"])["selected"])
        self.assertEqual(build.case_profile(self.case), "vde")
        self.assertIn("--enable-my-virtio", build.VDE_CONFIGURE)
        self.assertTrue({"--disable-vde", "--disable-slirp"}.issubset(build.VDE_CONFIGURE))
        self.assertIn("--disable-sndio", build.VDE_CONFIGURE)
        self.assertIn("--disable-my-virtio", build.CONFIGURE)
        for change in ({"hosts": 1}, {"guests": 1}, {"assets": []}, {"tier": "manual"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_cases([dict(self.case, **change)], specs)

    @staticmethod
    def logs(nonce):
        logs = []
        for ep, phase in (("a", "initial"), ("b", "initial"), ("b", "reconnect")):
            n = int(ep == "b")
            lines = [f"VDE_CI_{nonce} BOOT ep={ep} phase={phase} cpus=0 kernel=6.18.34",
                     f"VDE_CI_{nonce} DHCP ep={ep} phase={phase} ip={IPS[n]} mac={MACS[n]} router=10.77.0.2"]
            for stage in (["initial", "reconnect"] if ep == "a" else [phase]):
                lines += ["3 packets transmitted, 3 packets received, 0% packet loss",
                          f"VDE_CI_{nonce} PING ep={ep} phase={stage} peer={IPS[1-n]} bytes=1472 count=3",
                          f"VDE_CI_{nonce} HTTP ep={ep} phase={stage}",
                          f"VDE_CI_{nonce} DONE ep={ep} phase={stage}"]
            logs.append("\n".join(lines) + "\n")
        return logs

    def test_guest_requires_real_dhcp_ping_http_and_restart(self):
        logs = self.logs("nonce")
        self.assertEqual(len(guest_assertions(logs, "nonce")), 3)
        for index, original, replacement in ((0, "DHCP", "echo DHCP"), (0, "PING", "echo PING"),
                                              (1, "HTTP", "echo HTTP"), (2, MACS[1], MACS[0]),
                                              (0, "bytes=1472", "bytes=56"), (2, "reconnect", "initial")):
            bad = logs.copy()
            bad[index] = bad[index].replace(original, replacement)
            with self.subTest(original=original), self.assertRaises(AssertionError):
                guest_assertions(bad, "nonce")
        for bad in ([logs[0] + logs[0], *logs[1:]], [logs[0] + "Kernel panic", *logs[1:]]):
            with self.assertRaises(AssertionError):
                guest_assertions(bad, "nonce")

    def evidence(self):
        specs = read_json(HERE / "images.lock.json")["assets"]
        return {"hosts": [{"hostname": "a", "boot_id": "boot-a", "uid": 1000, "shared_nonce": "n", "qemu_sha256": "a" * 64},
                          {"hostname": "b", "boot_id": "boot-b", "uid": 1000, "shared_nonce": "n", "qemu_sha256": "a" * 64}],
                "nonce": "n", "qemu_sha256": "a" * 64, "input_sha256": {n: specs[n]["sha256"] for n in ASSETS},
                "transport": "ssh", "switches": {"a": "/private/a/sw", "b": "/private/b/sw"},
                "logs": {"uart0.log": "b" * 64}, "peer_ping_checks": 4, "http_checks": 4,
                "restart_mac": MACS[1], "infrastructure_unchanged": True,
                "leases": [{"ep": ep, "phase": phase, "ip": IPS[int(ep == "b")], "mac": MACS[int(ep == "b")]}
                           for ep, phase in (("a", "initial"), ("b", "initial"), ("b", "reconnect"))],
                **{n: "PASS" for n in ("dhcp", "peer_ping", "outbound_http", "reconnect", "static_client", "cleanup")}}

    def test_evidence_rejects_one_host_partial_or_different_inputs(self):
        checks = [{"id": name, "status": "PASS"} for name in CHECKS]
        good = self.evidence()
        evidence_assertions(self.case, good, checks)
        for field in ("hosts", "qemu_sha256", "input_sha256", "logs", "cleanup", "restart_mac", "infrastructure_unchanged", "leases"):
            bad = copy.deepcopy(good)
            bad.pop(field)
            with self.subTest(field=field), self.assertRaises(ValueError):
                evidence_assertions(self.case, bad, checks)
        for field, value in (("boot_id", "boot-a"), ("uid", 0), ("qemu_sha256", "c" * 64), ("shared_nonce", "stale")):
            bad = copy.deepcopy(good)
            bad["hosts"][1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                evidence_assertions(self.case, bad, checks)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            selection = select(work, case_ids=[self.case["id"]])
            write_json(work / "results" / self.case["id"] / "result.json",
                       dict(id=self.case["id"], status="PASS", evidence={}, checks=checks,
                            selection_sha256=selection["config_sha256"], run_id=selection["run_id"]))
            self.assertEqual(aggregate(work)["status"], "FAIL")

    def test_auto_peer_selects_other_host_and_rejects_unknown_or_ambiguous(self):
        import socket
        from vde_runner import automatic_peer
        for address, expected in (("172.19.20.31", "172.19.20.32"),
                                  ("172.19.20.32", "172.19.20.31")):
            info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]
            with self.subTest(address=address), patch("vde_runner.socket.getaddrinfo", return_value=info):
                self.assertEqual(automatic_peer(), "guoyaxing@" + expected)
        for addresses in (("127.0.0.1",), ("172.19.20.31", "172.19.20.32")):
            info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in addresses]
            with patch("vde_runner.socket.getaddrinfo", return_value=info), self.assertRaises(ValueError):
                automatic_peer()

    def test_local_case_ignores_peer_and_explicit_peer_preserves_override(self):
        from vde_runner import settings
        with patch.dict(os.environ, {"BOSC_CI_VDE_PEER": "user@other-host"}), \
                patch("vde_runner.Path.is_file", return_value=True), \
                patch("vde_runner.automatic_peer") as automatic:
            self.assertEqual(settings()[0], "user@other-host")
            self.assertIsNone(settings(False)[0])
            automatic.assert_not_called()

    def test_local_evidence_requires_one_host_and_one_shared_switch(self):
        good = self.evidence()
        good["hosts"] = good["hosts"][:1]
        good.update(transport="local-switch", switches={"a": "/private/a/sw", "b": "/private/a/sw"})
        checks = [{"id": name, "status": "PASS"} for name in check_ids(self.local_case)]
        evidence_assertions(self.local_case, good, checks)
        for changes in ({"transport": "ssh"}, {"hosts": self.evidence()["hosts"]},
                        {"switches": self.evidence()["switches"]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                evidence_assertions(self.local_case, dict(good, **changes), checks)
        with self.assertRaises(ValueError):
            evidence_assertions(self.case, good, checks)

    def test_failed_preflight_removes_owned_runtime(self):
        from vde_runner import execute
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "result"
            directory.mkdir()
            with patch("vde_runner.Path.home", return_value=root), \
                    patch("vde_runner.settings", return_value=(None, root, {})), \
                    patch("vde_runner.execute_network", side_effect=ValueError("preflight failed")), \
                    self.assertRaisesRegex(ValueError, "preflight failed"):
                execute(root, self.local_case, {}, directory)
            self.assertTrue(read_json(directory / "cleanup.json")["cleaned"])
            self.assertFalse(Path(read_json(directory / "vde-services.json")["runtime"]).exists())

    def test_control_channel_eof_terminates_owned_child(self):
        from vde_process import identity
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "service.json"
            write_json(config, {"argv": [sys.executable, "-c", "import time; time.sleep(60)"],
                                "log": str(root / "log"), "pidfile": str(root / "pid.json"),
                                "cleanup": str(root / "cleanup.json")})
            proc = subprocess.Popen([sys.executable, HERE / "vde_process.py", "run", config], stdin=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while not (root / "pid.json").exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                pid = read_json(root / "pid.json")["pid"]
                self.assertIsNotNone(identity(pid))
                proc.stdin.close()
                proc.wait(timeout=10)
                self.assertIsNone(identity(pid))
                self.assertTrue(read_json(root / "cleanup.json")["cleaned"])
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)

    def test_cleanup_refuses_pid_reuse(self):
        from vde_process import stop
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pid.json"
            write_json(path, {"pid": os.getpid(), "starttime": "invalid", "group": False,
                             "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()})
            with patch("vde_process.os.kill") as kill, self.assertRaises(ValueError):
                stop(path)
            kill.assert_not_called()

    def test_userland_rejects_missing_loader_corruption_and_wrong_arch(self):
        import hashlib
        import struct
        from vde_initrd import pack, userland
        data = bytearray(64)
        data[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", data, 18, 243)
        names = ["bin/busybox", "lib/ld-linux-riscv64-lp64d.so.1", "lib/libc.so.6", "lib/libresolv.so.2"]
        dirs = [("bin", 0o040755, b"", 0, 0), ("lib", 0o040755, b"", 0, 0)]
        files = [(name, 0o100755, bytes(data), 0, 0) for name in names]
        raw = bytes(pack([*dirs, *files]))
        spec = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                "files_sha256": {name: hashlib.sha256(data).hexdigest() for name in names}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.cpio"
            path.write_bytes(raw)
            with patch("vde_initrd.read_json", return_value={"assets": {"vde_guest_initrd": spec}}):
                self.assertEqual(userland(path), raw)
                path.write_bytes(raw[:-1])
                with self.assertRaises(ValueError):
                    userland(path)
            for wrong in (bytes(pack([*dirs, *files[:1]])),
                          bytes(pack([*dirs, *(f[:2] + (b"not an ELF",) + f[3:] for f in files)]))):
                bad_spec = dict(spec, size=len(wrong), sha256=hashlib.sha256(wrong).hexdigest())
                path.write_bytes(wrong)
                with patch("vde_initrd.read_json", return_value={"assets": {"vde_guest_initrd": bad_spec}}), self.assertRaises(ValueError):
                    userland(path)
