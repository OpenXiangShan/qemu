"""Stage 4: source and dynamic evidence -> filter/mark maps and boundary inputs."""
import shutil
from concurrent.futures import ThreadPoolExecutor
from pipeline_resume import profile, stage
from lp_pipeline.maps.stability import audit_final_mark_profiles
from lp_pipeline.maps.audit import audit_dynamic_maps
from lp_pipeline.maps.finalize import finalize_maps, write_outputs
from lp_pipeline.maps.compose import generate_loop_maps
from lp_pipeline.maps.boundaries import build_boundary_inputs, write_boundary_inputs
from lp_pipeline.files import load, dump, sha

def generate_maps(a,ctx):
    w=a.workload
    static,prepared_static,base=ctx.static,ctx.prepared_static,ctx.base
    mapping,model,marks=ctx.mapping,ctx.model,ctx.marks
    profiles,classification=ctx.profiles,ctx.classification
    filters=load(static/'static-filter-map.json')
    audit=audit_dynamic_maps(filters,marks,profiles,region_length=10000000,max_marker_drift=.03,max_evidence_records=32)
    dump(a.root/'validation/map-audit.json',audit)
    base_result=finalize_maps(filters,audit,marks,{'binary_sha256':mapping['binary_sha256']})
    write_outputs(base_result,a.root/'maps/base-audited')
    final=generate_loop_maps(model,classification,marks,base_result['filter_map_text'])
    status={(r['pc'],r['trigger']):r['status'] for r in audit['mark_audit']}
    final_marks=final['mark_map']
    changed=final['filter_map_text']!=(static/'static-filter-ranges.tsv').read_text()
    for record in final_marks['candidates']:
        record['status']='UNKNOWN' if changed else status.get((record['pc'],record['trigger']),'UNKNOWN')
        record['stability_basis']='FILTER_CHANGED_REQUIRES_NEW_WORK_POSITION_EVIDENCE' if changed else 'targeted-validation-profiles'
    output=a.root/'maps/final';output.mkdir(parents=True)
    (output/'filter-ranges.tsv').write_text(final['filter_map_text']);dump(output/'mark-map.json',final_marks)
    shutil.copyfile(static/'sync-operations.tsv',output/'sync-operations.tsv')
    manifest={k:v for k,v in final.items() if k not in {'mark_map','filter_map_text'}}
    manifest.update(status='GENERATED_REQUIRES_READ_ONLY_REVIEW',filter_map_sha256=sha(output/'filter-ranges.tsv'),
                    mark_map_sha256=sha(output/'mark-map.json'),validation_repetitions=a.validation_repetitions)
    dump(output/'manifest.json',manifest)
    # Prepare the existing continuation format, without another apply run.
    shutil.copyfile(output/'filter-ranges.tsv',base/'filter-ranges.tsv')
    dump(prepared_static/'static-mark-map.json',final_marks)
    # Stability is measured after the final filter is frozen, not inherited
    # from earlier loop-validation runs using the candidate filter.
    count=a.mark_validation_repetitions
    final_filter_hash=sha(output/'filter-ranges.tsv')
    stage(a.root,w,'FINAL_MARK_VALIDATION_RUNNING',tasks=count,filter_sha256=final_filter_hash)
    with ThreadPoolExecutor(max_workers=count) as pool:
        mark_profiles=list(pool.map(lambda i:profile(a,w,i,'mark-validation'),range(count)))
    if sha(output/'filter-ranges.tsv')!=final_filter_hash:raise ValueError('final filter changed during mark verification')
    boundary_audit=audit_final_mark_profiles(filters,final_marks,mark_profiles,final_filter_hash)
    dump(a.root/'validation/final-mark-audit.json',boundary_audit)
    statuses={(r['pc'],r['trigger']):r['status'] for r in boundary_audit['mark_audit']}
    for record in final_marks['candidates']:
        record['status']=statuses.get((record['pc'],record['trigger']),'UNKNOWN')
        record['stability_basis']='FINAL_FILTER_THREE_OR_MORE_INDEPENDENT_RUNS'
    dump(output/'mark-map.json',final_marks);dump(prepared_static/'static-mark-map.json',final_marks)
    manifest.update(mark_map_sha256=sha(output/'mark-map.json'),mark_validation_repetitions=count,
                    mark_validation_filter_sha256=final_filter_hash)
    dump(output/'manifest.json',manifest)
    boundary=build_boundary_inputs(final_marks,boundary_audit,mark_profiles)
    ctx.mark_profiles=mark_profiles
    # Exclude edges targeting removed/filtered ordinary loop marks.
    eligible={r['pc'] for r in final_marks['candidates'] if r['type']=='LOOP_HEAD'}
    boundary['loop_contexts']=[r for r in boundary['loop_contexts'] if r['pc'] in eligible]
    write_boundary_inputs(boundary,a.root/'boundaries'/w)
    ctx.audit,ctx.output,ctx.changed=audit,output,changed
    return ctx
