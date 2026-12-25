import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

class Element {
    constructor(tag) { this.tag = tag; this.style = {}; this.children = []; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    add(child) { this.children.push(child); }
}
let extension;
const calls = [];
const app = { registerExtension(value) { extension = value; } };
const api = {
    addEventListener(name, handler) { this.progress = handler; },
    removeEventListener(name, handler) { if (handler === this.progress) delete this.progress; },
    apiURL: (path) => path,
    async fetchApi(path) {
        calls.push(path);
        const id = path.split('/')[3].split('?')[0];
        return { ok: true, async json() { return {
            id, state: 'completed', children: [], events: [{ seq: 1, message: `log-${id}` }],
            result: { text: `result-${id}`, artifacts: [{ content_type: 'video/mp4', url: `/video/${id}` }] },
        }; } };
    },
};
const source = fs.readFileSync(new URL('../web/agent_task.js', import.meta.url), 'utf8')
    .replace(/^import .*;\r?\n/gm, '');
vm.runInNewContext(source, {
    app, api, document: { createElement: (tag) => new Element(tag) },
    Option: class extends Element {}, console, setTimeout, clearTimeout, AbortController,
});
class Node {
    constructor(id) { this.id = id; this.size = [300, 200]; this.properties = {}; }
    addDOMWidget(name, type, element) { this.panel = element; return {}; }
}
await extension.beforeRegisterNodeDef(Node, { name: 'ComfyUI-LLM Agent Task' });
const first = new Node(1);
const second = new Node(1); // Same canvas node ID must not mix independent tasks.
first.onNodeCreated();
second.onNodeCreated();
first.onExecuted({ agent_task_id: ['task-a'] });
second.onExecuted({ agent_task_id: ['task-b'] });
await new Promise(setImmediate);
assert.equal(first.properties.agent_task_id, 'task-a');
assert.equal(second.properties.agent_task_id, 'task-b');
assert(first.panel.children.find((el) => el.tag === 'pre').textContent.includes('log-task-a'));
assert(second.panel.children.find((el) => el.tag === 'pre').textContent.includes('log-task-b'));
const restored = new Node(7);
restored.properties.agent_task_id = 'task-a';
restored.onNodeCreated();
restored.onConfigure();
await new Promise(setImmediate);
assert(restored.panel.children.find((el) => el.tag === 'pre').textContent.includes('log-task-a'));
for (const node of [first, second, restored]) node.onRemoved();
assert.equal(calls.length, 3);
for (const [name, taskId] of [
    ['ComfyUI-LLM Agent SDK', 'sdk-task'],
    ['ComfyUI-LLM Qwen Agent', 'qwen-task'],
    ['ComfyUI-LLM Gemini 4 Agent', 'gemini-task'],
]) {
    class SDKNode {
        constructor() { this.size = [300, 200]; this.properties = {}; }
        addDOMWidget(name, type, element) { this.panel = element; return {}; }
    }
    await extension.beforeRegisterNodeDef(SDKNode, { name });
    const sdk = new SDKNode();
    sdk.type = name;
    sdk.id = 9;
    sdk.onNodeCreated();
    if (taskId === 'gemini-task') {
        api.progress({detail: {node_id: '9', event: 'text', message: 'preview'}});
        assert(sdk.panel.children.find((el) => el.tag === 'pre').textContent.includes('preview'));
    }
    sdk.onExecuted({ agent_task_id: [taskId] });
    await new Promise(setImmediate);
    assert.equal(sdk.properties.agent_task_id, taskId);
    assert(sdk.panel.children.find((el) => el.tag === 'pre').textContent.includes(`log-${taskId}`));
    if (taskId === 'gemini-task') {
        api.progress({detail: {node_id: '9', event: 'error', message: 'model unavailable'}});
        assert.equal(sdk.panel.children[0].textContent, '执行失败');
        const message = 'gemini-4-neon 暂不可用，当前账号分组暂无可用渠道。\nHTTP 503 · 请求编号 abc12345';
        api.fetchApi = async () => ({ ok: true, async json() { return {
            state: 'recovery_required', recoverable: false, error: `ValueError: ${message}`,
            children: [], events: [{seq: 1, message}],
        }; } });
        sdk._bindAgentTask('failed-task');
        await new Promise(setImmediate);
        assert.equal(sdk.panel.children[0].textContent, `执行失败 · ${message}`);
        assert.equal(sdk.panel.children.find((el) => el.tag === 'pre').textContent, '');
    }
    sdk.onRemoved();
    assert.equal(api.progress, undefined);
}
console.log('Agent frontend: task isolation, saved binding and result rendering passed');

// Deterministic one-minute workload, using the actual timer callbacks.
const timers = new Map(), listeners = {}, requests = [];
let now = 0, sequence = 0, state = 'running', httpStatus = 200, pending;
const doc = { hidden: false, hasFocus: () => true,
    addEventListener: (key, fn) => { listeners[key] = fn; } };
const context = vm.createContext({ app, document: doc, AbortController, console,
    addEventListener: (key, fn) => { listeners[key] = fn; },
    api: { fetchApi: async (url, options) => {
        requests.push({url, signal: options.signal});
        if (pending) await pending;
        return { ok: httpStatus === 200, status: httpStatus, json: async () => ({state, children: [], events: []}) };
    } },
    setTimeout(fn, ms) { timers.set(++sequence, {fn, due: now + ms}); return sequence; },
    clearTimeout(key) { timers.delete(key); },
});
vm.runInContext(source, context);
const watch = vm.runInContext('subscribe', context);
async function advance(ms) {
    await new Promise(setImmediate);
    const end = now + ms;
    while (timers.size) {
        const [key, timer] = [...timers].sort((a,b) => a[1].due - b[1].due)[0];
        if (timer.due >= end) break;
        now = timer.due; timers.delete(key); timer.fn();
        await new Promise(setImmediate);
    }
    now = end;
}
let renders = 0;
const stops = Array.from({length: 4}, () => watch('one', () => renders++));
await advance(60000);
assert.equal(requests.length, 20);
assert.equal(renders, 80);
listeners.focus(); listeners.focus();
assert.equal(requests.length, 20);
doc.hidden = true; listeners.visibilitychange();
await advance(60000);
assert.equal(requests.length, 20);
doc.hidden = false; state = 'queued'; listeners.visibilitychange();
await advance(60000);
assert.equal(requests.length, 26);
httpStatus = 503;
await advance(60000);
assert(requests.length <= 30);
httpStatus = 401;
await advance(120000);
assert.equal(timers.size, 0);
stops.forEach(stop => stop());
let release;
pending = new Promise(resolve => { release = resolve; });
const stop = watch('new', () => assert.fail('removed subscriber was notified'));
stop();
assert(requests.at(-1).signal.aborted);
release(); await advance(30000);
assert.equal(timers.size, 0);
console.log('4 panels / 1 task per minute: visible 20, hidden 0, queued 6. Backoff, 401 and unsubscribe passed.');

httpStatus = 200;
pending = new Promise(resolve => { release = resolve; });
watch('released', () => assert.fail('late update after port release'));
listeners['am-port-released']();
assert(requests.at(-1).signal.aborted);
const count = requests.length;
release(); await advance(60000);
watch('blocked', (task, lines, message) => assert(message));
listeners.focus(); listeners.online(); await advance(60000);
assert.equal(requests.length, count);
assert.equal(timers.size, 0);
console.log('Focus deduplication and port release passed.');
