import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agents.tool_context import ToolContext

from _loader import import_module

qwen = import_module("qwen_agent")
nodes = import_module("nodes")
stores = import_module("artifact_store")


class QwenAgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.runtime = qwen.QwenRuntime(
            base_url="https://example.invalid", api_key="test", agent_model="qwen4-max",
            registry=nodes.SkillRegistry(), image_client=qwen.LazyImageClient("auto"),
            artifact_store=stores.LocalArtifactStore(Path(temp.name)), media={"video": True},
        )
        self.addAsyncCleanup(self.runtime.close)
        self.skill = self.runtime.registry.get("video-to-prompt")

    def test_schema(self):
        schema = nodes.QwenAgentNode.INPUT_TYPES()
        self.assertEqual(schema["required"]["agent_model"][1]["default"], "qwen4-max")
        self.assertTrue({"video", "audio", "original_mp4"} <= schema["optional"].keys())
        self.assertFalse(schema["required"]["publish_to_oss"][1]["default"])

    async def test_cached_analysis_and_usage(self):
        tools = {t.name: t for t in self.runtime._tools(self.skill, [])}
        self.assertFalse(tools["generate_image"].is_enabled(None, None))
        tool = tools["analyze_video"]
        args = '{"focus":"dialogue"}'
        ctx = ToolContext(None, tool_name=tool.name, tool_call_id="one", tool_arguments=args)
        usage = {"prompt_tokens": 50, "completion_tokens": 3,
                 "prompt_tokens_details": {"audio_tokens": 20, "video_tokens": 15}}
        with patch.object(qwen, "analyze_media", AsyncMock(return_value=("report", usage))) as analyze:
            results = await asyncio.gather(*(tool.on_invoke_tool(ctx, args) for _ in range(2)))
        self.assertEqual(results, ["report", "report"])
        analyze.assert_awaited_once()
        self.assertTrue(tools["generate_image"].is_enabled(None, None))
        summary = self.runtime.usage_summary()
        self.assertEqual(summary["by_model"][qwen.OMNI]["audio_tokens"], 20)
        self.assertEqual(summary["request_count"], 1)
        self.assertNotIn("$0", nodes.format_cost_estimate(summary, agent=True))

    async def test_no_delivery_if_media_ignored(self):
        decision = SimpleNamespace(skill_name=self.skill.name, mode="auto")
        with patch.object(import_module("agent_runtime").Runner, "run",
                          AsyncMock(return_value=SimpleNamespace(final_output="ignored"))):
            with self.assertRaisesRegex(ValueError, "analyze_video"):
                await self.runtime.execute("prompt", decision, [])

    async def test_text_only_does_not_require_omni_or_image_credentials(self):
        self.runtime.media = {}
        self.assertNotIn("analyze_video", [t.name for t in self.runtime._tools(self.skill, [])])
        self.assertIsNone(self.runtime.image_client.client)
        self.assertIsNone(self.runtime._settings(tool_choice="edit_images").tool_choice)
