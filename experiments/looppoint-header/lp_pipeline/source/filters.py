#!/usr/bin/env python3
"""Generate deterministic static synchronization-filter candidates.

Symbol names are only accepted when present in the versioned rule catalog.
Legacy exclusions remain KEEP until separately reviewed and dynamically
validated. This module never consumes AI output.
"""
import hashlib
import re
from pathlib import Path

from lp_pipeline.graphs.elf import parse_disassembly as _parse_disassembly


NM_LINE = re.compile(r"^\s*([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+([A-Za-z])\s+(\S+)\s*$")
DWARF_LINE = re.compile(r"^(.+\.[cC]):(\d+)(?:\s|$)")
DISASSEMBLY_LINE = re.compile(r"^\s*([0-9a-fA-F]+):\s+((?:[0-9a-fA-F]{4,8}))\s+(.+?)\s*$")


def _hex(value, field):
    try:
        result = int(value, 16) if isinstance(value, str) else int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}: {value!r}") from exc
    if result < 0:
        raise ValueError(f"negative {field}: {value!r}")
    return result


def _parse_symbols(text):
    symbols = {}
    for line in text.splitlines():
        match = NM_LINE.match(line)
        if not match:
            continue
        begin, size, kind, name = match.groups()
        size = int(size, 16)
        if kind.lower() not in {"t", "w"} or size <= 0:
            continue
        symbols[name] = (int(begin, 16), int(begin, 16) + size)
    return symbols


def _validate_range(begin, end, instruction_starts, instruction_ends, label):
    if end <= begin:
        raise ValueError(f"invalid {label} range [{begin:#x},{end:#x})")
    if begin not in instruction_starts or end not in instruction_ends:
        raise ValueError(f"{label} range is not instruction aligned: [{begin:#x},{end:#x})")


def _candidate(begin, end, *, label, semantic_status, action, evidence):
    return {"begin": f"0x{begin:x}", "end": f"0x{end:x}",
            "label": label, "semantic_status": semantic_status,
            "proposed_action": action, "evidence": evidence}


def _merge_ranges(ranges):
    merged = []
    for begin, end in sorted(set(ranges)):
        if end <= begin:
            raise ValueError("invalid FILTER interval")
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((begin, end))
    return merged


def _source_context_lines(text, context):
    if context is None:
        return None
    if context != "barrier_cycle_block":
        raise ValueError(f"unsupported source operation context: {context}")
    pattern = re.compile(
        r"Cycle\s*=\s*\((?P<object>[^\n]+)\)\.cycle;(?P<body>.*?)"
        r"pthread_mutex_unlock\(&\((?P=object)\)\.mutex\);", re.S)
    allowed = set()
    for match in pattern.finditer(text):
        body = match.group("body")
        if ("pthread_cond_wait" not in body or "pthread_cond_broadcast" not in body
                or ".counter" not in body or "++" not in body):
            continue
        begin_line = text.count("\n", 0, match.start()) + 1
        end_line = text.count("\n", 0, match.end()) + 1
        allowed.update(range(begin_line, end_line + 1))
    return allowed


def source_instruction_candidates(source_disassembly, source_root, source_rules):
    """Map reviewed generated-C line patterns to exact DWARF-attributed PCs."""
    if not source_rules:
        return [], []
    root = Path(source_root).resolve()
    compiled = []
    for rule in source_rules:
        if not isinstance(rule, dict) or not rule.get("rule_id"):
            raise ValueError("each source operation rule requires rule_id")
        if rule.get("semantic") != "PURE_SYNC":
            continue
        try:
            compiled.append((rule, re.compile(rule["source_pattern"]),
                             re.compile(rule["line_pattern"])))
        except (KeyError, re.error) as exc:
            raise ValueError(f"invalid source operation rule {rule['rule_id']}: {exc}") from exc

    candidates = []
    unresolved = []
    matched = set()
    mapped = set()
    source_matches = {}
    source_line_cache = {}
    for rule, source_pattern, line_pattern in compiled:
        matched_lines = []
        for source_path in sorted(root.rglob("*.c")):
            if not source_pattern.search(str(source_path)):
                continue
            lines = source_line_cache.setdefault(source_path.resolve(),
                                                 source_path.read_text(errors="replace").splitlines())
            allowed_lines = _source_context_lines("\n".join(lines), rule.get("context"))
            for line_no, text in enumerate(lines, 1):
                if (line_pattern.search(text)
                        and (allowed_lines is None or line_no in allowed_lines)):
                    matched_lines.append((source_path.resolve(), line_no, text))
        source_matches[rule["rule_id"]] = matched_lines
        if matched_lines:
            matched.add(rule["rule_id"])
    current_rules = []
    current_source_path = None
    current_source_line = None
    for line in source_disassembly.splitlines():
        source_location = DWARF_LINE.match(line)
        if source_location:
            source_path = Path(source_location.group(1))
            try:
                resolved = source_path.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                current_rules = []
                current_source_path = None
                current_source_line = None
                continue
            try:
                source_lines = resolved.read_text(errors="replace").splitlines()
                source_text = source_lines[int(source_location.group(2)) - 1]
            except (OSError, IndexError):
                current_rules = []
                current_source_path = None
                current_source_line = None
                continue
            current_source_path = resolved
            current_source_line = int(source_location.group(2))
            current_rules = [(rule, source_text) for rule, source_pattern, line_pattern in compiled
                             if source_pattern.search(str(source_path))
                             and line_pattern.search(source_text)
                             and (rule.get("context") is None or
                                  current_source_line in _source_context_lines(
                                      "\n".join(source_lines), rule.get("context")))]
            for rule, _ in current_rules:
                matched.add(rule["rule_id"])
            continue
        instruction = DISASSEMBLY_LINE.match(line)
        if not instruction or not current_rules:
            continue
        pc = int(instruction.group(1), 16)
        size = len(instruction.group(2)) // 2
        for rule, source_text in current_rules:
            mapped.add(rule["rule_id"])
            candidates.append(_candidate(
                pc, pc + size, label="SYNC_SOURCE_OPERATION",
                semantic_status="RULE_CONFIRMED_SYNC", action="FILTER",
                evidence={"rule_id": rule["rule_id"], "source_path": str(source_path),
                          "source_line": current_source_line,
                          "source_text": source_text, "assembly": instruction.group(3).strip()}))
    for rule, _, _ in compiled:
        rule_id = rule["rule_id"]
        if rule_id not in matched and rule.get("required", False):
            unresolved.append({"kind": "SOURCE_RULE_NO_SOURCE_MATCH", "rule_id": rule_id})
        elif source_matches.get(rule_id) and rule_id not in mapped:
            unresolved.append({"kind": "SOURCE_RULE_NO_DWARF_MAPPING", "rule_id": rule_id})
    return candidates, unresolved


