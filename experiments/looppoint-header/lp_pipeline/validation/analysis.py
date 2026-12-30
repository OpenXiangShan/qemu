"""Stage 2: compile machine loop evidence to monitor sites, without execution."""
from lp_pipeline.validation.candidates import discover_machine
from lp_pipeline.validation.behavior import probe_table
from lp_pipeline.validation.runtime import write_plan
from lp_pipeline.files import load, dump
from pipeline_resume import stage


def analyze_loops(a,ctx):
    stage(a.root,a.workload,'LOOP_STATIC_ANALYSIS_RUNNING')
    static,prepared_static=ctx.static,ctx.prepared_static
    inventory,text=ctx.inventory,ctx.text
    # A familiar function name alone must not re-enable a disabled sync rule.
    filters=load(static/'static-filter-map.json')
    sync_calls={row['begin'] for row in filters['candidates'] if row['label']=='SYNC_CALL'
                and row['proposed_action']=='FILTER' and row['semantic_status']=='RULE_CONFIRMED_SYNC'}
    candidates=discover_machine(inventory,text,sync_calls=sync_calls)
    dump(a.root/'probes/candidates.json',candidates)
    behavior=a.root/'probes/behavior-pcs.tsv'
    behavior.write_text(probe_table(candidates))
    polls=a.root/'probes/poll-pcs.tsv'
    polls.write_text(''.join(f'{pc}\t{row["runtime_loop_id"]}\n' for row in candidates['candidates'] for pc in row['instruction_pcs']))
    # Stage-one static marks stay immutable. The profiling copy adds loop candidates.
    marks=load(static/'static-mark-map.json')
    marks['candidates'].extend({'type':'LOOP_HEAD','pc':r['header_pc'],'trigger':'before_instruction',
        'evidence':{'source':'uniform-loop-inventory','loop_id':r['loop_id'],
                    'function':r['function_name'],'backedge_sources':r['latch_pcs'],'dominates_latch':True}}
        for r in inventory['loops'] if r['structure']=='NATURAL_LOOP')
    dump(prepared_static/'static-mark-map.json',marks)
    ctx.candidates,ctx.polls,ctx.marks=candidates,polls,marks
    if a.validation_mode=='targeted':
        ctx.runtime_plan=write_plan(a.root/'probes',inventory,candidates,text,ctx.observed_edges)
    ctx.observed_edges=None
    return ctx
