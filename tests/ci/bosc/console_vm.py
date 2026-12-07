"""Bounded real stdio/PTY/Telnet QEMU session for CI. GPL-2.0-or-later."""
import errno
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import tempfile
import time
import tty

from checks import FATAL
from common import write_json
from console_checks import Telnet, endpoints


class ConsoleVM:
    def __init__(self, command, selection, directory, timeout):
        self.command = list(map(str, command))
        self.selection, self.names = selection, endpoints(selection)
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.deadline = time.monotonic() + timeout
        self.captures = {n: bytearray() for n in self.names}
        self.readers, self.writers, self.logs = {}, {}, {}
        self.owned = []
        self.decoder = Telnet()
        self.proc = self.qmp = self.qmp_stream = self.stderr = None
        self.tmp = None
        self.forced = False
        self.telnet_address = None

    def remaining(self, limit=5):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("console case deadline expired")
        return min(left, limit)

    def attach(self, name, descriptor):
        self.readers[descriptor] = name
        self.writers[name] = descriptor
        self.captures.setdefault(name, bytearray())
        self.logs[name] = (self.directory / (name + ".log")).open("wb")

    def __enter__(self):
        try:
            self.start()
            return self
        except BaseException:
            self.close()
            raise

    def start(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="console-ci-")
        qmp_path = Path(self.tmp.name) / "qmp.sock"
        command = [*self.command, "-display", "none", "-monitor", "none", "-S",
                   "-qmp", f"unix:{qmp_path},server=on,wait=off"]
        pass_fds = ()
        if self.selection == "external":
            host, child = socket.socketpair()
            self.owned.extend((host, child))
            pass_fds = (child.fileno(),)
            self.attach("external", host.fileno())
            command += ["-serial", "null", "-serial", "null", "-chardev",
                        f"socket,id=console-ci,fd={child.fileno()}", "-serial", "chardev:console-ci"]
        else:
            command += ["-serial", "null"]
        if self.selection == "fd":
            master, slave = os.openpty()
            self.owned.extend((master, slave))
            tty.setraw(slave)
            path = os.ttyname(slave)
            command += ["-global", "my-virtio-console.input-path=" + path,
                        "-global", "my-virtio-console.output-path=" + path]
            self.attach("fd", master)
        write_json(self.directory / "command.json", command)
        self.stderr = (self.directory / "qemu.log").open("wb")
        # Inherit the CI worker's process group so its outer deadline can also
        # kill QEMU. Normal cleanup signals only this owned child.
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.stderr, pass_fds=pass_fds, bufsize=0)
        write_json(self.directory / "process.json", {"pid": self.proc.pid, "argv": command})
        if self.selection == "external":
            child.close()
        name = "stdio" if "stdio" in self.names else "stdout"
        self.attach(name, self.proc.stdout.fileno())
        self.writers["stdio"] = self.proc.stdin.fileno()
        self.live = (self.directory / "uart0.log").open("wb")
        startup = time.monotonic() + self.remaining(30)
        while True:
            self.pump()
            text = (self.directory / "qemu.log").read_text(errors="replace")
            pty = re.search(r"pty backend slave path: (/dev/pts/\d+)", text)
            tcp = re.search(r"telnet listener: (127\.0\.0\.1:\d+)", text)
            if "pty" in self.names and "pty" not in self.writers and pty:
                fd = os.open(pty[1], os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
                self.owned.append(fd)
                self.attach("pty", fd)
            if "telnet" in self.names and "telnet" not in self.writers and tcp:
                self.telnet_address = ("127.0.0.1", int(tcp[1].rsplit(":", 1)[1]))
                self.connect_telnet()
            if set(self.names).issubset(self.writers) and qmp_path.exists():
                break
            if time.monotonic() >= startup:
                raise TimeoutError("QEMU did not create selected console endpoints")
        self.qmp = socket.socket(socket.AF_UNIX)
        self.qmp.settimeout(self.remaining())
        self.qmp.connect(str(qmp_path))
        self.qmp_stream = self.qmp.makefile("rwb")
        if "QMP" not in json.loads(self.qmp_stream.readline()):
            raise AssertionError("invalid QMP greeting")
        self.request("qmp_capabilities")
        self.pump()
        if bool(pty) != ("pty" in self.names) or bool(tcp) != ("telnet" in self.names):
            raise AssertionError("QEMU created an unselected console endpoint")

    def request(self, command):
        self.qmp.settimeout(self.remaining())
        self.qmp_stream.write(json.dumps({"execute": command}).encode() + b"\n")
        self.qmp_stream.flush()
        while True:
            line = self.qmp_stream.readline()
            if not line:
                raise RuntimeError("QMP closed before reply")
            reply = json.loads(line)
            if "error" in reply:
                raise RuntimeError(f"QMP {command}: {reply['error']}")
            if "return" in reply:
                return reply["return"]

    def pump(self, timeout=0.05):
        self.remaining()
        for fd in select.select(list(self.readers), [], [], timeout)[0]:
            try:
                data = os.read(fd, 65536)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EINTR):
                    continue
                raise
            if not data:
                raise RuntimeError("console endpoint closed before completion")
            name = self.readers[fd]
            self.logs[name].write(data)
            self.logs[name].flush()
            decoded = self.decoder.decode(data) if name == "telnet" else data
            self.captures[name].extend(decoded)
            if name == (self.names[0] if self.names else "stdout"):
                self.live.write(decoded)
                self.live.flush()
        if self.proc.poll() is not None:
            raise RuntimeError(f"QEMU exited before acceptance: {self.proc.returncode}")

    def wait(self, marker):
        while True:
            for name in self.names:
                if FATAL.search(self.captures[name].decode(errors="replace")):
                    raise AssertionError("fatal Linux console output")
            if all(marker in self.captures[name] for name in self.names):
                return
            self.pump()

    def send(self, name, data):
        if name == "telnet":
            data = data.replace(b"\xff", b"\xff\xff")
        fd = self.writers[name]
        view = memoryview(data)
        while view:
            if not select.select([], [fd], [], self.remaining())[1]:
                raise TimeoutError("console input write timed out")
            count = os.write(fd, view)
            if count <= 0:
                raise RuntimeError("console input closed")
            view = view[count:]

    def connect_telnet(self):
        sock = socket.create_connection(self.telnet_address, timeout=self.remaining())
        self.owned.append(sock)
        self.decoder = Telnet()
        if "telnet" in self.logs:
            self.logs["telnet"].close()
        self.attach("telnet", sock.fileno())
        sock.sendall(b"\xff\xfd\x00\xff\xfb\x00")

    def reconnect(self):
        fd = self.writers["telnet"]
        del self.readers[fd]
        for sock in self.owned:
            if isinstance(sock, socket.socket) and sock.fileno() == fd:
                sock.close()
                break
        # Preserve the raw network capture across reconnects too.
        self.logs["telnet"].close()
        old = (self.directory / "telnet.log").read_bytes()
        self.connect_telnet()
        self.logs["telnet"].write(old)

    def close(self):
        try:
            if self.proc and self.proc.poll() is None:
                try:
                    if not self.qmp_stream:
                        raise RuntimeError("startup incomplete")
                    self.request("quit")
                    self.proc.wait(timeout=5)
                except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
                    self.forced = True
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=5)
        finally:
            if self.proc:
                for stream in (self.proc.stdin, self.proc.stdout):
                    stream.close()
                write_json(self.directory / "cleanup.json", {"exitcode": self.proc.returncode,
                           "running": self.proc.poll() is None, "forced": self.forced})
            for name in ("qmp_stream", "qmp", "stderr", "live"):
                stream = getattr(self, name, None)
                if stream:
                    stream.close()
            for stream in self.logs.values():
                stream.close()
            for descriptor in self.owned:
                if isinstance(descriptor, int):
                    os.close(descriptor)
                else:
                    descriptor.close()
            if self.tmp:
                self.tmp.cleanup()

    def __exit__(self, kind, _value, _traceback):
        self.close()
        if kind is None and (self.forced or self.proc.returncode):
            raise AssertionError("QEMU did not shut down cleanly")
