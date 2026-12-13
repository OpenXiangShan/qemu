#!/usr/bin/env python3
"""Tests for correspondence and clock bounds, independent of implementation clocks."""

import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "analysis", Path(__file__).resolve().parents[1] / "tools/virtio-perf-analyze.py"
)
analysis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis)


class ClockTests(unittest.TestCase):
    @staticmethod
    def samples(count=100, slope=1.02, jump=False):
        rows = []
        for i in range(count):
            g1 = 10000000 + i * 1000000
            offset = 2000000000 + (1000000 if jump and i >= count // 2 else 0)
            # Forward and reverse delays deliberately have very different ranges.
            h2 = round(slope * g1 + offset + 10000 + i % 7 * 3000)
            h3 = h2 + 5000
            g4 = int(((h3 + 200 + i % 3 * 100 - offset) / slope + 999) // 1000 * 1000)
            rows.append(dict(g1=g1, h2=h2, h3=h3, g4=g4, trace_id=str(i)))
        return rows

    def test_asymmetric_delays_and_drift_contain_true_clock(self):
        rows = self.samples()
        model = analysis.fit_clock(rows)
        self.assertLessEqual(model["a_low"], 1.02)
        self.assertGreaterEqual(model["a_high"], 1.02)
        for row in rows:
            estimate, low, high = analysis.map_guest(model, row["g1"])
            true = 1.02 * row["g1"] + 2000000000
            self.assertLessEqual(low, true + 1)
            self.assertGreaterEqual(high, true - 1)
            self.assertLessEqual(low, estimate)
            self.assertLessEqual(estimate, high)

    def test_pause_splits_clock_domain(self):
        rows = self.samples(64, slope=1.0, jump=True)
        with self.assertRaises(ValueError):
            analysis.fit_clock(rows)
        models = analysis.clock_segments(rows, 1000)
        self.assertEqual(len(models), 2)

    def test_missing_and_wrong_direction_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "truncated.jsonl"
            path.write_text('{"format":"my-virtio-perf","version":1}\n')
            with self.assertRaisesRegex(ValueError, "missing"):
                analysis.read_host(path)

    def test_address_splits_cover_one_descriptor(self):
        segment = dict(addr=0x1000, len=4096, value=2)
        for offset in (0, 1024, 2048, 3072):
            e = dict(addr=0x1000 + offset, length=1024, kind=8)
            self.assertEqual(analysis.overlap_segments(e, [segment]), [0])
        with self.assertRaises(ValueError):
            analysis.overlap_segments(dict(addr=0x1000, length=4096, kind=7), [segment])
        with self.assertRaises(ValueError):
            analysis.overlap_segments(dict(addr=0x1800, length=4096, kind=8), [segment])

    def test_duplicate_address_needs_request_identity(self):
        guest = [
            dict(
                publish=dict(ring=4096, avail=0, head=0, queue=0),
                prepare=dict(addr=8, len=512, value=0),
                consume=dict(ts=40),
            )
        ]
        host = [
            dict(
                device=1,
                request=i,
                kind=2,
                ring=4096,
                avail=0,
                head=0,
                aux=8,
                length=512,
                value=0,
            )
            for i in (1, 2)
        ]
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            analysis.match_requests(guest, host)

    def test_avail_wrap_and_reset_keep_unique_requests(self):
        guest, host = [], []
        for i, (avail, generation) in enumerate(
            ((65535, 0), (0, 0), (1, 0), (0, 1)), 1
        ):
            guest.append(
                dict(
                    publish=dict(
                        ring=4096, avail=avail, head=0, queue=0, seq=i, ts=i * 100
                    ),
                    prepare=dict(addr=i * 8, len=512, value=0),
                    consume=dict(ts=i * 100 + 50),
                    complete=dict(value=0),
                )
            )
            base = dict(
                device=1,
                request=i,
                ring=4096,
                avail=avail,
                head=0,
                aux=i * 8,
                length=512,
                value=0,
                generation=generation,
                result=0,
            )
            host.extend(
                (
                    dict(base, kind=2),
                    dict(base, kind=3, start=i * 100 + 10),
                    dict(base, kind=10, start=i * 100 + 30, result=2),
                )
            )
        matched, outside = analysis.match_requests(guest, host)
        self.assertEqual(
            [r["avail_extended"] for r in matched], [65535, 65536, 65537, 0]
        )
        self.assertEqual(len({r["trace_id"] for r in matched}), 4)
        self.assertEqual(outside, 0)


class LinuxOperationTests(unittest.TestCase):
    @staticmethod
    def request(
        identity,
        begin_seq,
        publish_seq,
        consume_seq,
        complete_seq,
        consume_ts,
        complete_ts,
    ):
        base = dict(device=0, queue=0, token=0x1234)
        return dict(
            trace_id=identity,
            g4=consume_ts,
            guest=dict(
                begin=dict(base, seq=begin_seq, ts=begin_seq * 1000),
                prepare=dict(base, seq=begin_seq + 1, ts=(begin_seq + 1) * 1000),
                publish=dict(base, seq=publish_seq, ts=publish_seq * 1000),
                consume=dict(base, seq=consume_seq, ts=consume_ts),
                complete=dict(base, seq=complete_seq, ts=complete_ts),
            ),
        )

    @staticmethod
    def operation(seq, code, start, end, token=0x1234, length=0):
        return dict(
            device=0,
            queue=0,
            seq=seq,
            op=code,
            ts=start,
            end=end,
            token=token,
            addr=0x1000,
            len=length,
            detail=0,
        )

    def test_reused_token_and_post_free_end_span(self):
        # The token has already been reused by the time the first end span is
        # emitted. Its contained completion anchor still identifies request A.
        first = self.request("A", 1, 5, 7, 8, 7000, 8000)
        second = self.request("B", 10, 15, 17, 18, 17000, 18000)
        events = [
            self.operation(3, 1, 2000, 2000),
            self.operation(12, 1, 11000, 12000),
            self.operation(13, 17, 8000, 13000),
            self.operation(19, 17, 18000, 19000),
        ]
        records = analysis.attach_guest_operations([first, second], events, 1000)
        self.assertEqual(
            [e["trace_ids"] for e in records], [["A"], ["B"], ["A"], ["B"]]
        )
        self.assertEqual(records[0]["duration_ns"], 0)

    def test_shared_irq_and_publication_batch_are_not_duplicated(self):
        first = self.request("A", 1, 5, 10, 11, 10000, 11000)
        second = self.request("B", 2, 6, 12, 13, 12000, 13000)
        # Different outstanding requests must have different tokens.
        for stage in second["guest"].values():
            stage["token"] = 0x5678
        events = [
            self.operation(7, 10, 6000, 7000, token=0, length=2),
            self.operation(8, 11, 7000, 8000, token=0),
            self.operation(9, 13, 8500, 9000, token=0),
            self.operation(14, 12, 8000, 14000, token=0),
        ]
        records = analysis.attach_guest_operations([first, second], events, 1000)
        self.assertEqual(len(records), 4)
        self.assertTrue(all(e["trace_ids"] == ["A", "B"] for e in records))
        self.assertEqual(first["guest"]["operations"], [])
        self.assertEqual(second["guest"]["operations"], [])
        self.assertEqual(len(first["guest"]["shared_operations"]), 4)
        self.assertEqual(len({r["operation_id"] for r in records}), 4)

    def test_ambiguous_post_free_completion_fails(self):
        first = self.request("A", 1, 5, 7, 8, 7000, 8000)
        second = self.request("B", 10, 15, 17, 18, 17000, 18000)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            analysis.attach_guest_operations(
                [first, second], [self.operation(20, 17, 8000, 20000)], 1000
            )

    def test_parser_keeps_native_nanoseconds_and_completed_spans(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "linux.trace"
            path.write_text(
                "task [000] 1.234: virtio_perf_op: "
                "ts=1000 end=1000 device=0 queue=0 op=7 "
                "token=abcd addr=1000 len=4096 detail=2\n"
            )
            events, markers = analysis.read_guest(path)
            self.assertEqual(events[0]["token"], 0xABCD)
            self.assertEqual(events[0]["ts"], events[0]["end"])
            self.assertEqual(analysis.guest_requests(events), [])

    def test_backwards_span_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid Linux operation"):
            analysis.attach_guest_operations(
                [], [self.operation(1, 1, 2000, 1000)], 1000
            )


class FlowTests(unittest.TestCase):
    @staticmethod
    def model(error=0, rate=1):
        return dict(
            g0=0,
            h0=0,
            a=rate,
            a_low=rate,
            a_high=rate,
            b=0,
            b_low=-error,
            b_high=error,
        )

    @staticmethod
    def host(seq, kind, start, end, phase=3):
        return dict(
            seq=seq,
            device=1,
            kind=kind,
            start=start,
            end=end,
            addr=0x3002,
            length=2,
            result=2,
            phase=phase,
        )

    @staticmethod
    def guest(seq, name, start, end, shared=False):
        return dict(
            seq=seq,
            operation=name,
            ts=start,
            end=end,
            addr=0x1000,
            len=16,
            scope="queue_shared" if shared else "request",
        )

    def row(self, host=(), operations=(), shared=(), model=None):
        return dict(
            clock=model or self.model(),
            host=list(host),
            guest=dict(operations=list(operations), shared_operations=list(shared)),
        )

    def sample(self):
        return self.row(
            host=[
                self.host(8, 2, 20, 80),
                self.host(7, 10, 50, 75),
                self.host(6, 6, 52, 72),
                self.host(5, 8, 54, 70),
                self.host(4, 9, 30, 40),
            ],
            operations=[
                self.guest(2, "driver_prepare", 0, 10),
                self.guest(1, "setup_cmd", 1, 5),
                self.guest(3, "end_request", 90, 100),
            ],
        )

    def test_native_nested_spans_and_mixed_chronology(self):
        flow = analysis.build_flow(self.sample(), 0)
        nodes = {n["id"]: n for n in flow}
        self.assertEqual(nodes["lib:1:5"]["parent"], "lib:1:6")
        self.assertEqual(nodes["lib:1:6"]["parent"], "lib:1:7")
        self.assertEqual(nodes["lib:1:7"]["parent"], "lib:1:8")
        self.assertEqual(nodes["lib:1:5"]["depth"], 3)
        self.assertEqual(nodes["linux:1"]["parent"], "linux:2")
        self.assertEqual([n["start"] for n in flow], sorted(n["start"] for n in flow))
        self.assertEqual(flow[0]["side"], "linux")
        self.assertEqual(flow[-1]["side"], "linux")
        self.assertTrue(any(n["side"] == "libvirtio" for n in flow[1:-1]))

    def test_quantized_siblings_do_not_become_each_others_parent(self):
        row = self.row(
            operations=[
                self.guest(4, "add_sgs", 10, 10),
                self.guest(2, "map_segment", 10, 10),
                self.guest(3, "build_descriptor", 10, 10),
            ]
        )
        nodes = {n["name"]: n for n in analysis.build_flow(row, 0)}
        for name in ("map_segment", "build_descriptor"):
            self.assertEqual(nodes[name]["parent"], "linux:4")
            self.assertEqual(nodes[name]["duration"], 0)
        self.assertFalse(nodes["add_sgs"]["parent"])

    def test_partial_overlap_and_equal_unrelated_spans_are_not_nested(self):
        row = self.row(
            operations=[
                self.guest(1, "setup_cmd", 0, 10),
                self.guest(2, "prepare_sg", 5, 15),
            ]
        )
        self.assertTrue(all(not n["parent"] for n in analysis.build_flow(row, 0)))
        row = self.row(
            operations=[
                self.guest(1, "setup_cmd", 5, 5),
                self.guest(2, "prepare_sg", 5, 5),
            ]
        )
        self.assertTrue(all(not n["parent"] for n in analysis.build_flow(row, 0)))

    def test_equal_timestamps_do_not_extend_driver_prepare_past_its_wrapper(self):
        row = self.row(
            operations=[
                self.guest(1, "header_status_sg", 5, 5),
                self.guest(2, "driver_prepare", 5, 5),
            ]
        )
        self.assertTrue(all(not n["parent"] for n in analysis.build_flow(row, 0)))

    def test_cross_clock_containment_requires_all_bounds(self):
        row = self.row(
            host=[self.host(1, 2, 10, 90)],
            shared=[self.guest(2, "notify_transport", 0, 100, shared=True)],
            model=self.model(error=2),
        )
        nodes = {n["id"]: n for n in analysis.build_flow(row, 0)}
        self.assertEqual(nodes["lib:1:1"]["parent"], "linux:2")
        self.assertEqual(nodes["lib:1:1"]["relation"], "clock")
        row["clock"] = self.model(error=20)
        flow = analysis.build_flow(row, 0)
        self.assertTrue(all(not n["parent"] for n in flow))
        self.assertTrue(all(n["uncertain"] for n in flow))

    def test_drift_changes_position_but_preserves_native_duration(self):
        row = self.row(
            operations=[self.guest(1, "setup_cmd", 20, 40)],
            model=self.model(rate=1.25),
        )
        node = analysis.build_flow(row, 10)[0]
        self.assertEqual((node["start"], node["end"]), (15, 40))
        self.assertEqual(node["duration"], 20)
        self.assertEqual(node["native_start"], 20)

    def test_shared_context_keeps_identity_without_duplicate_rows(self):
        shared = self.host(10, 1, 0, 100)
        row = self.row(host=[self.host(8, 2, 20, 80), shared])
        flow = analysis.build_flow(row, 0, [shared])
        self.assertEqual(len(flow), 2)
        self.assertTrue(next(n for n in flow if n["id"] == "lib:1:10")["shared"])
        self.assertEqual(
            next(n for n in flow if n["id"] == "lib:1:8")["parent"], "lib:1:10"
        )

    def test_request_only_capture_retains_anchors_without_memory_events(self):
        row = self.row(
            host=[
                self.host(3, 2, 0, 100),
                self.host(1, 3, 10, 11),
                self.host(2, 10, 80, 90),
            ]
        )
        row["guest"]["publish"] = dict(seq=1, ts=-10)
        flow = analysis.build_flow(row, 0)
        anchor = next(n for n in flow if n["name"] == "consume")
        self.assertTrue(anchor["point"])
        self.assertIsNone(anchor["duration"])
        self.assertEqual(
            next(n for n in flow if n["name"] == "used_publish")["start"], 80
        )

    def test_html_payload_round_trip_and_script_escaping(self):
        request = dict(id="</script><script>unsafe</script>", flow=[])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timeline.html"
            analysis.write_html(path, [request])
            html = path.read_text()
        payload = re.search(r'id="data">(.*?)</script>', html, re.S)[1]
        self.assertNotIn("<", payload)
        self.assertEqual(json.loads(payload)["requests"], [request])

    @unittest.skipUnless(
        shutil.which("node"), "Node.js is needed for offline UI checks"
    )
    def test_offline_navigation_and_hierarchy_controls(self):
        row = self.sample()
        row["guest"]["begin"] = dict(seq=0, ts=0)
        contexts = [self.host(12, 1, -100, 200)]
        flow = analysis.build_flow(row, 0, contexts)
        requests = [
            dict(
                id=str(i),
                opcode=i,
                sector=i,
                bytes=512,
                flow=[[n[field] for field in analysis.FLOW_FIELDS] for n in flow],
            )
            for i in range(2)
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timeline.html"
            analysis.write_html(path, requests)
            subprocess.run(
                [
                    "node",
                    str(Path(__file__).with_name("test_virtio_perf_timeline.js")),
                    str(path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )


def check_c_traces(directory):
    roots = {}
    for name in ("mmio", "gbus"):
        header, events = analysis.read_host(Path(directory) / (name + ".jsonl"))
        requests = [e for e in events if e["kind"] == 2]
        assert len(requests) == 8
        assert [e["avail"] for e in requests] == [65534, 65535, 0, 1, 2, 3, 4, 5]
        assert len({e["request"] for e in requests}) == 8
        assert [e["result"] for e in requests] == [0, 0, 0, 0, 0, 0, 1, 0]
        assert any(e["kind"] == 7 and e["result"] < e["length"] for e in events)
        assert all(e["transport"] == (name == "gbus") for e in events)
        if name == "gbus":
            assert any(e["kind"] == 14 and e["addr"] == 0x200 for e in events)
            reads = [e for e in events if e["kind"] == 13]
            assert len(reads) == 18
            assert [(e["addr"], e["length"]) for e in reads] == [
                (0x8, 4), (0, 0x200)
            ] * 9
            assert all(e["result"] == 0 and e["end"] > e["start"] for e in reads)
        roots[name] = [
            tuple(
                e[k]
                for k in ("kind", "addr", "length", "result", "aux", "value", "phase")
            )
            for e in events
            if e["request"] and e["kind"] in (2, 3, 4, 7, 8, 9, 10, 11)
        ]
    assert (
        roots["mmio"] == roots["gbus"]
    ), "transport changed common request/memory semantics"
    with unittest.TestCase().assertRaisesRegex(ValueError, "dropped"):
        analysis.read_host(Path(directory) / "mmio-overflow.jsonl")


if __name__ == "__main__":
    import sys

    if len(sys.argv) == 2 and Path(sys.argv[1]).is_dir():
        check_c_traces(sys.argv[1])
        print("VIRTIO_PERF_TRACE_EQUIVALENCE_PASS")
    else:
        unittest.main()
