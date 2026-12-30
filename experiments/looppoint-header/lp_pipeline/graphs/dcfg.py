#!/usr/bin/env python3
"""SCFG/DCFG graph analysis with conservative loop structure, not AI labels.

This is an independent architecture-neutral graph backend. It does not claim
binary or algorithmic equivalence with Intel's DCFG Kit implementation.
"""
from collections import Counter, defaultdict
import hashlib
import re

from lp_pipeline.graphs.cfg import adjacency, analyze_function

FLOW_KINDS={'flow','branch','fallthrough','indirect_flow','call_return'}
SPECIAL_KINDS={'call','return','tail_call','resume','discontinuity'}


def analyze_dcfg(scfg,dcfg):
    binary=scfg.get('binary_sha256')
    if not re.fullmatch('[0-9a-f]{64}',str(binary)) or dcfg.get('binary_sha256')!=binary:
        raise ValueError('SCFG/DCFG ELF hash mismatch')
    if dcfg.get('missing_registers',0) or dcfg.get('call_stack_diagnostics',0) or dcfg.get('unknown_blocks',0):
        raise ValueError('DCFG capture diagnostics prevent complete graph admission')
    if dcfg.get('complete') is not True or dcfg.get('edge_coverage')!='all_control_flow':
        raise ValueError('DCFG coverage must be complete all_control_flow, not backedges only')
    nodes={}
    for row in scfg.get('nodes',[]):
        if row['id'] in nodes:raise ValueError('duplicate SCFG node')
        if not row.get('function'):raise ValueError('SCFG node missing function')
        nodes[row['id']]=row
    entries=scfg.get('entries',{})
    byfn=defaultdict(set);flow_edges=[]
    for n,row in nodes.items():byfn[row['function']].add(n)
    def add(a,b):
        if a not in nodes or b not in nodes:raise ValueError('edge references unknown block; normalize block splits first')
        if nodes[a]['function']!=nodes[b]['function']:raise ValueError('cross-function flow edge')
        flow_edges.append((a,b))
    for edge in scfg.get('edges',[]):add(edge['src'],edge['dst'])
    counts=defaultdict(Counter);context_counts=defaultdict(Counter);special=[]
    for edge in dcfg.get('edges',[]):
        a,b=edge['src'],edge['dst'];kind=edge.get('kind')
        if not edge.get('thread_id') or not edge.get('context'):raise ValueError('dynamic edge missing thread/context')
        count=edge.get('count')
        if type(count) is not int or count<=0:raise ValueError('invalid dynamic edge count')
        if a not in nodes or b not in nodes:raise ValueError('dynamic edge references unknown block')
        if kind in SPECIAL_KINDS:special.append(edge);continue
        if kind not in FLOW_KINDS:raise ValueError('unknown dynamic edge kind')
        add(a,b);counts[a,b][str(edge['thread_id'])]+=count
        context_counts[a,b][str(edge['thread_id'])+'|'+str(edge['context'])]+=count
    succ,pred=adjacency(set(nodes),flow_edges)
    loops=[];irreducible=[];unreachable=[]
    for fn,fnodes in sorted(byfn.items()):
        entry=entries.get(fn)
        if entry not in fnodes:raise ValueError('function missing valid SCFG entry')
        structure=analyze_function(entry,fnodes,succ,pred)
        unreachable.extend(structure['unreachable'])
        fnloops=[]
        ids={row['header']:'loop-'+hashlib.sha256((binary+'|'+fn+'|'+row['header']).encode()).hexdigest()[:20]
             for row in structure['loops']}
        for row in structure['loops']:
            head=row['header'];perthread=Counter();percontext=Counter()
            for latch in row['latches']:
                perthread.update(counts[latch,head]);percontext.update(context_counts[latch,head])
            structure_status='UNRESOLVED_TRANSFERS_IN_FUNCTION' if any(x.get('function')==fn for x in scfg.get('unresolved',[])) else 'DIRECT_SCFG'
            fnloops.append({**row,'structure_status':structure_status,'loop_id':ids[head],'function':fn,
                'parent':ids[row['parent']] if row['parent'] is not None else None,
                'children':[ids[child] for child in row['children']],
                'backedge_count_by_thread':dict(sorted(perthread.items())),
                'backedge_count_by_context':dict(sorted(percontext.items())),
                'dynamic_observed':bool(perthread),'type':'UNKNOWN','decision':'KEEP',
                'classification_reason':'Structure alone does not establish compute or wait semantics'})
        irreducible.extend({'function':fn,**row,'type':'UNKNOWN','decision':'KEEP',
                            'reason':'multi-entry or unresolved cyclic region'}
                           for row in structure['irreducible_cycles'])
        loops.extend(fnloops)
    return {'schema_version':1,'binary_sha256':binary,'graph_model':'SCFG plus observed intraprocedural DCFG edges',
            'loops':sorted(loops,key=lambda x:(x['function'],x['header'])),
            'irreducible_cycles':irreducible,'unreachable_static_nodes':unreachable,
            'special_edge_records':len(special),'semantic_classification':'NOT_PERFORMED_BY_GRAPH_ANALYSIS'}
