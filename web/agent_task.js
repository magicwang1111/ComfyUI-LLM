import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";

const NODES = new Set(["ComfyUI-LLM Agent Task", "ComfyUI-LLM Gemini 4 Agent", "ComfyUI-LLM Qwen Agent", "ComfyUI-LLM Agent SDK"]);
const BASE = "/llm/agent-tasks";
const LABELS = {
    staged: "正在保存工作流",
    queued: "排队中", running: "Agent 执行中", delivering: "结果交付中",
    completed: "已完成", failed: "失败", cancel_requested: "正在取消",
    cancelled: "已取消", recovery_required: "执行中断，待恢复",
};
const TERMINAL = new Set(["completed", "failed", "cancelled", "recovery_required"]);

async function request(path, options) {
    const response = await api.fetchApi(path, { cache: "no-store", ...options });
    if (!response.ok) throw Object.assign(new Error(`HTTP ${response.status}`), { status: response.status });
    return response.json();
}

// Share only live subscriptions in this document. No task data crosses account or tab boundaries.
const subscriptions = new Map();
const paused = () => document.hidden || globalThis.navigator?.onLine === false;
const hasActiveChild = task => task.children.some(c => ["queued", "running", "waiting"].includes(c.state));

let released = false;
function dispose(id, sub) {
    if (subscriptions.get(id) !== sub) return;
    subscriptions.delete(id);
    clearTimeout(sub.timer);
    sub.controller?.abort();
    sub.listeners.clear();
    sub.task = null;
    sub.lines = [];
}
globalThis.addEventListener?.("am-port-released", () => {
    released = true;
    for (const [id, sub] of subscriptions) dispose(id, sub);
});

function subscribe(id, render) {
    if (released) {
        render(null, [], "端口已释放，请切换端口查看任务");
        return () => {};
    }
    let sub = subscriptions.get(id);
    if (!sub) {
        sub = { listeners: new Set(), after: 0, lines: [], failures: 0 };
        subscriptions.set(id, sub);
    }
    sub.listeners.add(render);
    if (sub.task) render(sub.task, sub.lines);
    if (!sub.busy && !sub.timer) void poll(id, sub);
    return () => {
        sub.listeners.delete(render);
        if (!sub.listeners.size) dispose(id, sub);
    };
}

async function poll(id, sub) {
    if (sub.busy || paused() || subscriptions.get(id) !== sub) return;
    clearTimeout(sub.timer);
    sub.timer = null;
    sub.busy = true;
    sub.controller = new AbortController();
    const timeout = setTimeout(() => sub.controller.abort(), 15000);
    let delay;
    try {
        const task = await request(`${BASE}/${encodeURIComponent(id)}?after=${sub.after}`, { signal: sub.controller.signal });
        if (subscriptions.get(id) !== sub) return;
        sub.task = task;
        sub.failures = 0;
        for (const event of task.events || []) {
            if (event.seq <= sub.after) continue;
            sub.after = event.seq;
            sub.lines.push(event.message || event.event || "");
        }
        sub.lines = sub.lines.slice(-151);
        for (const render of sub.listeners) render(task, sub.lines);
        if (task.events?.length === 200) delay = 100;
        else if (!TERMINAL.has(task.state) || hasActiveChild(task)) {
            delay = task.state === "queued" ? 10000 : 3000;
            sub.unfocused = document.hasFocus?.() === false;
            if (sub.unfocused) delay = 30000;
        }
    } catch (error) {
        if (subscriptions.get(id) !== sub) return;
        const stop = [401, 403, 404].includes(error.status);
        const message = stop ? (error.status === 404 ? "任务不存在或无权查看" : "请检查登录状态和任务权限")
            : "状态暂时不可用，正在重连，请勿重复提交";
        for (const render of sub.listeners) render(null, [], `${message}（${error.message}）`);
        if (!stop) delay = Math.min(60000, 3000 * 2 ** ++sub.failures) * (0.9 + Math.random() * 0.1);
    } finally {
        clearTimeout(timeout);
        sub.busy = false;
        sub.controller = null;
        if (subscriptions.get(id) === sub) {
            if (delay == null) dispose(id, sub);
            else if (!paused()) sub.timer = setTimeout(() => poll(id, sub), delay);
        }
    }
}

