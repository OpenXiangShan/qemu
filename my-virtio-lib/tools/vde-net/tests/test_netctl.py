#!/usr/bin/env python3
"""Regression with real VDE tools when VDE_NET_RUNTIME is set."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TOOL = Path(__file__).resolve().parents[1] / "virtio-netctl"
API = runpy.run_path(str(TOOL), run_name="netctl_test_api")
RUNTIME = os.environ.get("VDE_NET_RUNTIME")
CLIENT = os.environ.get("VDE_NET_TEST_CLIENT")


def config(root, name="testnet"):
    return {
        "version": 1, "name": name,
        "runtime": {"source": RUNTIME or "/runtime", "lib_dir": "lib/x86_64-linux-gnu"},
        "nodes": {key: {"local": True, "install_dir": str(root / "install"),
                         "run_dir": str(root / name / key)} for key in ("a", "b")},
        "links": [{"from": "a", "to": "b"}],
        "gateway": {"node": "a", "address": "10.77.0.2/24", "dhcp_start": "10.77.0.100", "dns": "10.77.0.3"},
        "guests": {"one": {"node": "a", "mac": "52:54:00:77:00:11", "ipv4": "10.77.0.11/24"},
                   "two": {"node": "b", "mac": "52:54:00:77:00:12", "ipv4": "10.77.0.12/24"}}
    }


class ConfigTest(unittest.TestCase):
    def test_local_discovery_filters_hosts_users_and_requires_node_selection(self):
        with tempfile.TemporaryDirectory(prefix="vnet-discovery-") as folder:
            root = Path(folder)
            for node in ("a", "b", "foreign"):
                run = root / ".my-virtio-net/lab" / node
                payload = {"name": "lab", "node": node, "run_dir": str(run),
                           "entry": str(TOOL), "attachment": {"mac_prefix": "02:11:22:33"}}
                API["owned_run"](payload, create=True)
                API["publish_network"](payload, run)
            foreign = root / ".my-virtio-net/lab/foreign/network.json"
            record = json.loads(foreign.read_text())
            record["host_id"] = "another-host"
            foreign.write_text(json.dumps(record))
            with mock.patch.object(Path, "home", return_value=root):
                with self.assertRaisesRegex(API["Error"], "multiple local nodes"):
                    API["local_network"]("lab")
                self.assertEqual(API["local_network"]("lab", "a")["node"], "a")
                path = root / ".my-virtio-net/lab/b/network.json"
                value = json.loads(path.read_text())
                value["uid"] = os.getuid() + 1
                path.write_text(json.dumps(value))
                self.assertEqual(API["local_network"]("lab")["node"], "a")
                with self.assertRaises(API["Error"]):
                    API["local_network"](str(foreign))

    def test_refuses_a_run_directory_belonging_to_another_network(self):
        with tempfile.TemporaryDirectory(prefix="vnet-owner-") as folder:
            root = Path(folder)
            value = config(root)
            run = Path(value["nodes"]["a"]["run_dir"])
            run.mkdir(parents=True)
            (run / "owner.json").write_text(json.dumps({"name": "some-other-network", "node": "a", "uid": os.getuid()}))
            (run / "desired.json").write_text(json.dumps({"entry": "/bin/false"}))
            path = root / "config.json"
            path.write_text(json.dumps(value))
            loaded = API["load_config"](path)
            with self.assertRaises(API["Error"]):
                API["resolve_node"](loaded, "a")
            self.assertEqual(json.loads((run / "owner.json").read_text())["name"], "some-other-network")

    def test_rejects_loops_duplicate_addresses_and_unknown_fields(self):
        with tempfile.TemporaryDirectory(prefix="vnet-unit-") as folder:
            root = Path(folder)
            original = config(root)
            variants = []
            bad = copy.deepcopy(original)
            bad["links"].append({"from": "b", "to": "a"})
            variants.append(bad)
            bad = copy.deepcopy(original)
            bad["guests"]["two"]["mac"] = bad["guests"]["one"]["mac"]
            variants.append(bad)
            bad = copy.deepcopy(original)
            bad["guests"]["two"]["ipv4"] = "10.77.0.2/24"
            variants.append(bad)
            bad = copy.deepcopy(original)
            bad["nodes"]["a"]["password"] = "not-a-supported-setting"
            variants.append(bad)
            for index, value in enumerate(variants):
                filename = root / (str(index) + ".json")
                filename.write_text(json.dumps(value))
                with self.subTest(index=index), self.assertRaises(API["Error"]):
                    API["load_config"](filename)

    def test_pid_reuse_guard_does_not_kill_other_process(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try:
            record = API["process_info"](child.pid)
            stale = dict(record, start_time=str(int(record["start_time"]) + 1))
            self.assertFalse(API["stop_record"](stale, group=True))
            self.assertIsNone(child.poll())
            self.assertTrue(API["stop_record"](record, group=True))
            child.wait(timeout=5)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()


@unittest.skipUnless(RUNTIME, "set VDE_NET_RUNTIME to a private runtime/usr directory")
class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=".vnet-life-", dir=str(Path.home()))
        self.root = Path(self.temporary.name)
        self.files = []
        self.clients = []
        self.value = config(self.root)
        self.filename = self.save(self.value)

    def save(self, value, suffix=""):
        filename = self.root / (value["name"] + suffix + ".json")
        filename.write_text(json.dumps(value))
        self.files.append(filename)
        return filename

    def cli(self, command, filename=None, extra=(), expected=0):
        result = subprocess.run([sys.executable, str(TOOL), command, str(filename or self.filename),
                                 "--json", *extra], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def status(self):
        result = subprocess.run([sys.executable, str(TOOL), "status", str(self.filename), "--json"],
                                capture_output=True, text=True, timeout=20)
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        return json.loads(result.stdout)

    def wait(self, predicate, timeout=20):
        end = time.monotonic() + timeout
        result = None
        while time.monotonic() < end:
            result = self.status()
            if predicate(result):
                return result
            time.sleep(.25)
        self.fail("status timeout: " + json.dumps(result, indent=2))

    def tearDown(self):
        for client in reversed(self.clients):
            if client.poll() is None:
                client.communicate("\n", timeout=10)
            else:
                client.communicate()
        for filename in reversed(self.files):
            subprocess.run([sys.executable, str(TOOL), "down", str(filename), "--json"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        artifacts = os.environ.get("VDE_NET_TEST_ARTIFACTS")
        if artifacts:
            destination = Path(artifacts) / self.id().split(".")[-1]
            destination.mkdir(parents=True, exist_ok=True)
            for path in self.root.rglob("*.log"):
                shutil.copyfile(path, destination / ("-".join(path.relative_to(self.root).parts)))
        self.temporary.cleanup()

    def ep(self, command, name=None, node="a", expected=0, extra=()):
        argv = [sys.executable, str(TOOL), "ep", command, "--network",
                str(self.root / self.value["name"] / node / "network.json"), "--json", *extra]
        if name:
            argv += ["--name", name]
        result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def client(self, mac, node="a"):
        process = subprocess.Popen([CLIENT, str(self.root / self.value["name"] / node / "sw"), mac],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.clients.append(process)
        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
        self.assertEqual(process.stdout.readline().strip(), "READY")
        return process

    def test_ep_creation_is_concurrent_persistent_and_independent_of_network_config(self):
        initial = self.cli("up")
        with ThreadPoolExecutor(max_workers=8) as pool:
            records = list(pool.map(lambda i: self.ep("create", "ep%s" % i), range(20)))
        self.assertEqual(len({value["mac"] for value in records}), 20)
        repeated = self.ep("create", "ep0")
        self.assertEqual(repeated["mac"], records[0]["mac"])
        self.assertFalse(repeated["created"])
        self.ep("create", "ep0", extra=("--kind", "fpga"), expected=2)
        remote = self.ep("create", "ep0", node="b")
        self.assertNotEqual(remote["mac"][:11], repeated["mac"][:11])
        self.value["guests"]["three"] = {"node": "a", "mac": "52:54:00:77:00:13"}
        self.filename.write_text(json.dumps(self.value))
        after = self.cli("up")
        self.assertEqual(initial["nodes"]["a"]["manager"], after["nodes"]["a"]["manager"])
        self.assertEqual(initial["nodes"]["a"]["units"], after["nodes"]["a"]["units"])
        self.cli("down")
        self.assertEqual(self.ep("env", "ep0")["VIRTIO_NET_MAC"], repeated["mac"])
        self.ep("remove", "ep0")
        new = self.ep("create", "ep0")
        self.assertNotEqual(new["mac"], repeated["mac"])

    def test_ep_export_is_local_and_guest_script_is_shell_syntax(self):
        self.cli("up")
        self.ep("create", "fpga0", extra=("--kind", "fpga"))
        exported = self.ep("env", "fpga0")
        self.assertEqual(exported["VIRTIO_NET_ADDRESS_MODE"], "dhcp")
        self.assertEqual(exported["VIRTIO_NET_IPV4"], "")
        self.assertNotIn("my-virtio-devices=", exported["VIRTIO_NET_QEMU_MACHINE"])
        descriptor = self.root / self.value["name"] / "a/network.json"
        network = API["local_network"](str(descriptor))
        script = API["guest_dhcp_script"](network, "eth0")
        result = subprocess.run(["sh", "-n"], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.ep("env", "fpga0", extra=("--guest-script", "--interface", "bad;iface"), expected=2)
        self.ep("env", "fpga0", extra=("--guest-script", "--dns", "bad;dns"), expected=2)
        self.ep("env", "fpga0", extra=("--dns", "114.114.114.114"), expected=2)
        custom = self.ep("env", "fpga0", extra=("--guest-script", "--dns", "114.114.114.114"))["script"]
        self.assertIn("configured_dns=114.114.114.114", custom)
        with mock.patch("subprocess.run", side_effect=AssertionError("EP export must not call SSH or subprocesses")):
            API["ep_environment"](network, API["read_ep"](network, "fpga0"))
        text = descriptor.read_text()
        try:
            value = json.loads(text)
            value["host_id"] = "another-host"
            descriptor.write_text(json.dumps(value))
            self.ep("env", "fpga0", expected=2)
        finally:
            descriptor.write_text(text)

    @unittest.skipUnless(CLIENT, "set VDE_NET_TEST_CLIENT to the compiled real backend fixture")
    def test_ep_status_tracks_idle_connections_conflicts_and_deletion(self):
        self.cli("up")
        record = self.ep("create", "one")
        self.assertEqual(self.ep("status", "one", expected=1)["eps"][0]["state"], "offline")
        first = self.client(record["mac"])
        status = self.ep("status", "one")["eps"][0]
        self.assertEqual(status["state"], "connected")
        self.assertEqual(status["connections"][0]["pid"], first.pid)
        self.assertIsNone(status["ipv4"])
        self.ep("remove", "one", expected=2)
        second = self.client(record["mac"])
        self.assertEqual(self.ep("status", "one", expected=1)["eps"][0]["state"], "conflict")
        second.communicate("\n", timeout=5)
        first.communicate("\n", timeout=5)
        self.assertEqual(self.ep("status", "one", expected=1)["eps"][0]["state"], "offline")
        self.ep("remove", "one")

    @unittest.skipUnless(CLIENT, "set VDE_NET_TEST_CLIENT to the compiled real backend fixture")
    def test_unidentified_client_and_management_failure_do_not_report_offline(self):
        self.cli("up")
        self.ep("create", "one")
        old = self.client("-")
        result = self.ep("status", "one", expected=1)
        self.assertEqual(result["eps"][0]["state"], "unknown")
        self.assertEqual(len(result["unidentified_connections"]), 1)
        self.ep("remove", "one", expected=2)
        old.communicate("\n", timeout=5)
        (self.root / self.value["name"] / "a/management.sock").unlink()
        result = self.ep("status", "one", expected=1)
        self.assertEqual(result["eps"][0]["state"], "unknown")
        self.ep("remove", "one", expected=2)

    @unittest.skipUnless(CLIENT, "set VDE_NET_TEST_CLIENT to the compiled real backend fixture")
    def test_home_switch_restart_and_down_preserve_open_device_processes(self):
        initial = self.cli("up")
        record = self.ep("create", "one")
        first = self.client(record["mac"])
        switch = initial["nodes"]["a"]["units"]["switch"]["process"]
        os.kill(switch["pid"], signal.SIGKILL)
        self.wait(lambda s: s["nodes"]["a"].get("needs_device_reconnect") and
                  s["nodes"]["a"].get("infrastructure_ready"))
        self.assertIsNone(first.poll())
        self.assertEqual(self.ep("status", "one", expected=1)["eps"][0]["state"], "offline")
        first.communicate("\n", timeout=5)
        second = self.client(record["mac"])
        self.assertEqual(self.ep("status", "one")["eps"][0]["state"], "connected")
        self.cli("ack-reconnect", extra=("--node", "a"))
        self.wait(lambda s: s["ready"])
        self.cli("down")
        self.assertIsNone(second.poll())
        self.assertEqual(self.ep("status", "one", expected=1)["eps"][0]["state"], "network-down")
        second.communicate("\n", timeout=5)
        self.cli("down")
        self.assertFalse(list((self.root / self.value["name"] / "a").glob(".retired-switch-*")))

    def test_commands_are_read_only_and_bundle_is_reproducible(self):
        first = self.cli("commands")
        second = self.cli("commands")
        self.assertEqual(first["release"], second["release"])
        self.assertFalse((self.root / "install").exists())
        self.assertFalse((self.root / "testnet").exists())
        env = self.cli("env", extra=("--guest", "one"))
        self.assertEqual(env["VIRTIO_NET_MAC"], "52:54:00:77:00:11")
        self.assertEqual(env["VIRTIO_NET_GATEWAY"], "10.77.0.2")

    def test_up_is_idempotent_and_changed_live_config_is_rejected(self):
        initial = self.cli("up")
        repeated = self.cli("up")
        for name in initial["nodes"]:
            self.assertEqual(initial["nodes"][name]["manager"], repeated["nodes"][name]["manager"])
            for unit in initial["nodes"][name]["units"]:
                self.assertEqual(initial["nodes"][name]["units"][unit]["process"], repeated["nodes"][name]["units"][unit]["process"])
        changed = copy.deepcopy(self.value)
        changed["gateway"]["dns"] = "10.77.0.4"
        self.cli("up", self.save(changed, "-changed"), expected=2)
        self.assertTrue(self.status()["ready"])
        processes = [node["manager"] for node in initial["nodes"].values()]
        processes += [unit["process"] for node in initial["nodes"].values() for unit in node["units"].values()]
        self.cli("down")
        self.cli("down")
        self.assertFalse(any(API["alive"](record) for record in processes))

    def test_restarts_gateway_and_link_without_restarting_switch(self):
        initial = self.cli("up")
        switch = initial["nodes"]["a"]["units"]["switch"]["process"]
        for unit in ("gateway", "link-a--b"):
            previous = self.status()["nodes"]["a"]["units"][unit]["process"]
            os.kill(previous["pid"], signal.SIGKILL)
            result = self.wait(lambda s: s["ready"] and s["nodes"]["a"]["units"][unit]["process"] != previous)
            self.assertEqual(result["nodes"]["a"]["units"]["switch"]["process"], switch)

    def test_switch_restart_requires_explicit_backend_reconnect_ack(self):
        initial = self.cli("up")
        previous = initial["nodes"]["a"]["units"]["switch"]["process"]
        os.kill(previous["pid"], signal.SIGKILL)
        result = self.wait(lambda s: s["nodes"]["a"].get("needs_device_reconnect") and
                           all(u["ready"] for u in s["nodes"]["a"]["units"].values()))
        self.assertFalse(result["ready"])
        self.cli("ack-reconnect", extra=("--node", "a"))
        self.wait(lambda s: s["ready"])

    def test_recovers_after_supervisor_sigkill_and_preserves_other_node(self):
        initial = self.cli("up")
        os.kill(initial["nodes"]["a"]["manager"]["pid"], signal.SIGKILL)
        self.wait(lambda s: not s["nodes"]["a"].get("running"))
        result = self.cli("up", expected=1)
        self.assertNotEqual(result["nodes"]["a"]["manager"], initial["nodes"]["a"]["manager"])
        self.assertEqual(result["nodes"]["b"]["manager"], initial["nodes"]["b"]["manager"])
        self.assertTrue(result["nodes"]["a"]["needs_device_reconnect"])
        self.assertTrue(result["nodes"]["a"]["infrastructure_ready"])
        self.cli("ack-reconnect", extra=("--node", "a"))
        self.wait(lambda s: s["ready"])

    def test_startup_failure_rolls_back_real_switch(self):
        broken = self.root / "broken-runtime"
        shutil.copytree(RUNTIME, broken, symlinks=True)
        plug = broken / "bin/vde_plug"
        plug.unlink()
        plug.write_text("#!/bin/sh\nexit 23\n")
        plug.chmod(0o755)
        self.value["runtime"]["source"] = str(broken)
        self.value["ready_timeout"] = 3
        self.filename.write_text(json.dumps(self.value))
        self.cli("up", expected=2)
        status = self.status()
        self.assertTrue(all(not node.get("running") for node in status["nodes"].values()))
        self.assertFalse(any(API["alive"](unit.get("process")) for node in status["nodes"].values() for unit in node.get("units", {}).values()))

    def test_two_networks_have_independent_lifecycles(self):
        initial = self.cli("up")
        other = self.save(config(self.root, "othernet"))
        self.cli("up", other)
        self.cli("down", other)
        result = self.status()
        self.assertTrue(result["ready"])
        self.assertEqual(result["nodes"]["a"]["manager"], initial["nodes"]["a"]["manager"])


if __name__ == "__main__":
    unittest.main()
