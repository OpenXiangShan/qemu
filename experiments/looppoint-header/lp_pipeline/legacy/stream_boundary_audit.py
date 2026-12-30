#!/usr/bin/env python3
"""Extract compact boundary evidence from large dynamic audits and edge sidecars."""
import argparse
import json
from pathlib import Path


def _nonspace(stream):
    while True:
        c = stream.read(1)
        if not c or not c.isspace():
            return c


def _read_string(stream, first='"'):
    chars=[first]; escaped=False
    while True:
        c=stream.read(1)
        if not c: raise ValueError('truncated JSON string')
        chars.append(c)
        if escaped: escaped=False
        elif c=='\\': escaped=True
        elif c=='"': return json.loads(''.join(chars))


def _skip_value(stream, first):
    if first in '[{':
        stack=[']' if first=='[' else '}']; in_string=False; escaped=False
        while stack:
            c=stream.read(1)
            if not c: raise ValueError('truncated JSON container')
            if in_string:
                if escaped: escaped=False
                elif c=='\\': escaped=True
                elif c=='"': in_string=False
            elif c=='"': in_string=True
            elif c=='[': stack.append(']')
            elif c=='{': stack.append('}')
            elif c in ']}':
                if not stack or stack.pop()!=c: raise ValueError('malformed JSON nesting')
        return
    while True:
        c=stream.read(1)
        if not c or c in ',}]':
            if c: stream.seek(stream.tell()-1)
            return


def _read_array_items(stream, first, project=None):
    if first!='[': raise ValueError('expected array')
    rows=[]
    c=_nonspace(stream)
    if c==']': return rows
    while c:
        if c=='"':
            # Strings are valid JSON array values but not expected evidence rows.
            _read_string(stream,c); value=None
        elif c in '[{':
            # Decode one record at a time; the largest object is one mark site.
            start=stream.tell()-1
            _skip_value(stream,c)
            end=stream.tell();stream.seek(start); text=stream.read(end-start)
            value=json.loads(text)
        else:
            _skip_value(stream,c);value=None
        if value is not None: rows.append(project(value) if project else value)
        c=_nonspace(stream)
        if c==']': break
        if c!=',': raise ValueError('expected array comma')
        c=_nonspace(stream)
    return rows


def compact_audit(path):
    wanted={'binary_sha256','candidate_filter_map_sha256','mark_audit','filter_audit','new_mark_candidates','new_sync_candidates'}
    result={}
    with Path(path).open() as f:
        if _nonspace(f)!='{': raise ValueError('audit root must be object')
        c=_nonspace(f)
        while c and c!='}':
            if c!='"': raise ValueError('expected object key')
            key=_read_string(f,c)
            if _nonspace(f)!=':': raise ValueError('expected colon')
            first=_nonspace(f)
            if key in wanted:
                if key=='mark_audit':
                    result[key]=_read_array_items(f,first,lambda row:{k:row.get(k) for k in ('pc','trigger','status','static_types','instance_count')})
                elif key=='filter_audit':
                    result[key]=_read_array_items(f,first,lambda row:{k:row.get(k) for k in ('begin','end','label','semantic_status','status','executions','compute_context','user_roi','pc_filtered','pc_kept')})
                elif key in ('new_mark_candidates','new_sync_candidates'):
                    result[key]=_read_array_items(f,first,lambda row:{k:row.get(k) for k in ('type','pc','branch_pc','status','run_coverage','event_count')})
                elif first=='"':
                    result[key]=_read_string(f,first)
                else:
                    _skip_value(f,first)
            else:
                _skip_value(f,first)
            c=_nonspace(f)
            if c==',': c=_nonspace(f)
            elif c!='}': raise ValueError('expected object comma or close')
    return result


def edge_rows(paths):
    edges={}
    for path in paths:
        with Path(path).open() as f:
            for line in f:
                row=json.loads(line)
                if row.get('record_type')!='edge_tile': continue
                key=(row['branch_pc'],row['target_pc'],row['tile_index'])
                edges[key]=max(edges.get(key,0),row.get('event_count',0))
    return [{'branch_pc':b,'target_pc':t,'tile_index':tile,'event_count':n}
            for (b,t,tile),n in sorted(edges.items(),key=lambda x:(int(x[0][0],16),int(x[0][1],16),x[0][2]))]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--static-marks',type=Path,required=True)
    p.add_argument('--dynamic-audit',type=Path,required=True)
    p.add_argument('--loops',type=Path,nargs='+',required=True)
    p.add_argument('--output-dir',type=Path,required=True)
    a=p.parse_args()
    from lp_pipeline.maps.boundaries import build_boundary_inputs,write_boundary_inputs
    stat=json.loads(a.static_marks.read_text());audit=compact_audit(a.dynamic_audit)
    if audit.get('binary_sha256') != stat.get('binary_sha256'):
        raise ValueError('dynamic audit/static ELF hash mismatch')
    profiles=[{'binary_sha256':stat['binary_sha256'],'observed_edges':edge_rows(a.loops)}]
    result=build_boundary_inputs(stat,audit,profiles)
    write_boundary_inputs(result,a.output_dir)
    audit_summary={'binary_sha256':audit['binary_sha256'],
       'mark_status_counts':{},'filter_status_counts':{},
       'new_mark_candidates':len(audit.get('new_mark_candidates',[])),
       'new_sync_candidates':len(audit.get('new_sync_candidates',[]))}
    for row in audit['mark_audit']:
       k=row.get('status','UNKNOWN');audit_summary['mark_status_counts'][k]=audit_summary['mark_status_counts'].get(k,0)+1
    for row in audit.get('filter_audit',[]):
       k=row.get('status','UNKNOWN');audit_summary['filter_status_counts'][k]=audit_summary['filter_status_counts'].get(k,0)+1
    (a.output_dir/'dynamic-audit-summary.json').write_text(json.dumps(audit_summary,indent=2,sort_keys=True)+'\n')
    print(json.dumps({'mark_sites':len(audit['mark_audit']),'edge_contexts':len(result['loop_contexts']),
                      'barriers':len(result['barrier_pcs']),'stable_team':len(result['team_markers'])},indent=2))

if __name__=='__main__':main()
