import asyncio
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import numpy as np
from PIL import Image

from _loader import ensure_package_loaded, import_module

nodes = import_module("nodes")


class FakeClient:
    def __init__(self):
        self.calls = []
        self.closed = False

    async def generate(self, provider, path, payload):
        self.calls.append((provider, path, payload))
        if provider == "claude":
            return {"content": [{"type": "text", "text": "final"}]}
        if provider == "qwen":
            return {"output": {"choices": [{"message": {"content": "final"}}]}}
        if provider == "gemini":
            return {
                "candidates": [
                    {"content": {"parts": [{"text": "final"}]}}
                ]
            }
        return {
            "choices": [{"message": {"content": "final"}}],
            "usage": {
                "prompt_tokens": 1_000,
                "completion_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 200},
            },
        }

    async def close(self):
        self.closed = True


class FakeAgentWorkerClient:
    def __init__(self, *args, **kwargs):
        pass

    async def run(self, job, work_dir, on_event=None, task_environment=None):
        artifact_store = import_module("artifact_store")
        store = artifact_store.LocalArtifactStore(
            job["output_root"],
            job_id=job["job_id"],
            job_dir=job["job_dir"],
            flat_outputs=bool(job.get("flat_outputs")),
        )
        if on_event:
            on_event({"event": "status", "message": "test progress"})
        path = store.output_path("result.png")
        Image.new("RGB", (8, 6), "red").save(path)
        record = store.add(path, width=8, height=6)
        return {
            "status": "completed",
            "route": {
                "skill_name": "fashion-design-analysis",
                "mode": "auto",
                "confidence": 0.95,
                "input_roles": [],
                "missing_inputs": [],
                "reason": "test",
                "needs_input": False,
            },
            "text": "完成",
            "events": [{"event": "status", "message": "test progress"}],
            "usage": {
                "model": "gpt-5.5",
                "currency": "USD",
                "estimated_cost_usd": 0.0123,
                "input_tokens": 1_000,
                "cached_input_tokens": 200,
                "output_tokens": 100,
                "request_count": 2,
            },
            "artifacts": [record.disk_dict()],
        }


class FakeTextAgentWorkerClient:
    def __init__(self, *args, **kwargs):
        pass

    async def run(self, job, work_dir, on_event=None, task_environment=None):
        return {
            "status": "completed",
            "route": {
                "skill_name": "world-buyer",
                "mode": "text-only",
                "confidence": 1.0,
                "input_roles": [],
                "missing_inputs": [],
                "reason": "explicit text-only request",
                "needs_input": False,
            },
            "text": "纯文字买手分析",
            "events": [{"event": "agent_completed"}],
            "usage": {
                "model": "gpt-5.5",
                "currency": "USD",
                "estimated_cost_usd": 0.004,
                "input_tokens": 500,
                "cached_input_tokens": 0,
                "output_tokens": 50,
                "request_count": 1,
            },
            "artifacts": [],
        }


class CapturingAgentWorkerClient(FakeAgentWorkerClient):
    last_job = None

    async def run(self, job, work_dir, on_event=None, task_environment=None):
        type(self).last_job = job
        return await super().run(job, work_dir, on_event=on_event, task_environment=task_environment)


