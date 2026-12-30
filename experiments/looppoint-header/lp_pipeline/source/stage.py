"""Prerequisite: source rules and final ELF -> static filter/mark candidates."""
from pathlib import Path
import shutil
from lp_pipeline.context import AnalysisContext
from lp_pipeline.source.analysis import generate_workload
from lp_pipeline.source.catalog import save_catalog
from lp_pipeline.graphs.elf import instruction_tables
from lp_pipeline.execution.runtime import build_plugins
from lp_pipeline.files import load, dump, sha
from pipeline_resume import stage

def prepare_source(a):
    w=a.workload
    static=a.root/'static'/w
    stage(a.root,w,'SOURCE_ANALYSIS_RUNNING',sync_rules_mode=a.sync_rules_mode)
    generate_workload(None,a.source,save_catalog(a,static),static,workload=w,discover_loopheads=False,bbv_source='tcg-tb' if a.loop_method=='dcfg' else 'static')
    mapping=load(static/'map-summary.json');image=load(a.image)
    firmware=Path(image['firmware']).resolve()
    if (image['binary_sha256']!=mapping['binary_sha256'] or sha(image['binary'])!=mapping['binary_sha256']
        or sha(firmware)!=image['firmware_sha256'] or image.get('harts')!=2):
        raise ValueError('source/ELF/image/two-hart contract mismatch')
    text=(static/'static-inputs/disassembly.txt').read_text()
    functions,model=instruction_tables(text,mapping['binary_sha256'])
    (a.root/'functions.tsv').write_text(functions)
    build_plugins(a.root)
    if not (static/'sync-operations.tsv').exists():(static/'sync-operations.tsv').write_text('')
    prepared=a.prior/'validation'/w;prepared_static=prepared/'static-v3'/w
    shutil.copytree(static,prepared_static)
    images=prepared/'images'/w;images.mkdir(parents=True)
    (images/'firmware.bin').symlink_to(firmware)
    image.update(firmware=str(firmware));dump(images/'image.json',image)
    base=prepared/'final'/w;base.mkdir(parents=True)
    shutil.copyfile(static/'static-filter-ranges.tsv',base/'filter-ranges.tsv')
    return AnalysisContext(static=static, prepared=prepared,
        prepared_static=prepared_static, base=base, firmware=firmware,
        mapping=mapping, text=text, model=model)
