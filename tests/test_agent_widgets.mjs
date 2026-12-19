import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

let extension;
const source = fs.readFileSync(new URL("../web/agent_node.js", import.meta.url), "utf8")
    .replace(/^import .*;\r?\n/gm, "");
vm.runInNewContext(source, {
    app: { registerExtension(value) { extension = value; } },
    api: { async fetchApi() { return { ok: true, json: async () => ({}) }; } },
    console,
});

for (const type of ["ComfyUI-LLM Agent SDK", "ComfyUI-LLM Gemini 4 Agent", "ComfyUI-LLM Qwen Agent"]) {
    const names = ["prompt", "agent_model", "skill_override", "image_model", "thinking_level",
        "output_dir", "max_agent_turns", "publish_to_oss"];
    const internal = new Set(["output_dir", "input_path", "publish_to_oss"]);
    if (type.endsWith("Qwen Agent")) {
        names.push("video_fps");
        internal.add("video_fps");
    }
    names.push("input_path");
    class Node {
        outputs = [{ name: "video" }];
        onConfigure(values) {
            this.widgets = names.map((name, i) => ({ name, value: values[i] }));
        }
        onNodeCreated() { this.widgets = names.map(name => ({ name, value: name })); }
    }
    await extension.beforeRegisterNodeDef(Node, { name: type });
    const node = new Node();
    node.onNodeCreated();
    function check(values) {
        assert.deepEqual(node.widgets.map(w => w.value), values);
        for (const widget of node.widgets) {
            assert.equal(Boolean(widget.hidden), internal.has(widget.name));
            if (widget.hidden) assert.equal(widget.computeSize()[1], -4);
        }
    }
    check(names);
    const saved = names.map((_, index) => index);
    node.onConfigure(saved);
    check(saved);
    if (!type.endsWith("Qwen Agent")) continue;
    const dir = new URL("../workflow/drama_20261215/", import.meta.url);
    const files = fs.readdirSync(dir).filter(file => file.endsWith(".json"));
    assert.equal(files.length, 8);
    for (const file of files) {
        const graph = JSON.parse(fs.readFileSync(new URL(file, dir), "utf8"));
        const values = graph.nodes.find(n => n.type === type).widgets_values;
        node.onConfigure(values);
        check(values);
        assert.equal(node.widgets.find(w => w.name === "agent_model").value, "qwen4-max");
        assert.equal(node.widgets.find(w => w.name === "video_fps").value, 0);
        assert.equal(node.widgets.find(w => w.name === "publish_to_oss").value, false);
    }
}
