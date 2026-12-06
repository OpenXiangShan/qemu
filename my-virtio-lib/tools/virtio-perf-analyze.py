#!/usr/bin/env python3
"""Join Linux/virtio-lib operations and fit bounded, piecewise clock maps.

Only standard Python modules are required. Clock bounds assume an affine
relation within each reported segment, nonnegative message latency, and the
specified guest timestamp quantization. They do not assume symmetric latency.
"""

import argparse
import bisect
import collections
import csv
import json
import math
from pathlib import Path
import re
import statistics

KINDS = dict(
    enumerate(
        (
            "",
            "batch",
            "request",
            "consume",
            "metadata",
            "memory_read",
            "memory_write",
            "dma_read",
            "dma_write",
            "backend",
            "used_publish",
            "notify",
            "gbus_poll",
            "csr_read",
            "csr_write",
            "reset",
        )
    )
)
PHASES = dict(
    enumerate(("other", "descriptor", "avail", "used", "header", "payload", "status"))
)
GUEST_KINDS = {
    1: "prepare",
    2: "descriptor",
    3: "avail_publish",
    4: "used_observe",
    5: "complete",
    6: "queue",
    7: "reclaim",
    8: "driver_begin",
}
GUEST_OPS = dict(
    enumerate(
        (
            "",
            "setup_cmd",
            "prepare_sg",
            "start_request",
            "queue_lock_wait",
            "header_status_sg",
            "add_sgs",
            "map_segment",
            "build_descriptor",
            "publish_avail",
            "kick_prepare",
            "notify_transport",
            "vring_irq_callback",
            "completion_lock_wait",
            "detach_unmap",
            "free_sg_table",
            "cleanup_cmd",
            "end_request",
            "driver_prepare",
            "get_buf",
        )
    )
)
GUEST_SHARED_OPS = {10, 11, 12, 13}

FLOW_FIELDS = (
    "id",
    "side",
    "name",
    "start",
    "end",
    "duration",
    "low",
    "high",
    "end_low",
    "end_high",
    "address",
    "length",
    "phase",
    "shared",
    "point",
    "parent",
    "relation",
    "depth",
    "uncertain",
    "native_start",
    "result",
)

# Equal timestamps alone cannot distinguish nesting from adjacent operations
# below clock resolution. Only known wrappers, emitted after their children,
# may establish containment when both endpoints are equal.
FLOW_EQUAL_CHILDREN = {
    "driver_prepare": {
        "setup_cmd",
        "prepare_sg",
        "start_request",
    },
    "add_sgs": {"map_segment", "build_descriptor", "publish_avail"},
    "get_buf": {"detach_unmap"},
    "vring_irq_callback": {
        "completion_lock_wait",
        "get_buf",
        "detach_unmap",
        "free_sg_table",
        "cleanup_cmd",
        "end_request",
    },
    "gbus_poll": {"batch", "request"},
    "batch": {"request"},
    "request": {
        "consume",
        "metadata",
        "memory_read",
        "memory_write",
        "dma_read",
        "dma_write",
        "backend",
        "used_publish",
        "notify",
        "csr_read",
        "csr_write",
    },
    "used_publish": {"memory_write", "dma_write"},
    "memory_read": {"dma_read"},
    "memory_write": {"dma_write"},
    "notify": {"csr_read", "csr_write"},
}


def distribution(values):
    values = sorted(values)
    if not values:
        return {"count": 0}

    def percentile(p):
        return values[min(len(values) - 1, math.ceil(len(values) * p) - 1)]

    return dict(
        count=len(values),
        total=sum(values),
        mean=statistics.mean(values),
        minimum=values[0],
        p50=percentile(0.5),
        p95=percentile(0.95),
        p99=percentile(0.99),
        maximum=values[-1],
    )


def read_host(path):
    events, header, footer = [], None, None
    with Path(path).open() as stream:
        for line in stream:
            row = json.loads(line)
            if "format" in row:
                if header is not None or row.get("version") != 1:
                    raise ValueError("unsupported or repeated trace header")
                header = row
            elif "checkpoint" in row:
                footer = row
            else:
                if row["end"] < row["start"]:
                    raise ValueError("host clock moved backwards")
                events.append(row)
    if not header or not footer:
        raise ValueError("missing header/checkpoint: trace may be truncated")
    if footer["dropped"] or footer["events"] != len(events):
        raise ValueError("trace dropped events or has an incomplete final flush")
    if [e["seq"] for e in events] != list(range(1, len(events) + 1)):
        raise ValueError("host event sequence has gaps")
    return header, events


def read_guest(path):
    events, markers = [], []
    for line in Path(path).read_text().splitlines():
        if "VP_PHASE_" in line:
            markers.append(line.strip())
        if not re.search(r"virtio_perf(?:_segment|_op)?:", line):
            continue
        fields = dict(re.findall(r"(\w+)=([0-9a-fA-F]+)", line))
        row = {
            k: int(v, 16 if k in ("ring", "token", "addr") else 10)
            for k, v in fields.items()
        }
        row["seq"] = len(events) + 1
        events.append(row)
    if not events:
        raise ValueError("no Linux virtio_perf events")
    return events, markers


def guest_requests(events):
    active, by_head, complete = {}, {}, []
    epochs = collections.Counter()
    for event in events:
        if "op" in event:
            continue
        key = (event["device"], event["queue"], event["token"])
        kind = event["kind"]
        if kind == 6:
            epochs[event["device"], event["queue"]] += 1
        elif kind == 8:
            if key in active and "publish" in active[key]:
                raise ValueError("request token reused before completion")
            active[key] = {
                "begin": event,
                "segments": [],
                "epoch": epochs[event["device"], event["queue"]],
            }
        elif kind == 1:
            # A failed enqueue can prepare the same token again without publish.
            if key in active and "publish" in active[key]:
                raise ValueError("request token reused before completion")
            request = active.get(
                key, {"segments": [], "epoch": epochs[event["device"], event["queue"]]}
            )
            request["prepare"] = event
            active[key] = request
        elif kind in (2, 3):
            if key not in active:
                raise ValueError("descriptor/publication without request preparation")
            request = active[key]
            if kind == 2:
                request["segments"].append(event)
            else:
                request["publish"] = event
                by_head[event["ring"], event["head"], event["token"]] = request
        elif kind == 4:
            lookup = (event["ring"], event["head"], event["token"])
            if lookup not in by_head:
                raise ValueError("used entry has no matching publication")
            by_head.pop(lookup)["consume"] = event
        elif kind == 7:
            if key not in active:
                raise ValueError("reclaim has no prepared request")
            active[key]["reclaim"] = event
        elif kind == 5:
            if key not in active:
                raise ValueError("completion has no prepared request")
            request = active.pop(key)
            if "publish" not in request or "consume" not in request:
                raise ValueError("completion without publish/consume")
            request["complete"] = event
            complete.append(request)
    if any("publish" in r for r in active.values()) or by_head:
        raise ValueError("published Linux requests remain incomplete")
    return sorted(complete, key=lambda r: r["publish"]["seq"])