function syncVisible() {
    for (const [id, sub] of subscriptions) {
        clearTimeout(sub.timer);
        sub.timer = null;
        if (!paused()) void poll(id, sub);
    }
}
document.addEventListener?.("visibilitychange", syncVisible);
globalThis.addEventListener?.("online", syncVisible);
globalThis.addEventListener?.("offline", syncVisible);
globalThis.addEventListener?.("focus", () => {
    for (const [id, sub] of subscriptions) {
        if (sub.unfocused && !sub.failures) void poll(id, sub);
    }
});

function installPanel(node) {
    const panel = document.createElement("div");
    panel.style.cssText = "padding:8px;background:#171717;color:#ddd;height:350px;overflow:auto;box-sizing:border-box";
    const status = document.createElement("div");
    status.style.cssText = "white-space:pre-wrap;overflow-wrap:anywhere";
    status.textContent = "运行工作流以提交独立 Agent 任务";
    const log = document.createElement("pre");
    log.style.cssText = "white-space:pre-wrap;font:13px/1.6 monospace";
    const results = document.createElement("div");
    function releasePreviews() {
        for (const video of results.querySelectorAll?.('video') || []) {
            video.pause();
            video.removeAttribute('src');
            video.load();
        }
        results.replaceChildren();
    }
    node._releaseAgentPreviews = releasePreviews;
    const cancel = document.createElement("button");
    cancel.textContent = "取消任务";
    cancel.disabled = true;
    let cancelling = false;
    cancel.onclick = async () => {
        const id = node.properties?.agent_task_id;
        if (!id || cancelling) return;
        const binding = node._stopAgentTask;
        cancelling = cancel.disabled = true;
        try {
            await request(`${BASE}/${encodeURIComponent(id)}/cancel`, { method: "POST", signal: AbortSignal.timeout(30000) });
            if (binding === node._stopAgentTask) status.textContent = "已请求取消，已开始的视频可能继续生成。";
        } catch (error) {
            if (binding === node._stopAgentTask) {
                status.textContent = `取消结果待确认，请查看最新状态（${error.message}）`;
                cancel.disabled = false;
            }
        } finally { if (binding === node._stopAgentTask) cancelling = false; }
    };
    const history = document.createElement("select");
    const recover = document.createElement("button");
    recover.textContent = "恢复已有视频／交付";
    recover.hidden = true;
    recover.onclick = async () => {
        const id = node.properties?.agent_task_id;
        if (!id || recover.disabled) return;
        const binding = node._stopAgentTask;
        recover.disabled = true;
        try {
            await request(`${BASE}/${encodeURIComponent(id)}/recover`, { method: "POST", signal: AbortSignal.timeout(30000) });
            if (binding === node._stopAgentTask) node._bindAgentTask(id);
        } catch (error) {
            if (binding === node._stopAgentTask) {
                recover.disabled = false;
                status.textContent = `恢复结果待确认，请查看任务历史（${error.message}）`;
            }
        }
    };
    history.style.maxWidth = "100%";
    const refresh = document.createElement("button");
    refresh.textContent = "任务历史";
    let before = null;
    async function loadHistory(append) {
        if (refresh.disabled) return;
        refresh.disabled = history.disabled = true;
        try {
            const cursor = append && before ? `&before=${encodeURIComponent(before)}` : "";
            const page = await request(`${BASE}?summary=1${cursor}`, { signal: AbortSignal.timeout(15000) });
            // Older instances return the original list during rolling upgrades.
            const tasks = Array.isArray(page) ? page : page.items;
            if (!append) history.replaceChildren(new Option("选择要查看的任务", ""));
            else history.lastElementChild?.remove();
            const known = new Set(Array.from(history.options, option => option.value));
            for (const task of tasks) {
                if (!known.has(task.id)) history.add(new Option(`${new Date(task.created * 1000).toLocaleString()} ${LABELS[task.state] || task.state} ${task.id.slice(0, 8)}`, task.id));
            }
            before = page.next || null;
            if (before) history.add(new Option("加载更早的任务…", "more"));
            history.value = "";
        } catch (error) { status.textContent = `历史加载失败：${error.message}`; }
        finally { refresh.disabled = history.disabled = false; }
    }
    refresh.onclick = () => loadHistory(false);
    history.onchange = () => {
        if (history.value === "more") { history.value = ""; return loadHistory(true); }
        if (history.value) node._bindAgentTask(history.value);
    };
    panel.append(status, cancel, recover, refresh, history, log, results);
    const widget = node.addDOMWidget("agent_task_status", "AGENT_TASK_STATUS", panel, {
        getValue: () => "", setValue: () => {},
    });
    widget.computeSize = (width) => [width, 370];
    widget.serializeValue = () => undefined;
    node.size[0] = Math.max(node.size[0], 620);
    if (node.type === "ComfyUI-LLM Gemini 4 Agent") {
        node._geminiProgress = ({ detail }) => {
            if (String(detail.node_id) !== String(node.id)) return;
            if (detail.event === "reset") {
                log.textContent = "";
                releasePreviews();
            }
            status.textContent = detail.event === "error" ? "执行失败" : detail.event === "completed" ? "已完成" : "Agent 执行中";
            log.textContent = `${log.textContent || ""}${detail.message || ""}\n`.slice(-16000);
            panel.scrollTop = panel.scrollHeight;
        };
        api.addEventListener("comfyui-llm-agent-progress", node._geminiProgress);
    }
    node._bindAgentTask = (id) => {
        node.properties ||= {};
        node.properties.agent_task_id = id;
        node._stopAgentTask?.();
        let rendered = false;
        log.textContent = "";
        releasePreviews();
        cancelling = recover.disabled = false;
        cancel.disabled = true;
        recover.hidden = true;
        status.textContent = "正在同步任务状态";
        node._stopAgentTask = subscribe(id, (task, lines, message) => {
            if (!task) {
                status.textContent = message;
                return;
            }
            const children = task.children.map((child) => `${child.prompt_id.slice(0, 8)}：${child.state}`).join("；");
            const error = (task.error || "").replace(/^(?:ValueError:\s*)+/, "");
            const label = task.state === "recovery_required" && task.recoverable === false && error
                ? "执行失败" : LABELS[task.state] || task.state;
            status.textContent = `${label}${children ? ` · 视频 ${children}` : ""}${error ? ` · ${error}` : ""}`;
            const visible = error && lines.at(-1) === error ? lines.slice(0, -1) : lines;
            log.textContent = visible.slice(-150).join("\n");
            const childrenActive = hasActiveChild(task);
            cancel.disabled = cancelling || task.state === "cancel_requested" || (TERMINAL.has(task.state) && !childrenActive);
            recover.hidden = !task.recoverable;
            if (task.result && !rendered) {
                rendered = true;
                const text = document.createElement("pre");
                text.style.whiteSpace = "pre-wrap";
                text.textContent = `${task.result.text || ""}\n${task.result.cost || ""}`;
                results.append(text);
                for (const artifact of task.result.artifacts || []) {
                    const url = api.apiURL(artifact.url);
                    if (artifact.content_type?.startsWith("video/")) {
                        const video = document.createElement("video");
                        video.preload = "none";
                        video.controls = true;
                        video.src = url;
                        video.style.width = "100%";
                        results.append(video);
                    } else if (artifact.content_type?.startsWith("image/")) {
                        const img = document.createElement("img");
                        img.loading = "lazy";
                        img.decoding = "async";
                        img.src = url;
                        img.style.maxWidth = "100%";
                        results.append(img);
                    }
                }
            }
        });
    };
}

app.registerExtension({
    name: "ComfyUI-LLM.AgentTask",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (!NODES.has(nodeData.name)) return;
        const created = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const result = created?.apply(this, arguments);
            installPanel(this);
            return result;
        };
        const executed = nodeType.prototype.onExecuted;
        nodeType.prototype.onExecuted = function (message) {
            executed?.apply(this, arguments);
            const id = message?.agent_task_id?.[0];
            if (id) this._bindAgentTask(id);
        };
        const configured = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function () {
            const result = configured?.apply(this, arguments);
            const id = this.properties?.agent_task_id;
            if (id) this._bindAgentTask(id);
            return result;
        };
        const removed = nodeType.prototype.onRemoved;
        nodeType.prototype.onRemoved = function () {
            if (this._geminiProgress) api.removeEventListener("comfyui-llm-agent-progress", this._geminiProgress);
            this._stopAgentTask?.();
            this._stopAgentTask = null;
            this._releaseAgentPreviews?.();
            return removed?.apply(this, arguments);
        };
    },
});
