"""Stage 1: interchangeable SCFG/DCFG backends -> the same loops.json."""
from lp_pipeline.graphs.scfg import build_scfg
from lp_pipeline.graphs.inventory import discover_static, discover_observed
from lp_pipeline.graphs.elf import verify_capture_code
from lp_pipeline.execution.runtime import collector_options
from lp_pipeline.files import load, dump
from pipeline_resume import common, execute, stage

def discover_loops(a,ctx):
    w=a.workload
    text,mapping,firmware=ctx.text,ctx.mapping,ctx.firmware
    stage(a.root,w,'LOOP_DISCOVERY_RUNNING',method=a.loop_method)
    if a.loop_method=='scfg':
        graph=build_scfg(text,mapping['binary_sha256'])
        dump(a.root/'discovery/graph.json',graph);inventory=discover_static(graph)
    else:
        out=a.root/'discovery'
        opts=collector_options(a,mapping,out/'profile')
        command=common(a.qemu,a.tcg)+['-M','nemu','-bios',str(firmware),'-plugin',opts,'-serial','file:'+str(out/'uart.log')]
        rc=execute(command,out,'qemu')
        if rc or f'SPLASH_EXIT workload={w} wait_status=0' not in (out/'uart.log').read_text(errors='replace'):
            raise ValueError('DCFG discovery program did not complete normally')
        capture=load(out/'profile/dcfg.json')
        if capture['binary_sha256']!=mapping['binary_sha256']:raise ValueError('capture ELF hash mismatch')
        verify_capture_code(capture,text);inventory=discover_observed(capture)
        ctx.observed_edges={(e['src'],e['dst']) for e in capture['edges'] if e['kind'] in ('flow','tail_call')}
    dump(a.root/'discovery/loops.json',inventory)
    ctx.inventory=inventory
    return ctx