def attach_guest_operations(matches, guest, quantum):
    """Bind spans by token AND lifetime, preserving shared queue work once.

    end_request is emitted after the request can be freed. Its span contains
    VP_COMPLETE, allowing reuse to be checked without dereferencing the token.
    Shared IRQ work uses contained used observations; kick/notify use the
    publication batch. References never turn shared work into per-request sums.
    """
    by_token, by_queue = collections.defaultdict(list), collections.defaultdict(list)
    for match in matches:
        g = match["guest"]
        p = g["publish"]
        by_token[p["device"], p["queue"], p["token"]].append(match)
        by_queue[p["device"], p["queue"]].append(match)
        g["operations"], g["shared_operations"] = [], []
    token_starts = {
        k: [r["guest"].get("begin", r["guest"]["prepare"])["seq"] for r in rows]
        for k, rows in by_token.items()
    }
    publication_seqs = {
        k: [r["guest"]["publish"]["seq"] for r in rows] for k, rows in by_queue.items()
    }
    observations = {
        k: sorted(rows, key=lambda r: r["g4"]) for k, rows in by_queue.items()
    }
    observation_times = {k: [r["g4"] for r in rows] for k, rows in observations.items()}
    completion_times = {
        k: [r["guest"]["complete"]["ts"] for r in rows] for k, rows in by_token.items()
    }
    all_ops, shared, kicks = [], [], {}
    for event in guest:
        if "op" not in event:
            continue
        if event["end"] < event["ts"] or event["op"] not in GUEST_OPS:
            raise ValueError("invalid Linux operation duration/type")
        queue = (event["device"], event["queue"])
        token_key = (*queue, event["token"])
        candidates = []
        if event["token"]:
            rows = by_token.get(token_key, [])
            if event["op"] == 17:
                times = completion_times.get(token_key, [])
                left, right = bisect.bisect_left(
                    times, event["ts"]
                ), bisect.bisect_right(times, event["end"])
                candidates = [
                    r
                    for r in rows[left:right]
                    if r["guest"]["complete"]["seq"] < event["seq"]
                ]
            else:
                index = (
                    bisect.bisect_right(token_starts.get(token_key, []), event["seq"])
                    - 1
                )
                if (
                    index >= 0
                    and event["seq"] < rows[index]["guest"]["complete"]["seq"]
                ):
                    candidates = [rows[index]]
            if len(candidates) > 1:
                raise ValueError("ambiguous Linux operation after token reuse")
        else:
            rows = by_queue.get(queue, [])
            if event["op"] == 10:
                stop = bisect.bisect_left(publication_seqs.get(queue, []), event["seq"])
                candidates = (
                    rows[max(0, stop - event["len"]) : stop] if event["len"] else []
                )
                kicks[queue] = candidates
            elif event["op"] == 11:
                candidates = kicks.get(queue, [])
            elif event["op"] == 12:
                times = observation_times.get(queue, [])
                left, right = bisect.bisect_left(
                    times, event["ts"]
                ), bisect.bisect_right(times, event["end"])
                candidates = [
                    r
                    for r in observations.get(queue, [])[left:right]
                    if r["guest"]["consume"]["seq"] < event["seq"]
                ]
        record = dict(
            event,
            operation=GUEST_OPS[event["op"]],
            operation_id=f"linux:{event['seq']}",
            scope="request" if event["token"] else "queue_shared",
            trace_ids=[r["trace_id"] for r in candidates],
            duration_ns=event["end"] - event["ts"],
        )
        all_ops.append(record)
        if not event["token"]:
            shared.append(record)
        for row in candidates:
            row["guest"][
                "operations" if event["token"] else "shared_operations"
            ].append(record)
    # A completion lock wait precedes observations inside the same IRQ callback.
    irqs, batches = collections.defaultdict(list), collections.defaultdict(list)
    for record in shared:
        if record["op"] == 12:
            irqs[record["device"], record["queue"]].append(record)
        elif record["op"] == 10:
            batches[record["device"], record["queue"]].append(record)
    lookup = {r["trace_id"]: r for r in matches}
    irq_seqs = {k: [r["seq"] for r in rows] for k, rows in irqs.items()}
    batch_seqs = {k: [r["seq"] for r in rows] for k, rows in batches.items()}
    for record in shared:
        if record["op"] not in (4, 13):
            continue
        queue = (record["device"], record["queue"])
        if record["op"] == 4:
            index = bisect.bisect_right(batch_seqs.get(queue, []), record["seq"])
            following = batches[queue][index : index + 1]
            if following:
                record["trace_ids"] = following[0]["trace_ids"][:]
                for identity in record["trace_ids"]:
                    lookup[identity]["guest"]["shared_operations"].append(record)
            continue
        index = bisect.bisect_right(irq_seqs.get(queue, []), record["seq"])
        enclosing = irqs[queue][index : index + 1]
        enclosing = [
            irq
            for irq in enclosing
            if irq["ts"] <= record["ts"] and record["end"] <= irq["end"]
        ]
        if record["op"] == 13 and len(enclosing) == 1:
            record["trace_ids"] = enclosing[0]["trace_ids"][:]
            for identity in record["trace_ids"]:
                lookup[identity]["guest"]["shared_operations"].append(record)
    return all_ops


def match_requests(guest, host):
    groups = collections.defaultdict(list)
    for event in host:
        if event["request"]:
            groups[event["device"], event["request"]].append(event)
    candidates = collections.defaultdict(list)
    for identity, events in groups.items():
        finals = [e for e in events if e["kind"] == 2]
        if len(finals) != 1:
            raise ValueError("host request has no unique final span")
        final = finals[0]
        candidates[final["ring"], final["avail"], final["head"]].append(
            (identity, final, events)
        )
    used, last, matched, avail_sequences = set(), {}, [], {}
    for request in guest:
        pub, prep = request["publish"], request["prepare"]
        options = []
        for identity, final, events in candidates[
            pub["ring"], pub["avail"], pub["head"]
        ]:
            if identity in used or identity[1] <= last.get(
                (identity[0], pub["queue"]), 0
            ):
                continue
            if (final["aux"], final["length"], final["value"]) != (
                prep["addr"],
                prep["len"],
                prep["value"],
            ):
                continue
            options.append((identity, final, events))
        if len(options) != 1:
            raise ValueError(
                "ambiguous/missing host match for ring/head/avail="
                f"{pub['ring']:x}/{pub['head']}/{pub['avail']}: "
                f"{len(options)} candidates"
            )
        identity, final, events = options[0]
        consume = [e for e in events if e["kind"] == 3]
        publish = [e for e in events if e["kind"] == 10]
        if len(consume) != 1 or len(publish) != 1:
            raise ValueError(
                "request lacks unique host observe/used anchors (split queues required)"
            )
        if final["result"] or publish[0]["result"] != 2 or request["complete"]["value"]:
            raise ValueError("request or used publication failed")
        used.add(identity)
        sequence_key = (identity[0], final["generation"], pub["ring"], pub["queue"])
        previous = avail_sequences.get(sequence_key)
        extended = (
            pub["avail"]
            if previous is None
            else previous[1] + ((pub["avail"] - previous[0]) & 0xFFFF)
        )
        if previous is not None and extended <= previous[1]:
            raise ValueError("avail index was reused without a recorded reset")
        avail_sequences[sequence_key] = (pub["avail"], extended)
        last[identity[0], pub["queue"]] = identity[1]
        matched.append(
            dict(
                guest=request,
                host=events,
                final=final,
                trace_id=f"{identity[0]:x}:{final['generation']}:{identity[1]}",
                avail_extended=extended,
                g1=pub["ts"],
                h2=consume[0]["start"],
                h3=publish[0]["start"],
                g4=request["consume"]["ts"],
            )
        )
    return matched, len(groups) - len(used)


