"""Read-only review admission binds exact files, never writes map decisions."""
from lp_pipeline.files import load, sha

def require_review(path,expected):
    review=load(path)
    if review.get('blocking_findings')!=[] or review.get('map_modified_by_review') is not False:
        raise ValueError('read-only review blocks continuation')
    observed=review.get('input_sha256',{})
    if not expected or any(observed.get(p)!=digest or sha(p)!=digest for p,digest in expected.items()):
        raise ValueError('review missing, stale or incomplete input hashes')
    return review
