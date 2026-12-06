// Exercise the generated offline page without browser or package dependencies.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync(process.argv[2], 'utf8'),
    payload = JSON.parse(html.match(/id="data">([\s\S]*?)<\/script>/)[1]),
    script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];

function page(input) {
    const nodes = {};
    for (const id of ['data', 'pick', 'ids', 'prev', 'next', 'info', 'summary',
        'expand', 'collapse', 'anchors', 'fullrange', 'axis', 'range', 'flowrows', 'viewport']) {
        nodes[id] = {textContent: '', innerHTML: '', value: '', checked: id === 'anchors'};
    }
    nodes.data.textContent = JSON.stringify(input);
    vm.runInNewContext(script, {
        document: {getElementById: id => {
            assert(nodes[id], `unexpected element ${id}`);
            return nodes[id];
        }}
    }, {timeout: 10000});
    return nodes;
}

const nodes = page(payload),
    objects = request => request.flow.map(values => Object.fromEntries(
        payload.fields.map((field, i) => [field, values[i]])
    )),
    visible = () => [...nodes.flowrows.innerHTML.matchAll(/data-id="([^"]+)"/g)].map(m => m[1]);
let displayed = 0;
// The hierarchy must be acyclic and every parent precede its child even when
// native event records were emitted in the opposite order.
for (const request of payload.requests) {
    const rows = objects(request),
        visited = new Map();
    for (const row of rows) {
        if (row.parent) {
            assert(visited.has(row.parent), `${request.id}: parent follows child ${row.id}`);
            assert.equal(row.depth, visited.get(row.parent).depth + 1);
        } else {
            assert.equal(row.depth, 0);
        }
        assert(!visited.has(row.id));
        visited.set(row.id, row);
    }
}
// Sample large captures while exercising every request in small fixtures.
const stride = Math.max(1, Math.floor(payload.requests.length / 80));
for (let i = 0; i < payload.requests.length; i += stride) {
    const request = payload.requests[i],
        rows = objects(request);
    nodes.pick.value = request.id;
    nodes.pick.onchange();
    assert.equal(nodes.pick.value, request.id);
    assert.deepEqual(visible(), rows.map(row => row.id));
    assert(!/NaN|Infinity/.test(nodes.flowrows.innerHTML));
    const expanded = nodes.flowrows.innerHTML;
    nodes.collapse.onclick();
    assert.deepEqual(visible(), rows.filter(row => !row.parent).map(row => row.id));
    nodes.expand.onclick();
    assert.equal(nodes.flowrows.innerHTML, expanded);
    const parent = rows.find(row => rows.some(child => child.parent === row.id));
    if (parent) {
        nodes.flowrows.onclick({target: {closest: () => ({dataset: {toggle: parent.id}})}});
        assert(visible().includes(parent.id));
        for (const child of rows.filter(row => row.parent === parent.id)) {
            assert(!visible().includes(child.id));
        }
        nodes.expand.onclick();
    }
    nodes.anchors.checked = false;
    nodes.anchors.onchange();
    assert.deepEqual(visible(), rows.filter(row => !row.point).map(row => row.id));
    nodes.anchors.checked = true;
    nodes.anchors.onchange();
    const focused = nodes.range.textContent;
    nodes.fullrange.checked = true;
    nodes.fullrange.onchange();
    if (rows.some(row => row.shared && row.low < Math.min(
        ...rows.filter(item => !item.shared).map(item => item.low)
    ))) {
        assert.notEqual(nodes.range.textContent, focused);
    }
    nodes.fullrange.checked = false;
    nodes.fullrange.onchange();
    displayed++;
}
if (payload.requests.length > 1) {
    nodes.pick.value = payload.requests[0].id;
    nodes.pick.onchange();
    assert(nodes.prev.disabled);
    nodes.next.onclick();
    assert.equal(nodes.pick.value, payload.requests[1].id);
    assert.equal(nodes.viewport.scrollTop, 0);
    nodes.prev.onclick();
    assert.equal(nodes.pick.value, payload.requests[0].id);
}
const empty = page({fields: payload.fields, requests: []});
assert(empty.info.textContent.includes('没有'));
assert(empty.prev.disabled && empty.next.disabled);
console.log(`TIMELINE_FLOW_PASS requests=${payload.requests.length} rendered=${displayed}`);
