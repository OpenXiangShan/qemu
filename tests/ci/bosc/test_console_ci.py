"""Console CI negative acceptance tests. SPDX-License-Identifier: GPL-2.0-or-later."""
import copy
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import build
import console_checks as cc
from common import HERE, config_hash, read_json, sha256, write_json
from console_vm import ConsoleVM
from lint_ci import validate_cases
from report import aggregate
from selection import choose, select


class ConsoleTests(unittest.TestCase):
    cases = [c for c in read_json(HERE / "cases.json")["cases"] if c["kind"] == "virtio-console"]
    linux = next(c for c in cases if c.get("backend") == "pty+telnet+stdio")

    def good_evidence(self):
        names = cc.endpoints(self.linux["backend"])
        specs = read_json(HERE / "images.lock.json")["assets"]
        evidence = dict(scenario="linux", backend=self.linux["backend"], endpoints=names,
                        input_sources=names, kernel=specs["iommu_kernel"]["kernel_release"], online="0",
                        output_sha256={n: "a" * 64 for n in names}, common_output_bytes=2048,
                        concurrent_bytes=768, raw_sha256="b" * 64, source_order=True, binary_echo=True,
                        telnet_reconnect=True, exitcode=0, forced_shutdown=False,
                        dt=dict(stdout_path="/soc/virtio0@310a0000", sha256="c" * 64),
                        qemu_sha256="d" * 64, logs={"uart0.log": "e" * 64},
                        input_sha256={n: specs[n]["sha256"] for n in self.linux["assets"]})
        checks = [dict(id=n, status="PASS") for n in cc.CHECKS["linux"]]
        return evidence, checks

    def test_selection_profiles_and_locked_assets(self):
        specs = read_json(HERE / "images.lock.json")["assets"]
        validate_cases(self.cases, specs)
        mr = {c["id"] for c in self.cases if c["tier"] == "mr"}
        full = {c["id"] for c in self.cases}
        self.assertEqual((len(mr), len(full)), (3, 11))
        for path in ("hw/misc/my_virtio_console.c", "my-virtio-lib/backend/virtio_backend_console.c",
                     "tests/ci/bosc/console_runner.py", "tests/ci/bosc/virtio-console/guest.c"):
            selected = set(choose([path])["selected"])
            self.assertTrue(mr <= selected)
            self.assertTrue((full - mr).isdisjoint(selected))
            self.assertTrue(full <= set(choose([path], extended=True)["selected"]))
        self.assertTrue(full.isdisjoint(choose(["hw/riscv/kmh_bosc_soc.c"])["selected"]))
        self.assertIn("--enable-my-virtio", build.CONSOLE_CONFIGURE)
        self.assertIn("--disable-my-virtio", build.CONFIGURE)
        self.assertTrue(all(build.case_profile(c) == "console" for c in self.cases))
        for changes in ({"assets": ["kernel"]}, {"backend": "fd+pty"}, {"cpus": 2},
                        {"timeout": 10}, {"tier": "extended"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_cases([dict(self.linux, **changes)], specs)

    def test_telnet_fragmentation_and_binary_bytes(self):
        data = b"\0\xffhello\r\n"
        wire = b"\xff\xfb\x00\xff\xfd\x00\xff\xfa\x18abc\xff\xf0" + data.replace(b"\xff", b"\xff\xff")
        for width in range(1, len(wire) + 1):
            decoder = cc.Telnet()
            self.assertEqual(b"".join(decoder.decode(wire[i:i + width])
                                      for i in range(0, len(wire), width)), data)

    def test_concurrent_order_loss_and_divergent_outputs(self):
        names = cc.endpoints(self.linux["backend"])
        payloads = cc.payloads(names)
        # Interleave sources byte-by-byte; only source-local order is promised.
        raw = bytes(b for values in zip(*payloads.values()) for b in values)
        token = b"TOKEN"
        stream = token + b":RAW_ECHO\n" + raw + b"\n" + token + b":RAW_DONE\n"
        streams = {n: stream for n in names}
        self.assertEqual(cc.raw_assertions(streams, token, names), (768, hashlib.sha256(raw).hexdigest()))
        for bad in (stream.replace(raw[:8], raw[1:9], 1), stream.replace(raw, raw[:-1]),
                    stream.replace(raw, raw[::-1])):
            with self.subTest(bad=bad[:30]), self.assertRaises(AssertionError):
                cc.raw_assertions(dict(streams, pty=bad), token, names)

    def test_incomplete_or_mismatched_success_rejected(self):
        good, checks = self.good_evidence()
        cc.evidence_assertions(self.linux, good, checks)
        for changes in ({"input_sources": ["pty"]}, {"concurrent_bytes": 767}, {"online": "0-1"},
                        {"output_sha256": {"pty": "a" * 64, "telnet": "b" * 64, "stdio": "a" * 64}},
                        {"telnet_reconnect": False}, {"binary_echo": False}, {"exitcode": -15},
                        {"forced_shutdown": True}, {"input_sha256": {}}, {"kernel": "wrong"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                cc.evidence_assertions(self.linux, dict(good, **changes), checks)
        with self.assertRaises(ValueError):
            cc.evidence_assertions(self.linux, good, checks[:-1])

    def test_final_report_rejects_missing_console_checks(self):
        good, checks = self.good_evidence()
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            selection = select(work, case_ids=[self.linux["id"]])
            result = dict(id=self.linux["id"], status="PASS", evidence=good, checks=checks,
                          selection_sha256=selection["config_sha256"], run_id=selection["run_id"])
            path = work / "results" / self.linux["id"] / "result.json"
            write_json(path, result)
            self.assertEqual(aggregate(work)["status"], "PASS")
            for field in ("checks", "evidence"):
                bad = copy.deepcopy(result)
                del bad[field]
                write_json(path, bad)
                self.assertEqual(aggregate(work)["status"], "FAIL")

    def test_bundle_requires_console_profile_and_matching_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp, patch("build.source_identity", return_value={}) as identity:
            work = Path(tmp)
            bundle = build.bundle_dir(work, self.linux)
            files = {}
            for name in ("qemu-system-riscv64", "virtio-console/probe"):
                path = bundle / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"compiled fixture")
                files[name] = sha256(path)
            source = dict(revision="rev", tracked_diff_sha256="diff", untracked_sources={})
            identity.return_value = source
            manifest = dict(status="PASS", profile="console", source=source, files=files,
                            configure=build.CONSOLE_CONFIGURE)
            write_json(bundle / "build.json", manifest)
            with patch("build.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "libc")):
                build.verify_bundle(work, self.linux)
                (bundle / "virtio-console/probe").write_bytes(b"different binary")
                with self.assertRaisesRegex(ValueError, "fixture bundle hash mismatch"):
                    build.verify_bundle(work, self.linux)
            write_json(bundle / "build.json", dict(manifest, profile="system"))
            with self.assertRaisesRegex(ValueError, "console-enabled"):
                build.verify_bundle(work, self.linux)

    def test_startup_failure_cleans_only_owned_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            vm = ConsoleVM([], "none", Path(tmp), 5)
            vm.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            try:
                vm.close()
                self.assertIsNotNone(vm.proc.poll())
                self.assertIsNone(other.poll())
                self.assertTrue(read_json(Path(tmp) / "cleanup.json")["forced"])
            finally:
                other.terminate()
                other.wait(timeout=5)

    def test_guest_changes_invalidate_selection(self):
        path = HERE / "virtio-console/init.sh"
        original = path.read_bytes()
        # Do not mutate the checkout; vary only the bytes observed by the hash.
        read = Path.read_bytes
        with patch.object(Path, "read_bytes", lambda p: original + b"\n" if p == path else read(p)):
            modified = config_hash()
        self.assertNotEqual(modified, config_hash())
