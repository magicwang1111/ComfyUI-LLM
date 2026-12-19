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
    Option: class extends Element {}, console, setTimeout, clearTimeout,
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
