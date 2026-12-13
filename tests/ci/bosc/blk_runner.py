"""Guest network control -> QMP cutover -> guest validation. GPL-2.0-or-later."""
import http.client
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import tempfile
import time
import uuid

from blk_build import linux_inputs
from blk_checks import CHECKS, DISKS, SMOKE, audit_events, evidence_assertions
from build import bundle_dir
from checks import FATAL
from common import run_logged, sha256, write_json


def image(scratch, directory, label, mib, value):
    stage = scratch / ("files-" + label)
    stage.mkdir()
    (stage / "workload-id").write_text(label + "\n")
    (stage / "input.txt").write_text(str(value) + "\n")
    (stage / "run.sh").write_text(
        '#!/bin/sh\nset -eu\nread n <input.txt\nread id <workload-id\n'
        'printf "%s:%s\\n" "$id" "$((n * 2))"\n')
    (stage / "run.sh").chmod(0o755)
    (stage / "SHA256SUMS").write_text("".join(
        f"{sha256(stage / name)}  {name}\n" for name in ("workload-id", "input.txt", "run.sh")))
    path = scratch / ("workload-" + label + ".ext4")
    with path.open("xb") as stream:
        stream.truncate(mib * 1024 * 1024)
    run_logged(["mke2fs", "-q", "-F", "-t", "ext4", "-d", stage, path],
               directory / ("mkfs-" + label + ".log"), timeout=30)
    return path


class QMP:
    def __init__(self, path, record, remaining):
        self.sock = socket.socket(socket.AF_UNIX)
        self.remaining, self.record, self.seq = remaining, record, 0
        try:
            self.sock.settimeout(remaining(30))
            self.sock.connect(str(path))
            self.stream = self.sock.makefile("rwb", buffering=0)
            if "QMP" not in json.loads(self.stream.readline()):
                raise ValueError("invalid QMP greeting")
            self.command("qmp_capabilities")
        except BaseException:
            self.close()
            raise

    def command(self, name, arguments=None, error=False):
        self.sock.settimeout(self.remaining(30))
        self.seq += 1
        request = {"execute": name, "id": self.seq}
        if arguments is not None:
            request["arguments"] = arguments
        self.sock.sendall(json.dumps(request).encode() + b"\n")
        while True:
            line = self.stream.readline()
            if not line:
                raise RuntimeError("QMP disconnected")
            reply = json.loads(line)
            if reply.get("id") == self.seq:
                break
        self.record("qmp", request=request, response=reply)
        if error:
            if "error" not in reply:
                raise AssertionError("expected QMP rejection")
            return reply["error"]
        if "return" not in reply:
            raise AssertionError(reply)
        return reply["return"]

    def blk_object(self):
        pending = ["/machine"]
        for _ in range(100):
            if not pending:
                break
            path = pending.pop(0)
            for item in self.command("qom-list", {"path": path}):
                if item["type"] == "child<my-virtio-blk>":
                    return path + "/" + item["name"]
                if item["type"].startswith("child<"):
                    pending.append(path + "/" + item["name"])
        raise RuntimeError("my-virtio-blk object not found")

    def close(self):
        if hasattr(self, "stream"):
            self.stream.close()
        self.sock.close()


def close_vm(proc):
    """Only the Popen child is owned; inherit the CI worker's process group."""
    forced = proc.poll() is None
    if forced:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    return {"forced": forced, "exitcode": proc.returncode}


