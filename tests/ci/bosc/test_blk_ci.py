"""Fail-closed blk CI acceptance and lifecycle tests. GPL-2.0-or-later."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import blk_checks as bc
from blk_runner import close_vm, cleanup
import build
from common import HERE, config_hash, read_json, sha256, write_json
from lint_ci import validate_cases
from report import aggregate
from selection import choose, select


class BlkTests(unittest.TestCase):
    cases = [c for c in read_json(HERE / "cases.json")["cases"] if c["kind"] == "virtio-blk"]
    linux = next(c for c in cases if c.get("packed") is False)

    def fixture(self):
        images = {label: "/tmp/blk-fixture/" + label for label in (*bc.DISKS, "missing", "invalid")}
        evidence = dict(nonce="a" * 32, images=images, qomObject="/machine/unattached/blk")
        events, current = [], "A"
        release = read_json(HERE / "images.lock.json")["assets"]["iommu_kernel"]["kernel_release"]

        def qmp(name, args=None, result=None, error=None):
            seq = len(events) + 1
            req = dict(execute=name, id=seq)
            if args is not None:
                req["arguments"] = args
            reply = dict(id=seq)
            reply.update({"error": dict(error)} if error else {"return": {} if result is None else result})
            events.append(dict(kind="qmp", request=req, response=reply))

        def guest(action, label=None, bound=True, ok=True):
            sectors, result = bc.DISKS[label] if label else (0, "")
            value = dict(nonce=evidence["nonce"], kernel=release, online="0", ok=ok,
                         errno=0 if ok else 16, bound=bound, mounted=bound, device="virtio0", block="vda",
                         sectors=sectors, workload=label or "", packed=False,
                         result=result if action == "check" else "")
            events.append(dict(kind="guest", action=action, http=200 if ok else 409, response=value))
            if action == "check":
                qmp("qom-get", dict(path=evidence["qomObject"], property="backend-file"), images[current])

        def replace(label, error=None):
            nonlocal current
            qmp("qom-set", dict(path=evidence["qomObject"], property="backend-file", value=images[label]),
                error=dict(**{"class": "GenericError"}, desc=error) if error else None)
            if not error:
                current = label

        guest("status", "A")
        qmp("qmp_capabilities")
        qmp("qom-list", result=[dict(type="child<my-virtio-net>"), dict(type="child<my-virtio-blk>")])
        guest("check", "A")
        replace("B", "busy")
        guest("hold", "A")
        guest("unbind", "A", ok=False)
        replace("B", "busy")
        guest("release", "A")
        guest("unbind", bound=False)
        replace("missing", "No such file")
        replace("invalid", "Invalid argument")
        guest("bind", "A")
        guest("check", "A")
        previous = "A"
        for label in ("B", "C", "A"):
            guest("unbind", bound=False)
            replace(label)
            guest("status", bound=False)
            guest("bind", label)
            guest("check", label)
            events.append(dict(kind="old-image", image=previous, before="b" * 64, after="b" * 64))
            previous = label
        guest("unbind", bound=False)
        qmp("quit")
        for label, (sectors, proof) in bc.DISKS.items():
            events.append(dict(kind="offline-image", image=label, sectors=sectors,
                               proof=proof, sha256="c" * 64, fsck_exit=0))
        return evidence, events

    def test_profiles_selection_and_manifest_contract(self):
        assets = read_json(HERE / "images.lock.json")["assets"]
        validate_cases(self.cases, assets)
        ids = {c["id"] for c in self.cases}
        self.assertEqual(len(ids), 3)
        for path in ("hw/misc/my_virtio_blk.c", "my-virtio-lib/virtio/virtio_blk.c",
                     "tests/ci/bosc/blk_runner.py", "tests/ci/bosc/virtio-blk/guest.c"):
            self.assertTrue(ids <= set(choose([path])["selected"]))
        self.assertTrue(ids.isdisjoint(choose(["hw/riscv/kmh_bosc_soc.c"])["selected"]))
        self.assertTrue(all(build.case_profile(c) == "blk" for c in self.cases))
        self.assertIn("--enable-my-virtio", build.BLK_CONFIGURE)
        self.assertIn("--disable-my-virtio", build.CONFIGURE)
        for changes in ({"assets": []}, {"packed": "on"}, {"cpus": 2}, {"timeout": 1}, {"tier": "extended"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_cases([dict(self.linux, **changes)], assets)

    def test_ordered_network_and_qmp_evidence(self):
        evidence, events = self.fixture()
        result = bc.audit_events(self.linux, evidence, events)
        self.assertEqual(result["transitions"], ["A->B", "B->C", "C->A"])
        self.assertEqual(result["workloads"], ["A:42", "A:42", "B:74", "C:106", "A:42"])

    def test_cutover_requires_guest_unbind_and_explicit_bind(self):
        evidence, events = self.fixture()
        for action in ("unbind", "bind", "status", "check"):
            bad = copy.deepcopy(events)
            index = next(i for i, e in enumerate(bad) if e.get("action") == action)
            del bad[index]
            with self.subTest(action=action), self.assertRaises(ValueError):
                bc.audit_events(self.linux, evidence, bad)
        bad = copy.deepcopy(events)
        index = next(i for i, e in enumerate(bad) if e["kind"] == "qmp"
                     and e["request"]["execute"] == "qom-set" and "return" in e["response"])
        bad[index - 1], bad[index] = bad[index], bad[index - 1]
        with self.assertRaises(ValueError):
            bc.audit_events(self.linux, evidence, bad)

    def test_wrong_kernel_nonce_feature_capacity_and_workload_rejected(self):
        evidence, events = self.fixture()
        for key, value in (("kernel", "wrong"), ("nonce", "b" * 32), ("online", "0-1"),
                           ("packed", True), ("sectors", 1), ("workload", "old"),
                           ("result", "wrong"), ("device", "virtio99")):
            bad = copy.deepcopy(events)
            next(e for e in bad if e.get("action") == "check")["response"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                bc.audit_events(self.linux, evidence, bad)

    def test_failed_candidates_old_image_corruption_and_fsck_rejected(self):
        evidence, events = self.fixture()
        for kind, key, value in (("old-image", "after", "d" * 64), ("offline-image", "fsck_exit", 4),
                                 ("offline-image", "proof", "stale")):
            bad = copy.deepcopy(events)
            next(e for e in bad if e["kind"] == kind)[key] = value
            with self.subTest(kind=kind, key=key), self.assertRaises(ValueError):
                bc.audit_events(self.linux, evidence, bad)
        bad = copy.deepcopy(events)
        event = next(e for e in bad if e["kind"] == "qmp" and "error" in e["response"])
        event["response"] = dict(id=event["request"]["id"], **{"return": {}})
        with self.assertRaises(ValueError):
            bc.audit_events(self.linux, evidence, bad)

    def test_bundle_rejects_wrong_profile_and_modified_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            bundle = build.bundle_dir(work, self.linux)
            files = {}
            for name in ("qemu-system-riscv64", "virtio-blk/agent"):
                path = bundle / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")
                files[name] = sha256(path)
            source = dict(revision="rev", tracked_diff_sha256="diff", untracked_sources={})
            manifest = dict(status="PASS", profile="blk", source=source, files=files, configure=build.BLK_CONFIGURE)
            write_json(bundle / "build.json", manifest)
            with patch("build.source_identity", return_value=source), patch("build.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "libc")):
                build.verify_bundle(work, self.linux)
                (bundle / "virtio-blk/agent").write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "fixture bundle hash mismatch"):
                    build.verify_bundle(work, self.linux)
                write_json(bundle / "build.json", dict(manifest, profile="system"))
                with self.assertRaisesRegex(ValueError, "blk-enabled"):
                    build.verify_bundle(work, self.linux)

    def test_report_does_not_trust_fabricated_pass(self):
        backend = self.cases[0]
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            selection = select(work, case_ids=[backend["id"]])
            directory = work / "results" / backend["id"]
            directory.mkdir(parents=True)
            (directory / "backend.log").write_text(bc.SMOKE + "\n")
            write_json(directory / "scratch-cleanup.json", dict(cleaned=True))
            evidence = dict(scenario="backend", exitcode=0, marker=bc.SMOKE, input_sha256={},
                            qemu_sha256="a" * 64, fixture_sha256="b" * 64,
                            logs={"backend.log": sha256(directory / "backend.log")})
            bundle = build.bundle_dir(work, backend)
            manifest = dict(status="PASS", profile="blk", files={"qemu-system-riscv64": "a" * 64,
                                                                   "virtio-blk/backend-test": "b" * 64})
            write_json(bundle / "build.json", manifest)
            result = dict(id=backend["id"], status="PASS", evidence=evidence,
                          checks=[dict(id=n, status="PASS") for n in bc.CHECKS["backend"]],
                          selection_sha256=selection["config_sha256"], run_id=selection["run_id"])
            path = directory / "result.json"
            write_json(path, result)
            self.assertEqual(aggregate(work)["status"], "PASS")
            for changes in ({"checks": []}, {"evidence": {}}, {"run_id": "old"}):
                write_json(path, dict(result, **changes))
                self.assertEqual(aggregate(work)["status"], "FAIL")
            write_json(path, result)
            (directory / "backend.log").write_text("incomplete\n")
            self.assertEqual(aggregate(work)["status"], "FAIL")

    def test_linux_report_replays_raw_events_and_checks_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            selection = select(work, case_ids=[self.linux["id"]])
            directory = work / "results" / self.linux["id"]
            directory.mkdir(parents=True)
            evidence, events = self.fixture()
            evidence.update(scenario="linux", exitcode=0, forced_shutdown=False, packed=False,
                            qemu_sha256="a" * 64, fixture_sha256="b" * 64,
                            input_sha256={n: read_json(HERE / "images.lock.json")["assets"][n]["sha256"]
                                          for n in self.linux["assets"]},
                            verified=bc.audit_events(self.linux, evidence, events))
            for name in ("uart0.log", "qemu.log", "fsck-A.log", "fsck-B.log", "fsck-C.log"):
                (directory / name).write_text("fixture\n")
            write_json(directory / "cleanup.json", dict(forced=False, exitcode=0))
            write_json(directory / "scratch-cleanup.json", dict(cleaned=True))
            event_log = directory / "events.jsonl"
            event_log.write_text("".join(json.dumps(e) + "\n" for e in events))
            evidence["logs"] = {p.name: sha256(p) for p in directory.iterdir()
                                if p.name != "scratch-cleanup.json"}
            result = dict(id=self.linux["id"], status="PASS", evidence=evidence,
                          checks=[dict(id=n, status="PASS") for n in bc.CHECKS["linux"]],
                          selection_sha256=selection["config_sha256"], run_id=selection["run_id"])
            write_json(build.bundle_dir(work, self.linux) / "build.json",
                       dict(status="PASS", profile="blk", files={"qemu-system-riscv64": "a" * 64,
                                                                 "virtio-blk/agent": "b" * 64}))
            path = directory / "result.json"
            write_json(path, result)
            self.assertEqual(aggregate(work)["status"], "PASS")
            # Even a recomputed log digest cannot hide an omitted guest unbind.
            bad = copy.deepcopy(events)
            del bad[next(i for i, e in enumerate(bad) if e.get("action") == "unbind")]
            event_log.write_text("".join(json.dumps(e) + "\n" for e in bad))
            evidence["logs"]["events.jsonl"] = sha256(event_log)
            write_json(path, result)
            self.assertEqual(aggregate(work)["status"], "FAIL")
            event_log.write_text("".join(json.dumps(e) + "\n" for e in events))
            evidence["logs"]["events.jsonl"] = sha256(event_log)
            write_json(path, result)
            write_json(directory / "scratch-cleanup.json", dict(cleaned=False))
            self.assertEqual(aggregate(work)["status"], "FAIL")

    def test_cleanup_preserves_unrelated_process_and_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            owned = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                self.assertTrue(close_vm(owned)["forced"])
                self.assertIsNone(other.poll())
                work = Path(tmp)
                scratch = work / "scratch" / self.linux["id"]
                scratch.mkdir(parents=True)
                (scratch / "workload-A.ext4").write_bytes(b"test")
                (scratch / "unrelated.ext4").write_bytes(b"preserve")
                cleanup(work, self.linux, work / "result")
                self.assertFalse((scratch / "workload-A.ext4").exists())
                self.assertEqual((scratch / "unrelated.ext4").read_bytes(), b"preserve")
            finally:
                other.terminate()
                other.wait(timeout=5)
                if owned.poll() is None:
                    owned.kill()
                    owned.wait(timeout=5)

    def test_guest_changes_invalidate_selection(self):
        path = HERE / "virtio-blk/guest.c"
        original = Path.read_bytes
        with patch.object(Path, "read_bytes", lambda p: original(p) + b"\n" if p == path else original(p)):
            changed = config_hash()
        self.assertNotEqual(changed, config_hash())
