"""Pure intraprocedural graph structure analysis shared by SCFG/DCFG clients.

Node IDs are caller-owned sortable values (e.g. instruction PCs or block IDs).
No decoding, thread counts, binary identities, or wait/filter decisions live here.
Callers supply all admissible edges, including static paths not observed at run
time; dropping those paths could create false dominance and false natural loops.
"""
from collections import defaultdict


def adjacency(nodes, edges):
    """Build matching successor/predecessor sets; reject unknown endpoints."""
    succ = {node: set() for node in nodes}
    pred = {node: set() for node in nodes}
    for source, target in edges:
        if source not in succ or target not in pred:
            raise ValueError('edge references unknown node')
        succ[source].add(target)
        pred[target].add(source)
    return succ, pred


def postorder(nodes, succ, roots):
    """Iterative DFS, with deterministic node visitation and no recursion limit."""
    seen, order = set(), []
    for root in roots:
        if root not in nodes or root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(sorted(succ[root] & nodes)))]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                order.append(node)
                stack.pop()
            elif child not in seen:
                seen.add(child)
                stack.append((child, iter(sorted(succ[child] & nodes))))
    return order


def components(nodes, succ, pred):
    """Kosaraju SCC partition, including isolated and unreachable nodes."""
    order = postorder(nodes, succ, sorted(nodes))
    seen, result = set(), []
    for root in reversed(order):
        if root in seen:
            continue
        component, stack = set(), [root]
        seen.add(root)
        while stack:
            node = stack.pop()
            component.add(node)
            for parent in pred[node] & nodes:
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        result.append(component)
    return result


def dominators(entry, nodes, succ, pred):
    """Immediate dominators in reverse postorder; return idom and dominates().

    The entry dominates itself. Unreachable nodes have no idom and never satisfy
    the returned dominance query. The entry is a function/graph entry supplied
    by the caller, not an arbitrarily selected dynamically visited loop node.
    """
    if entry not in nodes:
        raise ValueError('graph missing valid entry')
    rpo = list(reversed(postorder(nodes, succ, [entry])))
    rank = {node: index for index, node in enumerate(rpo)}
    idom = {entry: entry}

    def intersect(left, right):
        while left != right:
            while rank[left] > rank[right]:
                left = idom[left]
            while rank[right] > rank[left]:
                right = idom[right]
        return left

    changed = True
    while changed:
        changed = False
        for node in rpo[1:]:
            parents = sorted(parent for parent in pred[node] if parent in idom)
            if not parents:
                continue
            value = parents[0]
            for parent in parents[1:]:
                value = intersect(value, parent)
            if idom.get(node) != value:
                idom[node] = value
                changed = True

    tree = defaultdict(set)
    for child, parent in idom.items():
        if child != parent:
            tree[parent].add(child)
    clock, start, end = 0, {}, {}
    stack = [(entry, False)]
    while stack:
        node, closing = stack.pop()
        if closing:
            end[node] = clock
            clock += 1
        else:
            start[node] = clock
            clock += 1
            stack.append((node, True))
            stack.extend((child, False) for child in sorted(tree[node], reverse=True))

    def dominates(left, right):
        return (left in start and right in start and start[left] <= start[right]
                and end[right] <= end[left])

    return idom, dominates


def natural_loops(entry, nodes, succ, pred, *, dominance=None):
    """Group all dominance backedges by header and reverse-collect their bodies."""
    idom, dominates = dominance if dominance is not None else dominators(entry, nodes, succ, pred)
    reachable = set(idom)
    headers = defaultdict(list)
    for source in sorted(reachable):
        for target in sorted(succ[source] & reachable):
            if dominates(target, source):
                headers[target].append(source)
    loops = []
    for header, latches in sorted(headers.items()):
        body, stack = {header}, list(latches)
        while stack:
            node = stack.pop()
            if node in body:
                continue
            if not dominates(header, node):
                raise ValueError('invalid natural loop predecessor')
            body.add(node)
            stack.extend((pred[node] & reachable) - body)
        loops.append({
            'header': header, 'body': sorted(body), 'latches': sorted(latches),
            'entry_edges': [{'src': a, 'dst': b} for b in sorted(body) for a in sorted(pred[b] - body)],
            'exit_edges': [{'src': a, 'dst': b} for a in sorted(body) for b in sorted(succ[a] - body)],
        })
    return loops


def loop_nesting(loops):
    """Attach parent/children header IDs and blocks not owned by descendants."""
    bodies = {loop['header']: set(loop['body']) for loop in loops}
    by_header = {loop['header']: loop for loop in loops}
    for loop in loops:
        loop.update(parent=None, children=[])
    for loop in loops:
        body = bodies[loop['header']]
        parents = [other for other in loops if body < bodies[other['header']]]
        if parents:
            parent = min(parents, key=lambda other: (len(other['body']), other['header']))
            loop['parent'] = parent['header']
            by_header[parent['header']]['children'].append(loop['header'])
        descendants = set()
        for other in loops:
            if bodies[other['header']] < body:
                descendants.update(bodies[other['header']])
        loop['own_blocks'] = sorted(body - descendants)
    return loops


def irreducible_regions(entry, reachable, succ, pred, dominates):
    """Expose nested multi-entry SCCs by stripping single-entry loop headers."""
    regions, pending = [], [reachable]
    while pending:
        subset = pending.pop()
        for component in components(subset, succ, pred):
            cyclic = len(component) > 1 or any(node in succ[node] for node in component)
            if not cyclic:
                continue
            starts = {node for node in component if pred[node] - component}
            if entry in component:
                starts.add(entry)
            if len(starts) == 1:
                head = next(iter(starts))
                if all(dominates(head, node) for node in component):
                    if component - {head}:
                        pending.append(component - {head})
                    continue
            regions.append({'body': sorted(component), 'entries': sorted(starts)})
    return regions


def analyze_function(entry, nodes, succ, pred):
    """Return topology only. Semantic labels and dynamic counts belong to callers."""
    dominance = dominators(entry, nodes, succ, pred)
    reachable = set(dominance[0])
    loops = loop_nesting(natural_loops(entry, nodes, succ, pred, dominance=dominance))
    return {'loops': loops, 'unreachable': sorted(nodes - reachable),
            'irreducible_cycles': irreducible_regions(entry, reachable, succ, pred, dominance[1])}