class NodeTests(unittest.TestCase):
    def test_qwen_exhausted_service_retries_show_guidance_and_close_client(self):
        llm = import_module("llm")
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(503, json={"code": 4007, "message": "", "data": None})

        async def run():
            client = llm.VapeurLLMClient("secret", max_retries=1, retry_delay=0, transport=httpx.MockTransport(handler))
            with patch.object(nodes, "create_runtime_client", return_value=client):
                with self.assertRaises(ValueError) as raised:
                    await nodes.QwenLLMNode().generate(
                        model="qwen3.8-flash", system_prompt="", user_prompt="describe",
                        image=np.zeros((1, 2, 2, 3), dtype=np.float32),
                    )
            message = str(raised.exception)
            self.assertIn("503", message)
            self.assertIn("4007", message)
            self.assertIn("after 2 attempt(s)", message)
            self.assertIn("请稍后重试", message)
            self.assertNotIn("secret", message)
            self.assertEqual(len(calls), 2)
            self.assertTrue(client._client.is_closed)

        asyncio.run(run())

    def test_api_guidance_preserves_billing_and_permission_reasons(self):
        llm = import_module("llm")
        for status, code, message in (
            (403, "insufficient_balance", "Insufficient balance"),
            (403, "account_overdue", "Forbidden"),
            (403, "permission_denied", "Model access denied"),
            (429, "insufficient_quota", "Quota exhausted"),
        ):
            with self.subTest(status=status, code=code):
                response = httpx.Response(status, json={"error": {"code": code, "message": message}})
                error = llm.VapeurAPIError(status, llm._error_message(response))
                displayed = str(nodes._api_guidance(error))
                self.assertIn(code, displayed)
                self.assertIn(message, displayed)

    def test_progress_events_are_sent_and_sensitive_details_are_filtered(self):
        sent = []
        prompt_server = SimpleNamespace(
            instance=SimpleNamespace(send_sync=lambda name, payload: sent.append((name, payload)))
        )
        terminal = io.StringIO()
        with (
            patch.dict(sys.modules, {"server": SimpleNamespace(PromptServer=prompt_server)}),
            redirect_stdout(terminal),
        ):
            nodes._send_agent_progress(
                42,
                {
                    "event": "tool_start",
                    "message": "正在生成",
                    "tool": "generate_image",
                    "path": "D:/secret/file.png",
                },
            )
        self.assertEqual(sent[0][0], nodes.AGENT_PROGRESS_EVENT)
        self.assertEqual(sent[0][1]["node_id"], "42")
        self.assertNotIn("path", sent[0][1])
        self.assertIn("[ComfyUI-LLM Agent][tool_start] 正在生成", terminal.getvalue())
        self.assertNotIn("D:/secret", terminal.getvalue())

    def test_all_nodes_are_registered(self):
        package = ensure_package_loaded()
        self.assertEqual(
            set(package.NODE_CLASS_MAPPINGS),
            {
                "ComfyUI-LLM GPT",
                "ComfyUI-LLM Claude",
                "ComfyUI-LLM Gemini",
                "ComfyUI-LLM DeepSeek",
                "ComfyUI-LLM Qwen",
                "ComfyUI-LLM Qwen Bailian",
                "ComfyUI-LLM Bailian ASR",
                "ComfyUI-LLM Agent SDK",
                "ComfyUI-LLM Qwen Agent",
                "ComfyUI-LLM Gemini 4 Agent",
                "ComfyUI-LLM Agent Task",
                "ComfyUI-LLM Video Output",
                "ComfyUI-LLM Skill Prompt",
                "ComfyUI-LLM Video Info",
                "ComfyUI-LLM Split Segments",
                "ComfyUI-LLM Concat Video Files",
                "ComfyUI-LLM Timestamp Concat",
            },
        )
        self.assertEqual(
            package.NODE_DISPLAY_NAME_MAPPINGS["ComfyUI-LLM Agent SDK"],
            "ComfyUI-LLM Agent Node",
        )

    def test_agent_node_has_stable_contract(self):
        inputs = nodes.AgentSDKNode.INPUT_TYPES()
        model_input = inputs["required"]["agent_model"]
        model_options = model_input[1]["options"] if model_input[0] == "COMBO" else model_input[0]
        self.assertEqual(model_options, [
            "gpt-6-astra", "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol",
            "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-sol", "gpt-6-luna",
            "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5", "gpt-5.4", "gpt-5.4-mini",
        ])
        self.assertEqual(model_input[1]["default"], "gpt-6-astra")
        self.assertIn("prompt", inputs["required"])
        self.assertIn("skill_override", inputs["required"])
        self.assertIn("images", inputs["optional"])
        if nodes.io is not None:
            self.assertIn("reference_images", inputs["optional"])
        self.assertNotIn("resume_state", inputs["optional"])
        self.assertIn(inputs["hidden"]["unique_id"], {"UNIQUE_ID", ("UNIQUE_ID",)})
        image_model_input = inputs["required"]["image_model"]
        image_model_options = (
            image_model_input[1]["options"]
            if image_model_input[0] == "COMBO"
            else image_model_input[0]
        )
        self.assertEqual(image_model_options, ["gpt-image-2", "bananapro"])
        self.assertTrue(inputs["required"]["publish_to_oss"][1]["default"])
        skill_input = inputs["required"]["skill_override"]
        skill_options = skill_input[1]["options"] if skill_input[0] == "COMBO" else skill_input[0]
        self.assertEqual(skill_options[0], "自动选择")
        self.assertIn("批量AI换装", skill_options)
        self.assertEqual(
            tuple(nodes.AgentSDKNode.RETURN_NAMES),
            ("images", "text", "video"),
        )

    def test_agent_skill_options_only_include_live_registry_entries(self):
        registry = SimpleNamespace(names=lambda: ["world-buyer"])
        with patch.object(nodes, "SkillRegistry", return_value=registry):
            inputs = nodes.AgentSDKNode.INPUT_TYPES()

        skill_input = inputs["required"]["skill_override"]
        skill_options = skill_input[1]["options"] if skill_input[0] == "COMBO" else skill_input[0]
        self.assertEqual(skill_options, ["自动选择", "世界服装买手"])
        self.assertNotIn("fashion-model-outfit-swap", skill_options)
        self.assertNotIn("multi-view-fashion-shoot", skill_options)

    def test_only_vision_nodes_have_image_input(self):
        for cls in (
            nodes.GPTLLMNode,
            nodes.ClaudeLLMNode,
            nodes.GeminiLLMNode,
            nodes.QwenLLMNode,
        ):
            self.assertIn("image", cls.INPUT_TYPES()["optional"])
        self.assertNotIn("optional", nodes.DeepSeekLLMNode.INPUT_TYPES())

    def test_qwen_node_generates_without_thinking_input(self):
        inputs = nodes.QwenLLMNode.INPUT_TYPES()
        self.assertNotIn("thinking_level", inputs["required"])
        self.assertEqual(len(inputs["required"]["model"][0]), 16)
        self.assertEqual(inputs["required"]["model"][1]["default"], "qwen3.7-max")
        client = FakeClient()
        with patch.object(nodes, "create_runtime_client", return_value=client):
            text, raw = asyncio.run(nodes.QwenLLMNode().generate(
                model="qwen3.7-max", system_prompt="system", user_prompt="rewrite",
                image=np.zeros((1, 2, 2, 3), dtype=np.float32),
            ))
        self.assertEqual(text, "final")
        self.assertIn("output", json.loads(raw))
        self.assertEqual(client.calls[0][0], "qwen")
        self.assertEqual(client.calls[0][1], "/v1/chat/completions")
        self.assertTrue(client.closed)

    def test_chinese_skill_labels_map_to_runtime_names(self):
        self.assertEqual(nodes._skill_value("批量AI换装"), "batch-ai-tryon")
        self.assertEqual(nodes._skill_value("自动选择"), "auto")
        self.assertEqual(nodes._skill_value("world-buyer"), "world-buyer")

    def test_node_returns_final_text_and_json(self):
        client = FakeClient()
        with patch.object(nodes, "create_runtime_client", return_value=client):
            node_result = asyncio.run(
                nodes.GPTLLMNode().generate(
                    model="gpt-5.5",
                    thinking_level="medium",
                    system_prompt="system",
                    user_prompt="rewrite",
                )
            )
        text, raw = node_result["result"]
        estimated_cost = node_result["ui"]["llm_cost"][0]
        self.assertEqual(text, "final")
        self.assertIn('"content": "final"', raw)
        self.assertEqual(
            estimated_cost,
            "本次费用（预估）：$0.007100\n"
            "输入 1,000 · 缓存 200 · 输出 100 tokens",
        )
        self.assertTrue(client.closed)
        self.assertEqual(client.calls[0][1], "/v1/chat/completions")

    def test_agent_legacy_execution_returns_cost_as_ui_only(self):
        node = nodes.AgentSDKNode()
        with patch.object(
            node,
            "run_agent",
            AsyncMock(return_value=("images", "text", "cost summary", [], [])),
        ):
            node_result = asyncio.run(node.execute_legacy())

        self.assertEqual(node_result["result"], ("images", "text", []))
        self.assertEqual(node_result["ui"]["llm_cost"], ["cost summary"])
        self.assertEqual(node_result["ui"]["agent_progress"], [])

    def test_agent_progress_payload_is_sanitized_for_ui_replay(self):
        event = {
            "event": "reasoning_summary",
            "message": "推理摘要",
            "tool": "inspect_generated_image",
            "path": "D:/secret/file.png",
        }
        self.assertEqual(
            nodes._sanitize_agent_progress(event),
            {
                "event": "reasoning_summary",
                "message": "推理摘要",
                "tool": "inspect_generated_image",
            },
        )

    def test_agent_node_returns_artifacts_and_state(self):
        class ImmutableAgentSDKNode(nodes.AgentSDKNode):
            def __setattr__(self, name, value):
                raise AttributeError(f"Cannot set attribute {name!r} on immutable instance")

        with tempfile.TemporaryDirectory() as temp:
            config = {
                "allowed_output_roots": [temp],
                "oss_enabled": False,
            }
            with (
                patch.object(nodes, "load_config", return_value=config),
                patch.object(
                    nodes,
                    "resolve_runtime_config",
                    return_value={
                        "api_key": "test",
                        "timeout": 10,
                        "max_retries": 0,
                        "retry_delay": 0,
                    },
                ),
                patch.object(nodes, "AgentWorkerClient", FakeAgentWorkerClient),
            ):
                node = ImmutableAgentSDKNode()
                result = asyncio.run(
                    node.run_agent(
                        prompt="设计一件外套",
                        agent_model="gpt-5.5",
                        skill_override="auto",
                        image_model="auto",
                        thinking_level="medium",
                        output_dir=temp,
                        max_agent_turns=12,
                        publish_to_oss=False,
                    )
                )
            artifacts_path = next(Path(temp).rglob("artifacts.json"))
            state_path = artifacts_path.with_name("state.json")
            artifact_data = json.loads(artifacts_path.read_text("utf-8"))
            state_data = json.loads(state_path.read_text("utf-8"))
            artifacts_share_output_dir = Path(artifact_data[0]["path"]).parent.samefile(
                artifacts_path.parent
            )
        images, text, estimated_cost, agent_progress, videos = result
        self.assertEqual(videos, [])
        self.assertEqual(text, "完成")
        self.assertIn("$0.012300", estimated_cost)
        self.assertIn("不含生图", estimated_cost)
        self.assertEqual(artifact_data[0]["width"], 8)
        self.assertNotIn("signed_url", artifact_data[0])
        self.assertTrue(artifacts_share_output_dir)
        self.assertEqual(state_data["status"], "completed")
        self.assertEqual(state_data["delivery_mode"], "image")
        self.assertEqual(tuple(images.shape), (1, 6, 8, 3))
        self.assertEqual(
            agent_progress,
            [{"event": "status", "message": "test progress"}],
        )

    def test_dynamic_inputs_preserve_dimensions_and_image_zero_sets_size_reference(self):
        with tempfile.TemporaryDirectory() as temp:
            config = {"allowed_output_roots": [temp], "oss_enabled": False}
            image_zero = np.zeros((1, 16, 9, 3), dtype=np.float32)
            image_one = np.zeros((1, 8, 12, 3), dtype=np.float32)
            with (
                patch.object(nodes, "load_config", return_value=config),
                patch.object(
                    nodes,
                    "resolve_runtime_config",
                    return_value={
                        "api_key": "test",
                        "timeout": 10,
                        "max_retries": 0,
                        "retry_delay": 0,
                    },
                ),
                patch.object(nodes, "AgentWorkerClient", CapturingAgentWorkerClient),
            ):
                asyncio.run(
                    nodes.AgentSDKNode().run_agent(
                        prompt="test",
                        agent_model="gpt-5.5",
                        skill_override="auto",
                        image_model="gpt-image-2",
                        thinking_level="medium",
                        output_dir=temp,
                        max_agent_turns=12,
                        publish_to_oss=False,
                        reference_images={"image1": image_one, "image0": image_zero},
                    )
                )
            job = CapturingAgentWorkerClient.last_job
            saved_paths = [Path(item) for item in job["input_paths"]]
            with Image.open(saved_paths[0]) as first, Image.open(saved_paths[1]) as second:
                saved_sizes = (first.size, second.size)

        self.assertEqual(saved_sizes, ((9, 16), (12, 8)))
        self.assertEqual(job["size_reference_path"], str(saved_paths[0]))

    def test_agent_node_allows_text_only_skill_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            config = {"allowed_output_roots": [temp], "oss_enabled": False}
            with (
                patch.object(nodes, "load_config", return_value=config),
                patch.object(
                    nodes,
                    "resolve_runtime_config",
                    return_value={
                        "api_key": "test",
                        "timeout": 10,
                        "max_retries": 0,
                        "retry_delay": 0,
                    },
                ),
                patch.object(nodes, "AgentWorkerClient", FakeTextAgentWorkerClient),
            ):
                result = asyncio.run(
                    nodes.AgentSDKNode().run_agent(
                        prompt="只输出文字买手分析",
                        agent_model="gpt-5.5",
                        skill_override="世界服装买手",
                        image_model="gpt-image-2",
                        thinking_level="medium",
                        output_dir=temp,
                        max_agent_turns=12,
                        publish_to_oss=False,
                    )
                )
            artifacts_path = next(Path(temp).rglob("artifacts.json"))
            state_path = artifacts_path.with_name("state.json")
            artifact_data = json.loads(artifacts_path.read_text("utf-8"))
            state_data = json.loads(state_path.read_text("utf-8"))
        images, text, estimated_cost, agent_progress, videos = result
        self.assertEqual(videos, [])
        self.assertEqual(text, "纯文字买手分析")
        self.assertIn("$0.004000", estimated_cost)
        self.assertEqual(agent_progress, [])
        self.assertEqual(artifact_data, [])
        self.assertEqual(state_data["delivery_mode"], "text")
        self.assertEqual(tuple(images.shape), (1, 64, 64, 3))


if __name__ == "__main__":
    unittest.main()
