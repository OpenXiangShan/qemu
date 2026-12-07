#!/usr/bin/env python3
"""Shared-filesystem VDE helpers; no daemon, installation or root required.
SPDX-License-Identifier: GPL-2.0-or-later
"""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import time


def save(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".new")
    temporary.write_text(json.dumps(value) + "\n")
    temporary.replace(path)


def identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else fields[19]
    except FileNotFoundError:
        return None


def record(pid, group):
    return {"pid": pid, "starttime": identity(pid), "group": group,
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}


def stop(record_path):
    path = Path(record_path)
    if not path.exists():
        return
    data = json.loads(path.read_text())
    if data["boot_id"] != Path("/proc/sys/kernel/random/boot_id").read_text().strip():
        raise ValueError("cleanup attempted on a different host")
    pid = data["pid"]
    for sig, duration in ((signal.SIGTERM, 3), (signal.SIGKILL, 3)):
        actual = identity(pid)
        if actual is None:
            return
        if actual != data["starttime"] or pid <= 1:
            raise ValueError("refusing to signal a reused PID")
        if data["group"]:
            if os.getpgid(pid) != pid:
                raise ValueError("unexpected process group")
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
        deadline = time.monotonic() + duration
        while identity(pid) is not None and time.monotonic() < deadline:
            time.sleep(.05)
    if identity(pid) is not None:
        raise RuntimeError("owned process survived cleanup")


def environment(spec):
    env = os.environ.copy()
    if spec.get("clean_network_environment"):
        for name in ("LD_LIBRARY_PATH", "VDEPLUGIN_PATH", "LD_PRELOAD"):
            env.pop(name, None)
    env.update(spec.get("env", {}))
    return env


def supervise(spec):
    """EOF on the SSH control channel also cleans up the remote child."""
    interrupted = False

    def cancel(_signum, _frame):
        nonlocal interrupted
        interrupted = True

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, cancel)
    with open(spec["log"], "ab", buffering=0) as log:
        child = subprocess.Popen(spec["argv"], stdin=subprocess.PIPE,
                                 stdout=log, stderr=log, env=environment(spec),
                                 start_new_session=True)
        save(spec["pidfile"], record(child.pid, True))
        try:
            while not interrupted and child.poll() is None:
                readable, _, _ = select.select([sys.stdin.buffer], [], [], .1)
                if readable and not os.read(sys.stdin.fileno(), 1):
                    break
        finally:
            stop(spec["pidfile"])
            child.wait(timeout=10)
            child.stdin.close()
            save(spec["cleanup"], {"cleaned": True, "exitcode": child.returncode})


def serve_http(spec):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            nonce = spec["nonce"]
            if self.path == "/phase/" + nonce:
                body = Path(spec["phase_file"]).read_bytes()
            elif self.path.startswith("/fixture/" + nonce + "/"):
                body = nonce.encode()
                with open(spec["requests"], "a") as out:
                    out.write(json.dumps({"path": self.path, "client": self.client_address[0]}) + "\n")
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("0.0.0.0", 0), Handler) as server:
        save(spec["ready"], {"port": server.server_port, "nonce": spec["nonce"]})
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("run", "exec", "cleanup", "probe", "http"))
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    spec = json.loads(args.config.read_text())
    if args.mode == "probe":
        version = subprocess.run([spec["qemu"], "--version"], env=environment(
            {"clean_network_environment": True}), capture_output=True, text=True, timeout=10)
        if version.returncode:
            raise RuntimeError("shared QEMU is not executable on this host: " + version.stderr.strip())
        result = {"hostname": socket.gethostname(), "uid": os.getuid(),
                  "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                  "shared_nonce": Path(spec["probe_file"]).read_text(),
                  "qemu_sha256": hashlib.sha256(Path(spec["qemu"]).read_bytes()).hexdigest(),
                  "qemu_version": version.stdout.splitlines()[0]}
        print(json.dumps(result))
    elif args.mode == "cleanup":
        stop(spec["pidfile"])
        save(spec["cleanup"], {"cleaned": True})
    elif args.mode == "http":
        serve_http(spec)
    elif args.mode == "exec":
        # Preserve stdin/stdout for the binary Ethernet stream inside SSH.
        save(spec["pidfile"], record(os.getpid(), False))
        with open(spec["log"], "ab", buffering=0) as log:
            os.dup2(log.fileno(), sys.stderr.fileno())
            os.execvpe(spec["argv"][0], spec["argv"], environment(spec))
    else:
        supervise(spec)


if __name__ == "__main__":
    main()
