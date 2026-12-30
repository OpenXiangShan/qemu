"""Small stage dispatcher; algorithms live in their responsibility packages."""
from lp_pipeline.source.stage import prepare_source
from lp_pipeline.graphs.stage import discover_loops
from lp_pipeline.validation.analysis import analyze_loops
from lp_pipeline.validation.stage import validate_loops
from lp_pipeline.maps.stage import generate_maps
from lp_pipeline.execution.evidence import implementation_identity, write_map_receipt
from lp_pipeline.files import dump


def prepare(a):
    identity=implementation_identity()
    dump(a.root/'implementation.json',identity)
    context=prepare_source(a)
    context.code_identity=identity
    discover_loops(a,context)
    analyze_loops(a,context)
    validate_loops(a,context)
    generate_maps(a,context)
    return write_map_receipt(a,context)
