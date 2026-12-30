"""Read-only, conservative semantic evidence over compiler-owned SSA facts."""
from collections import defaultdict


def classify_features(features):
    work, wait = bool(features.get('work')), bool(features.get('wait'))
    sync, io = bool(features.get('sync')), bool(features.get('io'))
    if features.get('local_nonprogress'):
        kind = 'LOCAL_NONPROGRESS'
    elif features.get('unexplained'):
        kind = 'UNRESOLVED'
    elif (work and (wait or sync)) or (wait and features.get('state_updates')):
        kind = 'MIXED'
    elif work:
        kind = 'COMPUTE'
    elif io:
        kind = 'PROGRAM_CONTROL_IO'
    elif features.get('traversal') and not features.get('wait_is_protocol'):
        kind = 'DATA_TRAVERSAL_SEARCH'
    elif wait:
        kind = 'SYNC_WAIT_CANDIDATE'
    elif sync:
        kind = 'SYNC_PROTOCOL'
    else:
        kind = 'UNRESOLVED'
    return {'type': kind, 'has_work_evidence': work,
            'has_wait_evidence': wait, 'has_sync_evidence': sync,
            'has_io_evidence': io,
            'filter_action': 'UNCHANGED_KEEP_FOR_REVIEW'}


class SSA:
    def __init__(self, statements):
        self.rows = statements
        self.by_id = {s['id']: s for s in statements}
        self.defs = {s['def']: s for s in statements if s.get('def') is not None}
        self.users = defaultdict(list)
        for statement in statements:
            for version in statement.get('uses', []):
                self.users[version].append(statement)
        self.sink_cache = {}

    def sinks(self, version):
        if version in self.sink_cache:
            return self.sink_cache[version]
        todo, seen, sinks = [version], set(), set()
        while todo:
            value = todo.pop()
            if value in seen:
                continue
            seen.add(value)
            for statement in self.users[value]:
                if statement.get('is_store') and value in statement.get('value_uses', []):
                    sinks.add(statement['id'])
                elif statement['kind'] == 'gimple_return':
                    sinks.add(statement['id'])
                elif (statement.get('def') is not None and (
                      statement['kind'] in ('gimple_assign', 'gimple_phi') or
                      (statement['kind'] == 'gimple_call' and call_contract(statement) == 'math'))):
                    # A load address is not a data-value flow through that load.
                    if not statement.get('is_load'):
                        todo.append(statement['def'])
        result = sorted(sinks)
        self.sink_cache[version] = result
        return result

    def ancestors(self, versions, stop_at_load=False):
        todo, seen = list(versions), set()
        while todo:
            value = todo.pop()
            if value in seen:
                continue
            seen.add(value)
            statement = self.defs.get(value)
            if statement and not (stop_at_load and statement.get('is_load')):
                todo.extend(statement.get('uses', []))
        return seen


def result_sinks(version, statements):
    return SSA(statements).sinks(version)


WAIT_APIS = {'pthread_cond_wait', 'pthread_cond_timedwait', 'pthread_barrier_wait',
             'pthread_join', 'sem_wait', 'sem_timedwait'}
SYNC_APIS = WAIT_APIS | {'pthread_mutex_lock', 'pthread_mutex_unlock',
    'pthread_mutex_trylock', 'pthread_mutex_init', 'pthread_mutex_destroy',
    'pthread_cond_init', 'pthread_cond_destroy', 'pthread_cond_signal',
    'pthread_cond_broadcast', 'pthread_create', 'pthread_setcancelstate',
    'pthread_spin_lock', 'pthread_spin_unlock', 'sem_post'}
MATH_APIS = {'exp', 'sqrt', 'sin', 'cos', 'tan', 'acos', 'asin', 'atan',
    'atan2', 'floor', 'ceil', 'pow', 'fmod', 'frexp', 'ldexp', 'log',
    'modf', 'fabs', 'srand48', 'drand48', 'lrand48', 'random', 'initstate',
    'setstate', '__builtin_cexpi'}
MEMORY_APIS = {'memcpy', 'memmove', 'memset', 'strcpy', 'strncpy', 'strcat'}
IO_APIS = {'printf', 'fprintf', 'sprintf', 'puts', 'putchar', 'fwrite',
    'fputc', 'fscanf', 'sscanf', 'scanf', 'fflush', 'gettimeofday',
    'strtol', 'strtod', 'strcmp', 'strcmp_eq', 'strncmp', 'strlen', 'getopt', 'fopen',
    'fclose', 'fgetc', 'getc', 'fgets', 'gets', 'perror', 'close', 'write',
    'read', 'ungetc', 'strchr', 'times', 'creat', 'open', 'vfprintf'}
CONTROL_APIS = {'exit', 'abort', 'malloc', 'calloc', 'realloc', 'free',
    '__errno_location', '__builtin_trap', '__builtin_va_start',
    '__parsec_bench_begin', '__parsec_bench_end', '__parsec_roi_begin', '__parsec_roi_end'}