def build_static_filter_map(*, binary, binary_sha256, rules, symbols_text,
                            disassembly_text, legacy_ranges=(),
                            source_disassembly=None, source_root=None):
    if not re.fullmatch(r"[0-9a-f]{64}", str(binary_sha256)):
        raise ValueError("binary_sha256 must be a lowercase SHA256 hex digest")
    if not isinstance(rules, dict) or rules.get("schema_version") != 1:
        raise ValueError("unsupported or malformed filter rule catalog")
    policy_version = rules.get("policy_version")
    if not isinstance(policy_version, str) or not policy_version:
        raise ValueError("filter rule catalog requires policy_version")

    symbols = _parse_symbols(symbols_text)
    instructions = _parse_disassembly(disassembly_text)
    if not instructions:
        raise ValueError("disassembly contains no instructions")
    starts = {row["pc"] for row in instructions}
    ends = {row["pc"] + row["size"] for row in instructions}
    candidates = []
    unresolved = []
    confirmed_symbols = set()
    confirmed_ranges = {}

    exact_symbols = rules.get("pure_sync_symbols", []) + rules.get("implementation_symbols", [])
    if not isinstance(exact_symbols, list) or any(not isinstance(x, str) for x in exact_symbols):
        raise ValueError("pure_sync_symbols must be a list of exact symbol names")
    symbol_rules = []
    for name in sorted(set(exact_symbols)):
        symbol_rules.append((f"symbol:{name}", name, name))
    configured_rules = rules.get("symbol_rules", [])
    if not isinstance(configured_rules, list):
        raise ValueError("symbol_rules must be a list")
    for rule in configured_rules:
        if not isinstance(rule, dict) or not rule.get("rule_id") or not rule.get("pattern"):
            raise ValueError("each symbol rule requires rule_id and pattern")
        try:
            pattern = re.compile(rule["pattern"])
        except re.error as exc:
            raise ValueError(f"invalid symbol rule pattern {rule['rule_id']}: {exc}") from exc
        matches = [name for name in symbols if pattern.search(name)]
        if not matches and rule.get("required", True):
            unresolved.append({"kind": "RULE_PATTERN_NO_MATCH",
                               "rule_id": rule["rule_id"], "pattern": rule["pattern"]})
        semantic = rule.get("semantic")
        if semantic != "PURE_SYNC":
            unresolved.append({"kind": "RULE_SEMANTIC_UNSUPPORTED",
                               "rule_id": rule["rule_id"], "semantic": semantic})
            continue
        symbol_rules.extend((rule["rule_id"], name, rule["pattern"]) for name in matches)

    for rule_id, name, selector in sorted(set(symbol_rules)):
        bounds = symbols.get(name)
        if bounds is None:
            unresolved.append({"kind": "RULE_SYMBOL_NOT_FOUND", "symbol": name,
                               "rule_id": rule_id})
            continue
        begin, end = bounds
        _validate_range(begin, end, starts, ends, f"symbol {name}")
        body = [ins for ins in instructions if begin <= ins["pc"] < end]
        if not body or body[0]["pc"] != begin or body[-1]["pc"] + body[-1]["size"] != end:
            raise ValueError(f"symbol {name} disassembly does not cover its complete interval")
        confirmed_symbols.add(name)
        record = confirmed_ranges.setdefault((begin, end), {"symbols": set(), "rules": set()})
        record["symbols"].add(name)
        record["rules"].add((rule_id, selector))

    for (begin, end), record in sorted(confirmed_ranges.items()):
        candidates.append(_candidate(
            begin, end, label="SYNC_HELPER", semantic_status="RULE_CONFIRMED_SYNC",
            action="FILTER", evidence={"symbols": sorted(record["symbols"]),
                                       "rules": [{"rule_id": rule_id, "selector": selector}
                                                 for rule_id, selector in sorted(record["rules"])],
                                       "basis": "exact symbol or anchored catalog rule"}))

    implementation_edges = []
    for ins in instructions:
        if (ins["function"] in confirmed_symbols and
                ins["target_name"] in confirmed_symbols and
                ins["target_name"] != ins["function"]):
            mnemonic = ins["mnemonic"]
            if mnemonic in {"j", "tail", "c.j", "jal", "call", "jalr"}:
                implementation_edges.append({"source": ins["function"],
                    "target": ins["target_name"], "pc": f"0x{ins['pc']:x}",
                    "kind": "tail" if mnemonic in {"j", "tail", "c.j"} else "call"})
    for ins in instructions:
        if ins["target_name"] not in confirmed_symbols:
            continue
        if ins["mnemonic"] not in {"jal", "call", "j", "tail", "c.j", "jalr"}:
            continue
        if ins["target_pc"] != symbols[ins["target_name"]][0]:
            continue
        begin, end = ins["pc"], ins["pc"] + ins["size"]
        candidates.append(_candidate(
            begin, end, label="SYNC_CALL", semantic_status="RULE_CONFIRMED_SYNC",
            action="FILTER", evidence={"rule_id": f"call:{ins['target_name']}",
                                       "caller": ins["function"],
                                       "callee": ins["target_name"],
                                       "assembly": ins["source_line"]}))

    explicit_ranges = rules.get("pure_sync_ranges", [])
    if not isinstance(explicit_ranges, list):
        raise ValueError("pure_sync_ranges must be a list")
    for index, item in enumerate(explicit_ranges):
        if not isinstance(item, dict) or not item.get("rule_id"):
            raise ValueError("each pure_sync_ranges entry requires rule_id/begin/end")
        begin, end = _hex(item.get("begin"), "sync range begin"), _hex(item.get("end"), "sync range end")
        _validate_range(begin, end, starts, ends, item["rule_id"])
        candidates.append(_candidate(
            begin, end, label="SYNC_OPERATION", semantic_status="RULE_CONFIRMED_SYNC",
            action="FILTER", evidence={"rule_id": item["rule_id"],
                                       "source": item.get("source"),
                                       "operation": item.get("operation")}))

    source_candidates, source_unresolved = source_instruction_candidates(
        source_disassembly or "", source_root or ".",
        rules.get("source_operation_rules", []))
    for candidate in source_candidates:
        candidate["semantic_status"] = "SOURCE_LINE_CANDIDATE"
        candidate["proposed_action"] = "KEEP"
    candidates.extend(source_candidates)
    unresolved.extend(source_unresolved)

    for index, pair in enumerate(legacy_ranges):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError("legacy range must be a BEGIN/END pair")
        begin, end = _hex(pair[0], "legacy range begin"), _hex(pair[1], "legacy range end")
        _validate_range(begin, end, starts, ends, "legacy exclusion")
        candidates.append(_candidate(
            begin, end, label="LEGACY_EXCLUSION", semantic_status="LEGACY_UNVERIFIED",
            action="KEEP", evidence={"rule_id": f"legacy-range:{index}",
                                     "basis": "existing exclusion map; not semantic confirmation"}))

    candidates.sort(key=lambda row: (int(row["begin"], 16), int(row["end"], 16),
                                     row["semantic_status"], row["label"]))
    proposed_raw = [(_hex(row["begin"], "filter begin"),
                     _hex(row["end"], "filter end")) for row in candidates
                    if row["semantic_status"] == "RULE_CONFIRMED_SYNC"
                    and row["proposed_action"] == "FILTER"]
    proposed = [[f"0x{begin:x}", f"0x{end:x}"]
                for begin, end in _merge_ranges(proposed_raw)]
    proposed_text = "".join(f"{begin}\t{end}\n" for begin, end in proposed)
    unresolved.sort(key=lambda row: (row["kind"], row.get("symbol", "")))
    return {"schema_version": 1, "binary": str(binary),
            "binary_sha256": binary_sha256, "policy_version": policy_version,
            "status": "CANDIDATES_FOUND" if candidates else "NO_CANDIDATES",
            "candidates": candidates,
            "proposed_filter_ranges": proposed,
            "candidate_map_sha256": hashlib.sha256(proposed_text.encode()).hexdigest(),
            "unresolved": unresolved,
            "implementation_edges": implementation_edges,
            "final_filter_map": "NOT_GENERATED"}
