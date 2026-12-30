#!/usr/bin/env python3
"""One machine-PC loop interface for static and observed control-flow graphs."""
from collections import Counter, defaultdict
import hashlib
import json
import re

from lp_pipeline.graphs.cfg import adjacency, analyze_function
from lp_pipeline.graphs.dcfg import FLOW_KINDS, SPECIAL_KINDS


def _export(graph, dynamic, method):
    binary = graph.get('binary_sha256')
    if not re.fullmatch('[0-9a-f]{64}', str(binary)):
        raise ValueError('invalid ELF hash')
    nodes = {n['id']: n for n in graph['nodes']}
    if len(nodes) != len(graph['nodes']):
        raise ValueError('duplicate graph node')
    edges = [(e['src'], e['dst']) for e in graph['edges']]
    succ, pred = adjacency(set(nodes), edges)
    for a, b in edges:
        if nodes[a]['function'] != nodes[b]['function']:
            raise ValueError('cross-function flow')
    counts = defaultdict(Counter)
    for e in dynamic:
        counts[e['src'], e['dst']][e['thread_id']] += e['count']
    functions = defaultdict(set)
    for key, node in nodes.items():
        functions[node['function']].add(key)
    result = []
    for fn, members in sorted(functions.items()):
        structure = analyze_function(graph['entries'][fn], members, succ, pred)
        local = []
        for row in structure['loops']:
            header = nodes[row['header']]['begin']
            pcs = sorted({pc for b in row['body'] for pc in nodes[b]['instruction_pcs']}, key=lambda p: int(p, 16))
            latches = sorted({nodes[b]['terminator_pc'] for b in row['latches']}, key=lambda p: int(p, 16))
            backedges = [{'src_pc': pc, 'dst_pc': header} for pc in latches]
            exits = sorted([{'src_pc': nodes[e['src']]['terminator_pc'], 'dst_pc': nodes[e['dst']]['begin']}
                            for e in row['exit_edges']], key=lambda e: (int(e['src_pc'],16),int(e['dst_pc'],16)))
            key = [binary, fn, header, pcs, backedges, exits]
            ident = 'loop-' + hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:24]
            total = Counter()
            for latch in row['latches']:
                total.update(counts[latch, row['header']])
            unresolved = [e for e in graph.get('unresolved', []) if e.get('function') == fn]
            local.append((row, {'loop_id': ident, 'function_entry_pc': fn,
                'function_name': nodes[row['header']].get('function_name'), 'structure': 'NATURAL_LOOP',
                'header_pc': header, 'entry_pcs': [header], 'latch_pcs': latches,
                'body_instruction_pcs': pcs, 'backedges': backedges, 'exit_edges': exits,
                'parent_loop_id': None, 'child_loop_ids': [],
                'observed': bool(total) if method == 'DCFG' else None,
                'backedge_counts_by_thread': dict(total) if method == 'DCFG' else None,
                'coverage': {'scope': 'OBSERVED_EXECUTION' if method == 'DCFG' else 'STATIC_RECOVERED_GRAPH',
                             'unresolved': unresolved}, 'evidence_refs': []}))
        ids = {row['header']: record['loop_id'] for row, record in local}
        for row, record in local:
            record['parent_loop_id'] = ids.get(row['parent'])
            record['child_loop_ids'] = [ids[c] for c in row['children']]
            result.append(record)
        for row in structure['irreducible_cycles']:
            pcs = sorted({p for b in row['body'] for p in nodes[b]['instruction_pcs']}, key=lambda p:int(p,16))
            ident = 'region-' + hashlib.sha256(json.dumps([binary,fn,pcs]).encode()).hexdigest()[:24]
            result.append({'loop_id': ident, 'function_entry_pc': fn, 'function_name': None,
                'structure': 'IRREDUCIBLE_REGION', 'header_pc': None,
                'entry_pcs': sorted([nodes[b]['begin'] for b in row['entries']],key=lambda p:int(p,16)),
                'latch_pcs': [], 'body_instruction_pcs': pcs, 'backedges': [], 'exit_edges': [],
                'parent_loop_id': None, 'child_loop_ids': [], 'observed': True if method=='DCFG' else None,
                'backedge_counts_by_thread': None,
                'coverage': {'scope': 'OBSERVED_EXECUTION' if method=='DCFG' else 'STATIC_RECOVERED_GRAPH',
                             'unresolved': ['multi-entry region']}, 'evidence_refs': []})
    return {'schema_version': 1, 'binary_sha256': binary, 'discovery': {'method': method},
            'loops': result, 'unresolved': graph.get('unresolved', [])}


def discover_static(graph):
    return _export(graph, [], 'SCFG')


def observed_graph(capture):
    if (not capture.get('complete') or capture.get('edge_coverage') != 'all_control_flow'
            or capture.get('collection_mode') != 'instruction'):
        raise ValueError('incomplete independent instruction capture')
    if any(capture.get(k,0) for k in ['missing_registers','call_stack_diagnostics','unknown_blocks','code_changes']):
        raise ValueError('capture diagnostics prohibit discovery')
    nodes = capture['nodes']
    byid = {n['id']: n for n in nodes}
    if len(byid) != len(nodes):
        raise ValueError('duplicate captured PC')
    entries = set(capture.get('entry_nodes', []))
    if not entries or not entries <= set(byid):
        raise ValueError('missing observed function entry')
    edges = []
    for edge in capture['edges']:
        if edge['src'] not in byid or edge['dst'] not in byid:
            raise ValueError('unknown captured edge endpoint')
        if not edge.get('thread_id') or not edge.get('context') or type(edge.get('count')) is not int or edge['count'] <= 0:
            raise ValueError('invalid captured edge')
        if edge['kind'] in SPECIAL_KINDS:
            continue
        if edge['kind'] not in FLOW_KINDS:
            raise ValueError('unknown edge kind')
        edges.append(edge)
    functions = {n['function'] for n in nodes}
    roots = {}
    expanded = list(nodes)
    root_edges = []
    for fn in sorted(functions):
        starts = sorted(e for e in entries if byid[e]['function'] == fn)
        if not starts:
            raise ValueError('function lacks observed entry')
        root = '@root:' + fn
        roots[fn] = root
        expanded.append({'id':root, 'function':fn, 'instruction_pcs':[]})
        root_edges.extend({'src':root,'dst':s} for s in starts)
    return {'binary_sha256':capture['binary_sha256'],'nodes':expanded,'entries':roots,
            'edges':edges+root_edges,'unresolved':[]}, edges


def discover_observed(capture):
    graph, edges = observed_graph(capture)
    return _export(graph, edges, 'DCFG')