def minimize(function, low, high, rounds=65):
    """Convex scalar objective; no clock distribution assumptions."""
    ratio = (math.sqrt(5) - 1) / 2
    x1, x2 = high - ratio * (high - low), low + ratio * (high - low)
    y1, y2 = function(x1), function(x2)
    for _ in range(rounds):
        if y1 < y2:
            high, x2, y2 = x2, x1, y1
            x1 = high - ratio * (high - low)
            y1 = function(x1)
        else:
            low, x1, y1 = x1, x2, y2
            x2 = low + ratio * (high - low)
            y2 = function(x2)
    return (low + high) / 2


def fit_clock(samples, quantum=1000):
    """Bound H=aG+b using G1<=H2 and H3<=G4, including quantization.

    The exported slope/intercept rectangle is conservative: extrema need not
    belong to the same feasible model. This deliberately widens uncertainty.
    """
    if len(samples) < 2:
        raise ValueError("at least two clock samples are required")
    g0 = (min(s["g1"] for s in samples) + max(s["g4"] for s in samples)) // 2
    h0 = samples[len(samples) // 2]["h2"]
    points = [(s["g1"] - g0, s["h2"] - h0, s["h3"] - h0, s["g4"] - g0) for s in samples]
    dg = samples[-1]["g1"] - samples[0]["g1"]
    rate = (samples[-1]["h2"] - samples[0]["h2"]) / dg if dg > 0 else 1.0
    if rate <= 0:
        raise ValueError("nonmonotonic clock anchors")

    def lower(a):
        return max(h3 - a * g4 for _, _, h3, g4 in points) - a * quantum

    def upper(a):
        return min(h2 - a * g1 for g1, h2, _, _ in points) + a * quantum

    def gap(a):
        return lower(a) - upper(a)

    search_low, search_high = rate * 0.5, rate * 1.5
    optimum = minimize(gap, search_low, search_high)
    if gap(optimum) > 0.5:
        raise ValueError("no affine clock map satisfies all causal bounds")
    # Find the feasible slope interval; an unbounded search is rejected.
    if gap(search_low) <= 0 or gap(search_high) <= 0:
        raise ValueError("clock rate is insufficiently constrained")
    lo, hi = search_low, optimum
    for _ in range(55):
        mid = (lo + hi) / 2
        if gap(mid) > 0:
            lo = mid
        else:
            hi = mid
    a_low = hi
    lo, hi = optimum, search_high
    for _ in range(55):
        mid = (lo + hi) / 2
        if gap(mid) <= 0:
            lo = mid
        else:
            hi = mid
    a_high = lo
    a = 1.0 if a_low <= 1.0 <= a_high else (a_low + a_high) / 2
    b = (lower(a) + upper(a)) / 2
    b_low = lower(minimize(lower, a_low, a_high))
    b_high = upper(minimize(lambda x: -upper(x), a_low, a_high))
    return dict(
        g0=g0,
        h0=h0,
        a=a,
        b=b,
        a_low=a_low,
        a_high=a_high,
        b_low=b_low,
        b_high=b_high,
        samples=len(samples),
        quantum_ns=quantum,
        offset_interval_at_g0_ns=[b_low, b_high],
        assumption=(
            "affine clocks within segment; nonnegative latency; "
            "bounded timestamp quantization"
        ),
    )


def clock_segments(matches, quantum):
    result = []

    def solve(rows):
        try:
            model = fit_clock(rows, quantum)
        except ValueError:
            if len(rows) < 32:
                raise
            mid = len(rows) // 2
            solve(rows[:mid])
            solve(rows[mid:])
            return
        model["first_trace_id"], model["last_trace_id"] = (
            rows[0]["trace_id"],
            rows[-1]["trace_id"],
        )
        model["index"] = len(result)
        result.append(model)
        for row in rows:
            row["clock"] = model

    solve(matches)
    return result


def map_guest(model, timestamp):
    x = timestamp - model["g0"]
    endpoints = (model["a_low"] * x, model["a_high"] * x)
    return (
        model["h0"] + model["a"] * x + model["b"],
        model["h0"] + min(endpoints) + model["b_low"],
        model["h0"] + max(endpoints) + model["b_high"],
    )


def overlap_segments(event, segments):
    start, end = event["addr"], event["addr"] + event["length"]
    direction = 2 if event["kind"] == 8 else 0
    intervals, found = [], []
    for index, seg in enumerate(segments):
        left, right = max(start, seg["addr"]), min(end, seg["addr"] + seg["len"])
        if left < right:
            if seg["value"] & 2 != direction:
                raise ValueError("DMA direction disagrees with Linux descriptor")
            intervals.append((left, right))
            found.append(index)
    position = start
    for left, right in sorted(intervals):
        if left > position:
            break
        position = max(position, right)
    if position < end:
        raise ValueError("payload callback does not fit Linux DMA address intervals")
    return found


def write_csv(path, rows):
    with Path(path).open("w", newline="") as stream:
        if rows:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def flow_contains(parent, child):
    """Measured interval containment, not an inferred cross-device call stack."""
    if parent["point"]:
        return False
    if parent["side"] == child["side"]:
        if parent["_seq"] <= child["_seq"]:
            return False
        p = (parent["native_start"], parent["_native_end"])
        c = (child["native_start"], child["_native_end"])
        if p[0] <= c[0] and c[1] <= p[1]:
            return p != c or child["name"] in FLOW_EQUAL_CHILDREN.get(
                parent["name"], ()
            )
        return False
    return (
        parent["high"] <= child["low"]
        and child["end_high"] <= parent["end_low"]
        and (parent["high"] < child["low"] or child["end_high"] < parent["end_low"])
    )


def build_flow(row, origin, contexts=()):
    """Mix both clocks on one axis while retaining native elapsed times."""
    model, guest = row["clock"], row["guest"]
    nodes = []

    def add_guest(event, name, point=False, shared=False):
        native_end = event["ts"] if point else event["end"]
        start, low, high = map_guest(model, event["ts"])
        end, end_low, end_high = map_guest(model, native_end)
        nodes.append(
            dict(
                id=f"linux:{event['seq']}",
                side="linux",
                name=name,
                start=start - origin,
                end=end - origin,
                duration=None if point else native_end - event["ts"],
                low=low - origin,
                high=high - origin,
                end_low=end_low - origin,
                end_high=end_high - origin,
                address=event.get("addr"),
                length=event.get("len"),
                phase="",
                shared=shared,
                point=point,
                native_start=event["ts"],
                result=None,
                _native_end=native_end,
                _seq=event["seq"],
            )
        )

    for name in ("begin", "prepare", "publish", "consume", "reclaim", "complete"):
        if name in guest:
            add_guest(guest[name], name, point=True)
    for event in guest["operations"] + guest["shared_operations"]:
        add_guest(event, event["operation"], shared=event["scope"] == "queue_shared")
    seen = set()
    for event in row["host"] + list(contexts):
        identity = f"lib:{event['device']:x}:{event['seq']}"
        if identity in seen:
            continue
        seen.add(identity)
        point = event["kind"] in (3, 4)
        end = event["start"] if point else event["end"]
        nodes.append(
            dict(
                id=identity,
                side="libvirtio",
                name=KINDS[event["kind"]],
                start=event["start"] - origin,
                end=end - origin,
                duration=None if point else end - event["start"],
                low=event["start"] - origin,
                high=event["start"] - origin,
                end_low=end - origin,
                end_high=end - origin,
                address=event["addr"],
                length=event["length"],
                phase=PHASES[event["phase"]],
                shared=event["kind"] in (1, 12),
                point=point,
                native_start=event["start"],
                result=event["result"],
                _native_end=end,
                _seq=event["seq"],
            )
        )
    for node in nodes:
        parents = [p for p in nodes if p is not node and flow_contains(p, node)]
        parent = min(
            parents,
            key=lambda p: (
                p["end"] - p["start"],
                p["side"] != node["side"],
                -p["_seq"],
            ),
            default=None,
        )
        node["parent"] = parent["id"] if parent else ""
        node["relation"] = (
            ("local" if parent["side"] == node["side"] else "clock") if parent else ""
        )
        node["uncertain"] = any(
            other["side"] != node["side"]
            and max(node["low"], other["low"]) <= min(node["high"], other["high"])
            and (node["low"] < node["high"] or other["low"] < other["high"])
            for other in nodes
        )
    by_id = {node["id"]: node for node in nodes}

    def depth(node):
        if "depth" not in node:
            node["depth"] = depth(by_id[node["parent"]]) + 1 if node["parent"] else 0
        return node["depth"]

    for node in nodes:
        depth(node)
    return sorted(nodes, key=lambda n: (n["start"], -n["end"], n["side"], -n["_seq"]))


def analyze(host_path, guest_path, out, quantum=1000):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    header, host = read_host(host_path)
    guest, markers = read_guest(guest_path)
    matches, outside = match_requests(guest_requests(guest), host)
    if not matches:
        raise ValueError("no matched requests")
    models = clock_segments(matches, quantum)
    linux_ops = attach_guest_operations(matches, guest, quantum)
    if linux_ops:
        for row in matches:
            ops = row["guest"]["operations"]
            counts = collections.Counter(e["op"] for e in ops)
            if "begin" not in row["guest"] or any(
                counts[k] != 1 for k in (1, 2, 3, 5, 6, 9, 14, 15, 16, 17, 18, 19)
            ):
                raise ValueError(
                    "Linux operation capture lacks unique required request spans"
                )
            if counts[7] < 2 or counts[7] != counts[8]:
                raise ValueError("Linux mapping/descriptor span counts disagree")
    requests, descriptors, memory, timeline, chrome, widths = [], [], [], [], [], []
    batches = {(e["device"], e["parent"]): e for e in host if e["kind"] == 1}
    polls = collections.defaultdict(list)
    for event in host:
        if event["kind"] == 12:
            polls[event["device"]].append(event)
    for events in polls.values():
        events.sort(key=lambda e: e["start"])
    poll_starts = {
        device: [e["start"] for e in events] for device, events in polls.items()
    }
    memory_durations, backend_durations = [], []
    origin = min(e["start"] for e in host)
    for row in matches:
        g, events, final, model = row["guest"], row["host"], row["final"], row["clock"]
        trace_id = row["trace_id"]
        payload = [e for e in events if e["kind"] in (7, 8) and e["phase"] == 5]
        segments = g["segments"]
        if segments and sum(s["len"] for s in segments[1:-1]) != final["length"]:
            raise ValueError("Linux descriptor byte count differs from request")
        if payload and sum(e["length"] for e in payload) != final["length"]:
            raise ValueError("host payload byte count differs from request")
        if segments and linux_ops:
            for code in (7, 8):
                indirect_flag = 16 if code == 7 else 4
                spans = [
                    e
                    for e in g["operations"]
                    if e["op"] == code and not e["detail"] & indirect_flag
                ]
                if len(spans) != len(segments):
                    raise ValueError("Linux operation/descriptor counts disagree")
                for index, (span, segment) in enumerate(zip(spans, segments)):
                    if (span["addr"], span["len"], span["detail"] & 2) != (
                        segment["addr"],
                        segment["len"],
                        segment["value"] & 2,
                    ):
                        raise ValueError(
                            "Linux operation/descriptor address, "
                            "size or direction disagrees"
                        )
                    span["descriptor_index"] = index
        backend = [e for e in events if e["kind"] == 9]
        dma = [e for e in events if e["kind"] in (7, 8)]
        notification = [e for e in events if e["kind"] == 11]
        for e in dma:
            if e["result"] != e["length"]:
                raise ValueError("short/failed DMA in successful request")
        stage_times = {
            name: g[name]["ts"]
            for name in ("prepare", "publish", "consume", "reclaim", "complete")
        }
        if "begin" in g:
            stage_times["driver_begin"] = g["begin"]["ts"]
        end_ops = [e for e in g["operations"] if e["op"] == 17]
        if end_ops:
            stage_times["end_return"] = end_ops[0]["end"]
        mapped = {
            name: map_guest(model, timestamp) for name, timestamp in stage_times.items()
        }
        for est, low, high in mapped.values():
            widths.append(high - low)
        dma_ns = sum(e["end"] - e["start"] for e in dma)
        backend_ns = sum(e["end"] - e["start"] for e in backend)
        notify_ns = sum(e["end"] - e["start"] for e in notification)
        requests.append(
            dict(
                trace_id=trace_id,
                ring=final["ring"],
                generation=final["generation"],
                avail=final["avail"],
                avail_extended=row["avail_extended"],
                head=final["head"],
                opcode=final["value"],
                sector=final["aux"],
                bytes=final["length"],
                guest_prepare_to_complete_ns=g["complete"]["ts"] - g["prepare"]["ts"],
                guest_enqueue_to_pre_end_ns=g["complete"]["ts"] - g["prepare"]["ts"],
                guest_driver_begin_to_enqueue_ns=(
                    g["prepare"]["ts"] - g["begin"]["ts"] if "begin" in g else ""
                ),
                guest_enqueue_to_publish_ns=g["publish"]["ts"] - g["prepare"]["ts"],
                guest_publish_to_observe_ns=row["g4"] - row["g1"],
                guest_observe_to_reclaim_ns=g["reclaim"]["ts"] - g["consume"]["ts"],
                guest_reclaim_to_pre_end_ns=g["complete"]["ts"] - g["reclaim"]["ts"],
                guest_pre_end_to_end_return_ns=(
                    stage_times["end_return"] - g["complete"]["ts"] if end_ops else ""
                ),
                guest_driver_window_ns=(
                    stage_times["end_return"] - stage_times["driver_begin"]
                    if end_ops
                    else ""
                ),
                host_service_ns=final["end"] - final["start"],
                dma_calls=len(dma),
                dma_ns=dma_ns,
                backend_ns=backend_ns,
                notify_ns=notify_ns,
                other_ns=final["end"]
                - final["start"]
                - dma_ns
                - backend_ns
                - notify_ns,
                dispatch_low_ns=max(0, row["h2"] - mapped["publish"][2]),
                dispatch_high_ns=max(0, row["h2"] - mapped["publish"][1]),
                completion_low_ns=max(0, mapped["consume"][1] - row["h3"]),
                completion_high_ns=max(0, mapped["consume"][2] - row["h3"]),
                clock_segment=model["index"],
            )
        )
        for code, name in GUEST_OPS.items():
            if code and code not in GUEST_SHARED_OPS:
                spans = [e for e in g["operations"] if e["op"] == code]
                requests[-1]["guest_" + name + "_ns"] = (
                    sum(e["duration_ns"] for e in spans) if spans else ""
                )
        if requests[-1]["other_ns"] < 0:
            raise ValueError("nested time was double-counted")
        for index, seg in enumerate(segments):
            descriptors.append(
                dict(
                    trace_id=trace_id,
                    index=index,
                    addr=seg["addr"],
                    length=seg["len"],
                    flags=seg["value"],
                    snapshot_ns=seg["ts"],
                    reclaim_ns=g["reclaim"]["ts"],
                    snapshot_to_reclaim_ns=g["reclaim"]["ts"] - seg["ts"],
                    ownership_ns=g["reclaim"]["ts"] - seg["ts"],
                    role=(
                        "header"
                        if index == 0
                        else "status" if index == len(segments) - 1 else "payload"
                    ),
                )
            )
        for e in dma:
            matched_segments = (
                overlap_segments(e, segments)
                if segments and e["phase"] in (4, 5, 6)
                else []
            )
            memory.append(
                dict(
                    trace_id=trace_id,
                    seq=e["seq"],
                    direction="read" if e["kind"] == 7 else "write",
                    phase=PHASES[e["phase"]],
                    logical_addr=e["addr"],
                    physical_addr=e["physical"],
                    length=e["length"],
                    result=e["result"],
                    start_ns=e["start"],
                    end_ns=e["end"],
                    duration_ns=e["end"] - e["start"],
                    descriptors=";".join(map(str, matched_segments)),
                )
            )
            memory_durations.append(e["end"] - e["start"])
        backend_durations.extend(e["end"] - e["start"] for e in backend)
        compact = dict(
            id=trace_id,
            sector=final["aux"],
            bytes=final["length"],
            opcode=final["value"],
        )
        for name, (est, low, high) in mapped.items():
            chrome.append(
                dict(
                    name="Linux " + name,
                    cat="linux",
                    ph="i",
                    s="t",
                    pid=1,
                    tid=1,
                    ts=(est - origin) / 1000,
                    args=dict(
                        trace_id=trace_id,
                        uncertainty_low_ns=low - origin,
                        uncertainty_high_ns=high - origin,
                        local_ns=stage_times[name],
                    ),
                )
            )
        for e in events:
            if e["kind"] in (2, 7, 8, 9, 11):
                chrome.append(
                    dict(
                        name=KINDS[e["kind"]] + ":" + PHASES[e["phase"]],
                        cat="libvirtio",
                        ph="X",
                        pid=2,
                        tid=1 if e["kind"] == 2 else 2,
                        ts=(e["start"] - origin) / 1000,
                        dur=(e["end"] - e["start"]) / 1000,
                        args=dict(
                            trace_id=trace_id,
                            address=hex(e["addr"]),
                            bytes=e["length"],
                            result=e["result"],
                        ),
                    )
                )
        contexts = []
        batch = batches.get((final["device"], final["parent"]))
        if batch:
            contexts.append(batch)
        poll_index = (
            bisect.bisect_right(poll_starts.get(final["device"], []), final["start"])
            - 1
        )
        if poll_index >= 0:
            poll = polls[final["device"]][poll_index]
            if final["end"] <= poll["end"]:
                contexts.append(poll)
        compact["flow"] = [
            [node[field] for field in FLOW_FIELDS]
            for node in build_flow(row, origin, contexts)
        ]
        timeline.append(compact)
    # Preserve all callbacks, including queue probes and trace-export I/O.
    # Only request-bound callbacks are included in memory.csv and request sums.
    host_ids = {
        (r["final"]["device"], r["final"]["request"]): r["trace_id"] for r in matches
    }
    first = min(r["final"]["start"] for r in matches)
    last = max(r["final"]["end"] for r in matches)
    all_memory, logical_memory, transport, probes = [], [], [], []
    for e in host:
        if e["kind"] not in (1, 5, 6, 7, 8, 12, 13, 14):
            continue
        record = dict(
            trace_id=host_ids.get((e["device"], e["request"]), ""),
            seq=e["seq"],
            request=e["request"],
            kind=KINDS[e["kind"]],
            phase=PHASES[e["phase"]],
            logical_addr=e["addr"],
            physical_addr=e["physical"],
            length=e["length"],
            result=e["result"],
            start_ns=e["start"],
            end_ns=e["end"],
            duration_ns=e["end"] - e["start"],
            between_matched_requests=int(first <= e["start"] <= last),
        )
        if e["kind"] in (7, 8):
            all_memory.append(record)
            if not e["request"] and first <= e["start"] <= last:
                probes.append(record)
        elif e["kind"] in (5, 6):
            logical_memory.append(record)
        else:
            transport.append(record)
    write_csv(out / "all-memory.csv", all_memory)
    write_csv(out / "logical-memory.csv", logical_memory)
    write_csv(out / "transport.csv", transport)
    write_csv(out / "requests.csv", requests)
    write_csv(out / "descriptors.csv", descriptors)
    write_csv(out / "memory.csv", memory)
    linux_records = []
    identities = {r["trace_id"]: r for r in matches}
    for e in linux_ops:
        record = dict(
            operation_id=e["operation_id"],
            operation=e["operation"],
            scope=e["scope"],
            trace_ids=";".join(e["trace_ids"]),
            device=e["device"],
            queue=e["queue"],
            token=e["token"],
            start_ns=e["ts"],
            end_ns=e["end"],
            duration_ns=e["duration_ns"],
            duration_low_ns=max(0, e["duration_ns"] - 2 * quantum),
            duration_high_ns=e["duration_ns"] + 2 * quantum,
            zero_at_clock_resolution=int(e["duration_ns"] == 0),
            addr=e["addr"],
            length=e["len"],
            detail=e["detail"],
            descriptor_index=e.get("descriptor_index", ""),
            clock_segment="",
            mapped_start_ns="",
            mapped_end_ns="",
            start_low_ns="",
            start_high_ns="",
            end_low_ns="",
            end_high_ns="",
        )
        if e["trace_ids"]:
            model = identities[e["trace_ids"][0]]["clock"]
            record["clock_segment"] = model["index"]
            (
                record["mapped_start_ns"],
                record["start_low_ns"],
                record["start_high_ns"],
            ) = map_guest(model, e["ts"])
            record["mapped_end_ns"], record["end_low_ns"], record["end_high_ns"] = (
                map_guest(model, e["end"])
            )
            chrome.append(
                dict(
                    name="Linux " + e["operation"],
                    cat=e["scope"],
                    ph="X",
                    pid=1,
                    tid=2 if e["scope"] == "queue_shared" else 1,
                    ts=(record["mapped_start_ns"] - origin) / 1000,
                    dur=(record["mapped_end_ns"] - record["mapped_start_ns"]) / 1000,
                    args=record,
                )
            )
        linux_records.append(record)
    write_csv(out / "linux-operations.csv", linux_records)
    write_csv(
        out / "linux-shared-operations.csv",
        [e for e in linux_records if e["scope"] == "queue_shared"],
    )
    (out / "clock-models.json").write_text(json.dumps(models, indent=2) + "\n")
    (out / "trace.json").write_text(
        json.dumps(
            dict(traceEvents=chrome, displayTimeUnit="ns"), separators=(",", ":")
        )
    )
    stats = dict(
        matched_requests=len(matches),
        opcode_counts=dict(collections.Counter(str(r["opcode"]) for r in requests)),
        callback_phase_ns={
            name: distribution([e["duration_ns"] for e in memory if e["phase"] == name])
            for name in PHASES.values()
        },
        unowned_queue_callback_ns=distribution([e["duration_ns"] for e in probes]),
        host_requests_outside_guest_capture=outside,
        library_header=header,
        guest_markers=markers,
        clock_segments=len(models),
        clock_uncertainty_width_ns=distribution(widths),
        memory_duration_ns=distribution(memory_durations),
        backend_duration_ns=distribution(backend_durations),
        linux_operation_ns={
            name: dict(
                distribution(
                    [e["duration_ns"] for e in linux_ops if e["operation"] == name]
                ),
                zero_at_clock_resolution=sum(
                    e["duration_ns"] == 0 for e in linux_ops if e["operation"] == name
                ),
            )
            for name in GUEST_OPS.values()
            if name
        },
        linux_operation_events=len(linux_ops),
        linux_unmatched_request_operation_events=sum(
            bool(e["token"]) and not e["trace_ids"] for e in linux_ops
        ),
        linux_timing_semantics=(
            "native elapsed wall time, including interruptions; "
            "spans are nested and shared, never sum all rows; "
            "zero durations are below clock resolution"
        ),
        legacy_guest_prepare_to_complete_ns=(
            "alias of guest_enqueue_to_pre_end_ns: "
            "after command/SG preparation, before blk_mq_end_request"
        ),
        guest_request_ns=distribution(
            [r["guest_prepare_to_complete_ns"] for r in requests]
        ),
        host_service_ns=distribution([r["host_service_ns"] for r in requests]),
        successful_payload_bytes=sum(
            r["bytes"] for r in requests if r["opcode"] in (0, 1)
        ),
        min_dma_bytes=min((e["length"] for e in memory), default=None),
        observed_dma_sizes=sorted(set(e["length"] for e in memory)),
        validation=(
            "complete joins, causal clock feasibility, directions, "
            "byte totals and no dropped host events"
        ),
        time_order=(
            "protocol causal edges are definite; "
            "unrelated overlapping uncertainty intervals are unordered"
        ),
    )
    (out / "summary.json").write_text(json.dumps(stats, indent=2) + "\n")
    write_html(out / "timeline.html", timeline)
    return stats


def write_html(path, requests):
    page = """<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Linux → libvirtio request flow</title>
<style>
body {
    margin: 24px;
    color: #172536;
    background: #f6f8fb;
    font: 14px system-ui, sans-serif;
}

h1 {
    margin-bottom: 8px;
    font-size: 24px;
}

button, input {
    padding: 7px 10px;
    border: 1px solid #c5ceda;
    border-radius: 5px;
    background: white;
    color: inherit;
    font: inherit;
}

button {
    cursor: pointer;
}

button:disabled {
    cursor: default;
    opacity: .45;
}

button:focus-visible, input:focus-visible {
    outline: 2px solid #235db0;
    outline-offset: 2px;
}

#pick {
    width: 300px;
}

.controls, .legend, #summary {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    margin: 14px 0;
}

.note, .detail, #range {
    color: #586779;
    line-height: 1.65;
}

.legend span, #summary span {
    padding: 5px 10px;
    border-radius: 5px;
    background: white;
    border: 1px solid #dce3eb;
}

.linux {
    --ink: #235db0;
}

.libvirtio {
    --ink: #087957;
}

.backend {
    --ink: #b56c0d;
}

.legend .linux, .legend .libvirtio, .legend .backend, .side {
    color: var(--ink);
}

.legend .shared, .shared-tag {
    color: #794499;
}

.table-wrap {
    overflow: auto;
    max-height: 76vh;
    border: 1px solid #d5dde7;
    border-radius: 7px;
    background: white;
}

table {
    border-collapse: separate;
    border-spacing: 0;
    width: 100%;
    min-width: 1180px;
    font-size: 13px;
}

thead {
    position: sticky;
    top: 0;
    z-index: 2;
    background: #eaf0f6;
}

th, td {
    text-align: left;
    padding: 8px 10px;
    border-bottom: 1px solid #e7ebf1;
    vertical-align: middle;
}

th:first-child {
    width: 350px;
}

th:nth-child(2) {
    width: 90px;
}

th:nth-child(3), th:nth-child(4) {
    width: 105px;
}

th:last-child {
    min-width: 400px;
}

tbody tr:hover {
    background: #f1f5fa;
}

.operation {
    border-left: 3px solid var(--ink);
}

.name {
    display: flex;
    align-items: center;
    gap: 5px;
    overflow-wrap: anywhere;
}

.toggle, .leaf {
    display: inline-block;
    width: 22px;
    min-width: 22px;
    text-align: center;
}

.toggle {
    border: 0;
    padding: 1px;
    color: var(--ink);
    background: transparent;
}

.detail {
    margin-left: 27px;
    font-size: 11px;
}

.tag {
    display: inline-block;
    margin-left: 5px;
    padding: 1px 4px;
    border-radius: 3px;
    background: #edf1f6;
    font-size: 10px;
}

.uncertain {
    color: #8b5b0f;
    background: #fff1d7;
}

.number {
    font-variant-numeric: tabular-nums;
}

.bar svg, #axis {
    display: block;
    width: 100%;
    height: 27px;
    overflow: hidden;
}
</style>
<h1>Linux → libvirtio → Linux 请求流程</h1>
<p class="note">
    两侧操作按对齐后的开始时间估计值混排，横条共用时间轴，耗时保留各侧原始时钟值。
    缩进表示采集区间包含；跨侧缩进仅在映射上下界仍保证包含时出现，不代表已证明调用关系。
    阴影表示 Linux 时钟映射范围；起点范围重叠时，行号不能确定跨侧先后。
    父层包含子层与记录开销，共享事件可能服务多笔请求，不能把所有行相加。
</p>
<div class="controls">
    <button id="prev">上一笔</button>
    <input id="pick" list="ids" aria-label="请求 ID">
    <button id="next">下一笔</button>
    <datalist id="ids"></datalist>
</div>
<p id="info"></p>
<div id="summary"></div>
<div class="controls">
    <button id="expand">全部展开</button>
    <button id="collapse">仅看顶层</button>
    <label><input type="checkbox" id="anchors" checked>显示协议锚点</label>
    <label><input type="checkbox" id="fullrange">显示共享事件的完整时间范围</label>
</div>
<div class="legend">
    <span class="linux">● Linux</span>
    <span class="libvirtio">● libvirtio</span>
    <span class="backend">● 存储后端</span>
    <span class="shared">共享引用：同一事件 ID 可出现在多笔请求中</span>
</div>
<p id="range" class="note"></p>
<div class="table-wrap" id="viewport" tabindex="0">
    <table aria-label="Linux 和 libvirtio 合并耗时瀑布表">
        <thead>
            <tr>
                <th>操作 / 包含层级</th>
                <th>来源 / 范围</th>
                <th>本侧耗时 ns</th>
                <th>对齐起点 µs</th>
                <th>公共时间轴 µs<svg id="axis" viewBox="0 0 600 27"></svg></th>
            </tr>
        </thead>
        <tbody id="flowrows"></tbody>
    </table>
</div>
<script type="application/json" id="data">__TRACE_DATA__</script>
<script>
const payload = JSON.parse(document.getElementById('data').textContent),
    data = payload.requests,
    pick = document.getElementById('pick'),
    collapsed = new Set(),
    number = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 3}),
    labels = {
        begin: '驱动入口', prepare: '入队前', publish: '发布 avail 前',
        reclaim: '描述符回收后', complete: 'end_request 调用前',
        driver_prepare: '驱动准备', setup_cmd: '构建命令', prepare_sg: '准备 SG',
        start_request: '启动请求', queue_lock_wait: '等待队列锁',
        header_status_sg: '组装头部和状态 SG', add_sgs: '提交 SG',
        map_segment: '映射地址', build_descriptor: '构建描述符',
        publish_avail: '发布 avail', kick_prepare: '通知判定',
        notify_transport: '通知设备', vring_irq_callback: '中断检查和驱动回调',
        completion_lock_wait: '等待完成锁', get_buf: '取回完成请求',
        detach_unmap: '回收描述符和解除映射', free_sg_table: '释放 SG',
        cleanup_cmd: '清理命令', end_request: '结束块请求',
        request: '处理请求', batch: '请求批次', gbus_poll: 'GBUS 轮询',
        metadata: '请求元数据', memory_read: '逻辑内存读', memory_write: '逻辑内存写',
        dma_read: '平台读回调', dma_write: '平台写回调', backend: '存储后端',
        used_publish: '发布 used，起点为发布前锚点', notify: '通知 Linux',
        csr_read: '读取 CSR', csr_write: '写入 CSR'
    };
let index = 0,
    current = [];

function escape(value) {
    const chars = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'};
    return String(value).replace(/[&<>"']/g, c => chars[c]);
}

document.getElementById('ids').innerHTML = data.map(
    r => `<option value="${escape(r.id)}">`
).join('');

function show() {
    if (!data.length) {
        document.getElementById('info').textContent = '没有可展示的请求。';
        document.getElementById('prev').disabled = true;
        document.getElementById('next').disabled = true;
        return;
    }
    const r = data[index];
    current = r.flow.map(values => Object.fromEntries(
        payload.fields.map((name, i) => [name, values[i]])
    ));
    const byId = new Map(current.map(node => [node.id, node])),
        children = new Set(current.map(node => node.parent).filter(Boolean)),
        full = document.getElementById('fullrange').checked,
        focused = full ? current : current.filter(node => !node.shared),
        bounds = focused.length ? focused : current;
    let low = Math.min(...bounds.map(node => node.low)),
        high = Math.max(...bounds.map(node => node.end_high));
    if (high <= low) {
        high = low + 1;
    }
    const width = high - low,
        x = time => Math.max(0, Math.min(600, (time - low) / width * 600)),
        service = current.find(node => node.side === 'libvirtio' && node.name === 'request'),
        begin = current.find(node => node.side === 'linux' && node.name === 'begin'),
        finish = current.find(node => node.side === 'linux' && node.name === 'end_request');
    pick.value = r.id;
    document.getElementById('prev').disabled = index === 0;
    document.getElementById('next').disabled = index === data.length - 1;
    document.getElementById('info').textContent =
        `请求 ${index + 1}/${data.length} · ${r.id} · ` +
        `${r.opcode === 0 ? '块读' : r.opcode === 1 ? '块写' : '控制'} · ` +
        `sector ${r.sector} · ${r.bytes} bytes`;
    document.getElementById('summary').innerHTML =
        (begin && finish ? `<span>Linux 驱动窗口 ${number.format(
            finish.native_start + finish.duration - begin.native_start
        )} ns</span>` : '') +
        (service ? `<span>libvirtio 请求 ${number.format(service.duration)} ns</span>` : '') +
        `<span>${current.filter(node => !node.point).length} 个操作区间</span>`;
    document.getElementById('range').textContent =
        `公共横轴 0—${number.format(width / 1000)} µs；` +
        '悬停查看事件 ID、原始时间和映射范围。共享区间超出窗口的部分以箭头表示。';
    document.getElementById('axis').innerHTML = [0, .25, .5, .75, 1].map(f =>
        `<text x="${f * 600}" y="19" font-size="11" ` +
        `text-anchor="${f === 0 ? 'start' : f === 1 ? 'end' : 'middle'}">` +
        `${number.format(f * width / 1000)}</text>`
    ).join('');

    function hidden(node) {
        let parent = node.parent;
        while (parent) {
            if (collapsed.has(parent)) {
                return true;
            }
            parent = byId.get(parent).parent;
        }
        return node.point && !document.getElementById('anchors').checked;
    }

    document.getElementById('flowrows').innerHTML = current.filter(node => !hidden(node)).map(node => {
        const ink = node.name === 'backend' ? '#b56c0d' :
                node.side === 'linux' ? '#235db0' : '#087957',
            label = node.name === 'consume' ?
                (node.side === 'linux' ? 'Linux 观察到 used' : '库观察到 avail') : labels[node.name],
            relation = node.relation === 'clock' ? '跨侧映射范围保证包含' :
                node.relation === 'local' ? '同侧原始区间包含' : '顶层区间',
            title = `${node.id}\\n${relation}${node.parent ? ': ' + node.parent : ''}\\n` +
                `本侧时间 ${node.native_start}—${node.native_start + (node.duration || 0)} ns\\n` +
                `对齐起点范围 [${node.low - low}, ${node.high - low}] ns\\n` +
                `对齐终点范围 [${node.end_low - low}, ${node.end_high - low}] ns` +
                (node.result === null ? '' : `\\nresult ${node.result}`),
            details = [
                label,
                /memory|dma|backend|used_publish/.test(node.name) ? node.phase : ''
            ].filter(Boolean),
            toggle = children.has(node.id) ?
                `<button class="toggle" data-toggle="${escape(node.id)}" ` +
                `aria-expanded="${!collapsed.has(node.id)}" ` +
                `aria-label="${collapsed.has(node.id) ? '展开' : '收起'} ${escape(node.name)}">` +
                `${collapsed.has(node.id) ? '▸' : '▾'}</button>` : '<span class="leaf">·</span>';
        if (node.address !== null && node.length > 0 &&
                /memory|dma|used_publish|csr|map_segment|build_descriptor/.test(node.name)) {
            details.push(`0x${node.address.toString(16)} / ${node.length} B`);
        }
        const bar = node.point ?
            `<path d="M${x(node.start)},7 l5,6 -5,6 -5,-6 Z" fill="${ink}"/>` :
            `<rect x="${x(node.start)}" y="7" width="${Math.max(.8, x(node.end) - x(node.start))}" ` +
            `height="12" rx="2" fill="${ink}"/>`,
            shade = node.side === 'linux' ?
                `<rect x="${x(node.low)}" y="3" width="${Math.max(1, x(node.end_high) - x(node.low))}" ` +
                `height="20" fill="${ink}" opacity=".15"/>` : '',
            arrows = (node.start < low ? `<text x="2" y="17" fill="${ink}">←</text>` : '') +
                (node.end > high ? `<text x="584" y="17" fill="${ink}">→</text>` : '');
        return `<tr class="${node.side} ${node.name === 'backend' ? 'backend' : ''}" ` +
            `data-id="${escape(node.id)}" data-parent="${escape(node.parent)}" ` +
            `data-depth="${node.depth}" data-side="${node.side}">` +
            `<td class="operation" title="${escape(title)}"><div style="padding-left:${node.depth * 16}px">` +
            `<div class="name">${toggle}<strong>${escape(node.name)}</strong>` +
            (node.relation === 'clock' ? '<span class="tag">跨侧包含</span>' : '') +
            (node.uncertain ? '<span class="tag uncertain">起点范围重叠</span>' : '') +
            `</div><div class="detail">${escape(details.join(' · '))}</div></div></td>` +
            `<td><span class="side">${node.side === 'linux' ? 'Linux' : 'libvirtio'}</span>` +
            `<br><small class="${node.shared ? 'shared-tag' : 'note'}">` +
            `${node.shared ? '共享引用' : '本请求'}</small></td>` +
            `<td class="number">${node.point ? '锚点' : number.format(node.duration)}` +
            `${!node.point && node.side === 'linux' && node.duration === 0 ?
                '<br><small class="note">低于分辨率</small>' : ''}</td>` +
            `<td class="number">${number.format((node.start - low) / 1000)}</td>` +
            `<td class="bar"><svg viewBox="0 0 600 27" role="img" ` +
            `aria-label="${escape(node.name)} 时间区间"><title>${escape(title)}</title>` +
            `<path d="M0,25 H600" stroke="#e4e9ef"/>${shade}${bar}${arrows}</svg></td></tr>`;
    }).join('');
}

document.getElementById('flowrows').onclick = event => {
    const button = event.target.closest('button[data-toggle]');
    if (button) {
        const id = button.dataset.toggle;
        collapsed.has(id) ? collapsed.delete(id) : collapsed.add(id);
        show();
    }
};
document.getElementById('expand').onclick = () => {
    collapsed.clear();
    show();
};
document.getElementById('collapse').onclick = () => {
    current.forEach(node => node.parent && collapsed.add(node.parent));
    show();
};
document.getElementById('anchors').onchange = show;
document.getElementById('fullrange').onchange = show;
document.getElementById('prev').onclick = () => {
    index = Math.max(0, index - 1);
    collapsed.clear();
    show();
    document.getElementById('viewport').scrollTop = 0;
};
document.getElementById('next').onclick = () => {
    index = Math.min(data.length - 1, index + 1);
    collapsed.clear();
    show();
    document.getElementById('viewport').scrollTop = 0;
};
pick.onchange = () => {
    const selected = data.findIndex(r => r.id === pick.value);
    if (selected >= 0) {
        index = selected;
        collapsed.clear();
        show();
        document.getElementById('viewport').scrollTop = 0;
    }
};
show();
</script>
</html>
"""
    payload = json.dumps(
        dict(fields=FLOW_FIELDS, requests=requests), separators=(",", ":")
    ).replace("<", "\\u003c")
    Path(path).write_text(page.replace("__TRACE_DATA__", payload))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--guest", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--guest-quantum-ns", type=int, default=1000)
    args = parser.parse_args()
    print(
        json.dumps(
            analyze(args.host, args.guest, args.out, args.guest_quantum_ns), indent=2
        )
    )