INTERNAL_MATH = {'FMA', 'FNMA', 'FMS', 'FNMS', 'SQRT'}
ARITHMETIC = {'plus_expr', 'minus_expr', 'mult_expr', 'rdiv_expr',
    'trunc_div_expr', 'trunc_mod_expr', 'negate_expr', 'abs_expr', 'min_expr',
    'max_expr', 'float_expr', 'fix_trunc_expr', 'bit_and_expr', 'bit_ior_expr',
    'bit_xor_expr', 'rshift_expr', 'lshift_expr'}


def canonical_call(name):
    if name is None:
        return None
    if name.startswith('__builtin_'):
        name = name[len('__builtin_'):]
    if name.startswith('__') and name.endswith('_chk'):
        name = name[2:-4]
    if name.startswith('__') and name.endswith('_alias'):
        name = name[2:-6]
    return name


def call_contract(statement):
    if statement.get('internal_call'):
        return 'math' if statement.get('internal_name') in INTERNAL_MATH else 'unknown'
    raw = statement.get('callee')
    name = canonical_call(raw)
    if raw in WAIT_APIS:
        return 'wait'
    if raw in SYNC_APIS or (raw and raw.startswith(('__atomic_', '__sync_'))):
        return 'sync'
    if name in MATH_APIS or raw in MATH_APIS:
        return 'math'
    if name in MEMORY_APIS:
        return 'memory'
    if name in IO_APIS:
        return 'io'
    if raw in CONTROL_APIS:
        return 'control'
    return None


def local_replay(rows, ssa):
    """A volatile local poll overwritten only by a loop-invariant value."""
    local_loads = [s for s in rows if s.get('is_load') and s.get('volatile')
        and s.get('declarations') and all(d['local'] and not d['parameter']
            for d in s['declarations']) and s.get('operation') == 'var_decl']
    if not local_loads or any(s['kind'] == 'gimple_call' for s in rows):
        return False
    inside_defs = {s['def'] for s in rows if s.get('def') is not None}
    for load in local_loads:
        names = {d['name'] for d in load['declarations']}
        writes = [s for s in rows if s.get('is_store') and s.get('lhs') in names]
        if any(s['kind'] == 'gimple_assign' and not (
            (s.get('is_store') and s.get('lhs') in names) or
            (s.get('is_load') and s.get('operation') == 'var_decl' and
             s.get('rhs') in names)) for s in rows):
            continue
        if writes and all(not (ssa.ancestors(s.get('value_uses', []), True) & inside_defs)
                          for s in writes):
            return True
    return False


def intrinsic_work(rows, ssa, loop_phi_defs=None):
    """Return numerical-result and indexed-write evidence; never count control alone."""
    work = []
    for statement in rows:
        version = statement.get('def')
        numerical = (statement.get('operation') in ARITHMETIC and
                     statement.get('lhs_type') in ('real_type', 'complex_type', 'vector_type'))
        numerical |= (statement['kind'] == 'gimple_call' and call_contract(statement) == 'math')
        if numerical and version is not None:
            sinks = ssa.sinks(version)
            if sinks:
                work.append({'rule': 'NUMERICAL_VALUE_REACHES_RESULT',
                             'statement': statement['id'], 'sinks': sinks})
        if (version is not None and statement.get('lhs_type') == 'integer_type'
                and statement.get('operation') in ARITHMETIC):
            returns = [i for i in ssa.sinks(version) if ssa.by_id[i]['kind'] == 'gimple_return']
            if returns:
                work.append({'rule': 'INTEGER_VALUE_REACHES_RETURN',
                             'statement': statement['id'], 'sinks': returns})
        if statement['kind'] == 'gimple_call' and call_contract(statement) == 'memory':
            work.append({'rule': 'BULK_DATA_WRITE_API', 'statement': statement['id']})
        if statement.get('is_store') and not statement.get('volatile') and loop_phi_defs:
            # Address advancement is required; fixed lock/counter/flag stores do not qualify.
            ancestry = ssa.ancestors(statement.get('address_uses', []))
            phis = ancestry & loop_phi_defs
            if phis:
                work.append({'rule': 'ITERATION_INDEXED_DATA_WRITE',
                             'statement': statement['id'], 'index_phis': sorted(phis)})
    return work


def traversal_evidence(rows, ssa, loop_phis):
    if not loop_phis:
        return []
    conditions = [s for s in rows if s['kind'] == 'gimple_cond']
    predicate_ancestors = set().union(*(ssa.ancestors(s.get('uses', []), True)
                                       for s in conditions))
    result = []
    for load in rows:
        if not load.get('is_load'):
            continue
        address_dep = ssa.ancestors(load.get('value_uses', []), True)
        carrying = address_dep & loop_phis
        if carrying and load.get('def') in predicate_ancestors:
            result.append({'rule': 'LOOP_INDEXED_MEMORY_SEARCH',
                           'statement': load['id'], 'index_phis': sorted(carrying)})
        elif carrying and any(load.get('def') in ssa.ancestors(
                ssa.defs[p].get('uses', []), True) for p in carrying):
            result.append({'rule': 'LOAD_DRIVEN_ITERATOR',
                           'statement': load['id'], 'index_phis': sorted(carrying)})
    return result
