import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";

const LEGACY_OUTPUTS = new Set(["output_path", "artifacts_json", "state_json"]);
const AGENT_NODE_NAME = "ComfyUI-LLM Agent SDK";

function skillOptionsFromNodeInfo(payload) {
    const input = payload?.[AGENT_NODE_NAME]?.input?.required?.skill_override;
    if (!Array.isArray(input)) {
        return [];
    }
    if (Array.isArray(input[0])) {
        return input[0];
    }
    if (input[0] === "COMBO" && Array.isArray(input[1]?.options)) {
        return input[1].options;
    }
    return [];
}

async function refreshSkillOptions(node) {
    const widget = node.widgets?.find((item) => item.name === "skill_override");
    if (!widget) {
        return;
    }
    const refreshId = (node._skillOptionsRefreshId || 0) + 1;
    node._skillOptionsRefreshId = refreshId;
    const response = await api.fetchApi(
        `/object_info/${encodeURIComponent(AGENT_NODE_NAME)}`,
        { cache: "no-store" },
    );
    if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
    }
    const options = skillOptionsFromNodeInfo(await response.json());
    if (!options.length || node._skillOptionsRefreshId !== refreshId) {
        return;
    }
    widget.options ||= {};
    widget.options.values = [...options];
    if (!options.includes(widget.value)) {
        widget.value = options[0];
        widget.callback?.(widget.value);
    }
    node.setDirtyCanvas?.(true, true);
}

function scheduleSkillOptionsRefresh(node) {
    void refreshSkillOptions(node).catch((error) => {
        console.warn("[ComfyUI-LLM] Failed to refresh Skill options:", error);
    });
}

// Keep widget order and values intact for previously saved workflows.
const INTERNAL_WIDGETS = new Set(["output_dir", "input_path", "publish_to_oss", "video_fps"]);

function hideInternalWidgets(node) {
    for (const widget of node.widgets ?? []) {
        if (!INTERNAL_WIDGETS.has(widget.name)) continue;
        widget.hidden = true;
        widget.computeSize = () => [0, -4];
        widget.draw = () => {};
    }
}

function removeLegacyOutputs(node) {
    for (let index = (node.outputs?.length || 0) - 1; index >= 0; index -= 1) {
        if (LEGACY_OUTPUTS.has(node.outputs[index]?.name)) {
            node.removeOutput(index);
        }
    }
    if (!node.outputs?.some((output) => output.name === "video")) {
        node.addOutput("video", "VIDEO");
    }
    node.setDirtyCanvas?.(true, true);
}

app.registerExtension({
    name: "ComfyUI-LLM.AgentSDK",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (![AGENT_NODE_NAME, "ComfyUI-LLM Gemini 4 Agent", "ComfyUI-LLM Qwen Agent"].includes(nodeData.name)) {
            return;
        }

        const originalOnNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const result = originalOnNodeCreated?.apply(this, arguments);
            hideInternalWidgets(this);
            removeLegacyOutputs(this);
            scheduleSkillOptionsRefresh(this);
            return result;
        };

        const originalOnConfigure = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function () {
            const result = originalOnConfigure?.apply(this, arguments);
            hideInternalWidgets(this);
            removeLegacyOutputs(this);
            scheduleSkillOptionsRefresh(this);
            return result;
        };
    },
});