def linux_case(work, case, paths, directory, bundle):
    scratch = work / "scratch" / case["id"]
    scratch.mkdir(parents=True, exist_ok=False)
    nonce = uuid.uuid4().hex
    deadline = time.monotonic() + case["timeout"]

    def remaining(limit=20):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("blk case deadline expired")
        return min(left, limit)

    kernel, initrd = linux_inputs(paths, bundle / "virtio-blk/agent", scratch, nonce)
    disks = {label: image(scratch, directory, label, mib, value)
             for label, mib, value in (("A", 64, 21), ("B", 96, 37), ("C", 96, 53))}
    disks.update(missing=scratch / "missing.ext4", invalid=scratch / "unaligned.raw")
    disks["invalid"].write_bytes(b"invalid")
    evidence = {"nonce": nonce, "packed": case["packed"], "images": {k: str(p) for k, p in disks.items()}}
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = qmp = None
    cleanup = {"forced": False, "exitcode": None}
    with (directory / "events.jsonl").open("w") as events:
        def record(kind, **fields):
            events.write(json.dumps({"kind": kind, "time": time.time(), **fields}) + "\n")
            events.flush()

        def guest(action="status", failure=False):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=remaining())
            try:
                conn.request("GET" if action == "status" else "POST", "/" + action,
                             headers={"Content-Length": "0"})
                response = conn.getresponse()
                value = json.loads(response.read())
                record("guest", action=action, http=response.status, response=value)
                if value["ok"] == failure or value["nonce"] != nonce:
                    raise AssertionError("guest action failed or reached another test: " + str(value))
                return value
            finally:
                conn.close()

        try:
            with tempfile.TemporaryDirectory(prefix="blk-ci-") as sockets:
                qmp_path = Path(sockets) / "qmp.sock"
                machine = ("xiangshan-kunminghu,generated-dtb=on,dw-pcie=off,iommu-sys=off,"
                           "my-virtio-blk=on,my-virtio-net=on,my-virtio-devices=blk,,net,"
                           f"my-virtio-blk-image={disks['A']},"
                           f"my-virtio-net-hostfwd=tcp:127.0.0.1:{port}:10.0.2.15:19090,"
                           f"my-virtio-packed={'on' if case['packed'] else 'off'}")
                command = [str(bundle / "qemu-system-riscv64"), "-L", str(bundle / "share/qemu"),
                           "-M", machine, "-accel", "tcg,thread=single", "-cpu", "xiangshan-kunminghu",
                           "-smp", "1", "-m", "16G", "-bios", str(paths["video_socket_firmware"]),
                           "-kernel", str(kernel), "-initrd", str(initrd), "-append",
                           "console=ttyS0,115200 earlycon=sbi loglevel=5 rdinit=/init nokaslr random.trust_cpu=on",
                           "-display", "none", "-monitor", "none", "-serial", "file:" + str(directory / "uart0.log"),
                           "-no-reboot", "-qmp", f"unix:{qmp_path},server=on,wait=off"]
                write_json(directory / "command.json", command)
                (directory / "replay-command.txt").write_text(shlex.join(command) + "\n")
                env = dict(os.environ, LC_ALL="C")
                with (directory / "qemu.log").open("wb") as log:
                    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                            stderr=subprocess.STDOUT, env=env)
                    write_json(directory / "process.json", {"pid": proc.pid, "argv": command,
                               "worker_pgid": os.getpgrp()})
                    while True:
                        if proc.poll() is not None:
                            raise RuntimeError("QEMU exited before network readiness")
                        remaining()
                        try:
                            guest()
                            break
                        except (OSError, http.client.HTTPException, ValueError):
                            time.sleep(min(0.2, remaining()))
                    qmp = QMP(qmp_path, record, remaining)
                    obj = evidence["qomObject"] = qmp.blk_object()

                    def current():
                        return qmp.command("qom-get", {"path": obj, "property": "backend-file"})

                    def replace(label, error=False):
                        return qmp.command("qom-set", {"path": obj, "property": "backend-file",
                                                       "value": str(disks[label])}, error=error)

                    def check(label):
                        value = guest("check")
                        if (value["workload"] != label or value["sectors"] != DISKS[label][0]
                                or value["result"] != DISKS[label][1] or value["packed"] is not case["packed"]
                                or current() != str(disks[label])):
                            raise AssertionError("incorrect replacement disk: " + str(value))

                    check("A")
                    replace("B", error=True)
                    current()
                    guest("hold")
                    guest("unbind", failure=True)
                    replace("B", error=True)
                    guest("release")
                    guest("unbind")
                    replace("missing", error=True)
                    replace("invalid", error=True)
                    current()
                    guest("bind")
                    check("A")
                    previous = "A"
                    for label in ("B", "C", "A"):
                        guest("unbind")
                        old_hash = sha256(disks[previous])
                        replace(label)
                        current()
                        guest("status")
                        guest("bind")
                        check(label)
                        after = sha256(disks[previous])
                        record("old-image", image=previous, before=old_hash, after=after)
                        if old_hash != after:
                            raise AssertionError("old backend changed after cutover")
                        previous = label
                    guest("unbind")
                    qmp.command("quit")
                    proc.wait(timeout=remaining(20))
                    if proc.returncode != 0:
                        raise AssertionError("abnormal QEMU exit")
        finally:
            if qmp:
                qmp.close()
            if proc:
                cleanup = close_vm(proc)
            write_json(directory / "cleanup.json", cleanup)
        for label, (sectors, expected) in DISKS.items():
            run_logged(["e2fsck", "-f", "-n", disks[label]], directory / f"fsck-{label}.log",
                       timeout=remaining(30))
            proof_log = directory / f"proof-{label}.log"
            run_logged(["debugfs", "-R", "cat /write-proof", disks[label]], proof_log, timeout=remaining(30))
            if proof_log.read_text().splitlines()[-1] != expected:
                raise AssertionError("missing persisted write proof")
            record("offline-image", image=label, sectors=sectors, proof=expected,
                   sha256=sha256(disks[label]), fsck_exit=0)
    if FATAL.search((directory / "uart0.log").read_text(errors="replace")):
        raise AssertionError("fatal Linux output")
    evidence.update(exitcode=cleanup["exitcode"], forced_shutdown=cleanup["forced"])
    evidence["verified"] = audit_events(case, evidence,
        [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()])
    return evidence


def execute(work, case, paths, directory):
    bundle = bundle_dir(work, case)
    if case["scenario"] == "backend":
        fixture = bundle / "virtio-blk/backend-test"
        run_logged([fixture], directory / "backend.log", timeout=case["timeout"])
        evidence = {"marker": SMOKE, "exitcode": 0}
    else:
        fixture = bundle / "virtio-blk/agent"
        evidence = linux_case(work, case, paths, directory, bundle)
    evidence.update(scenario=case["scenario"], qemu_sha256=sha256(bundle / "qemu-system-riscv64"),
                    fixture_sha256=sha256(fixture), input_sha256={n: sha256(p) for n, p in paths.items()},
                    logs={p.name: sha256(p) for p in directory.iterdir()
                          if p.is_file() and (p.suffix == ".log" or p.name in ("events.jsonl", "cleanup.json"))
                          and p.name != "worker.log"})
    checks = [{"id": name, "status": "PASS"} for name in CHECKS[case["scenario"]]]
    evidence_assertions(case, evidence, checks, directory)
    return evidence, checks


def cleanup(work, case, directory):
    scratch = work / "scratch" / case["id"]
    removed = []
    for name in ("workload-A.ext4", "workload-B.ext4", "workload-C.ext4", "unaligned.raw"):
        path = scratch / name
        if path.is_file() and not path.is_symlink():
            path.unlink()
            removed.append(name)
    write_json(directory / "scratch-cleanup.json", {"cleaned": True, "removed": removed})
