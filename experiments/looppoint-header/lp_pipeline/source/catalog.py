"""Only an explicitly provided JSON file may seed static synchronization filters."""
from lp_pipeline.files import dump, load, sha

SYMBOLS = ('pure_sync_symbols', 'implementation_symbols')
RECORDS = ('symbol_rules', 'source_operation_rules', 'pure_sync_ranges')


def resolve_catalog(mode, custom):
    if mode == 'none' and custom is None:
        return dict(schema_version=1, policy_version='no-sync-rules',
                    **{key: [] for key in SYMBOLS + RECORDS})
    if mode != 'replace' or not isinstance(custom, dict):
        raise ValueError('supply one explicit JSON catalog or omit --sync-rules')
    fields = set(SYMBOLS + RECORDS)
    unknown = custom.keys() - fields - {'schema_version','policy_version','description','final_map_policy'}
    if unknown or not fields.intersection(custom):
        raise ValueError(f'unsupported sync fields {sorted(unknown)} or missing rule lists')
    if custom.get('schema_version', 1) != 1:
        raise ValueError('unsupported sync catalog version')
    if any(not isinstance(custom.get(key, []), list) for key in fields):
        raise ValueError('sync rules must be lists')
    if 'policy_version' in custom and (not isinstance(custom['policy_version'],str) or not custom['policy_version'].strip()):
        raise ValueError('policy_version must be a non-empty string')
    catalog = {k:v for k,v in custom.items() if k not in fields}
    catalog.setdefault('schema_version',1)
    catalog.setdefault('policy_version','explicit-sync-rules')
    for key in SYMBOLS:
        names = custom.get(key, [])
        if any(not isinstance(s,str) or not s.strip() for s in names):
            raise ValueError('invalid sync function name')
        catalog[key] = list(dict.fromkeys(names))
    claimed = {}
    for key in RECORDS:
        merged = []
        for rule in custom.get(key, []):
            rid = rule.get('rule_id') if isinstance(rule,dict) else None
            if not isinstance(rid,str) or not rid:
                raise ValueError(f'missing rule_id in {key}')
            if rid in claimed:
                if claimed[rid] != (key,rule):
                    raise ValueError(f'conflicting sync rule_id: {rid}')
                continue
            claimed[rid] = (key,rule)
            merged.append(rule)
        catalog[key] = merged
    return catalog


def bind_catalog(args, prior=None):
    """Never infer rules from an old run. Omission is an explicit empty selection."""
    custom = args.sync_rules or args.rules
    mode = 'replace' if custom is not None else 'none'
    if args.sync_rules_mode not in (None, mode):
        raise ValueError('no implicit catalogs: --sync-rules-mode replace requires a file')
    identity = {str(custom):sha(custom)} if custom is not None else {}
    if prior is not None and (prior.get('sync_rules_mode') != mode or prior.get('sync_inputs') != identity):
        raise ValueError('sync rules changed: repeat the original --sync-rules FILE or use a fresh output root')
    args.sync_rules_mode, args.sync_rules, args.sync_inputs = mode, custom, identity


def save_catalog(args, directory):
    effective = resolve_catalog(args.sync_rules_mode, load(args.sync_rules) if args.sync_rules else None)
    dump(directory/'effective-sync-rules.json', effective)
    return effective
