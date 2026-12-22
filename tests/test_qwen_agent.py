import asyncio
import json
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

    async def test_segment_retry_reuses_analysis_without_tools(self):
        self.runtime.media_result = "report"
        prompt = "【第1段提示词】\n【第2段提示词】\n【剪辑说明】"
        history = [{"role": "user", "content": "report"}]
        partial = SimpleNamespace(final_output="【第1段提示词】\n镜头2，",
                                  to_input_list=lambda: list(history))
        complete = SimpleNamespace(final_output="【第1段提示词】\n甲\n【第2段提示词】\n乙\n【剪辑说明】\n接")
        decision = SimpleNamespace(skill_name=self.skill.name, mode="auto")
        with patch.object(import_module("agent_runtime").Runner, "run",
                          AsyncMock(side_effect=[partial, complete])) as run:
            self.assertEqual(await self.runtime.execute(prompt, decision, []), complete.final_output)
            first, retry = run.await_args_list
            self.assertEqual(first.args[0].model_settings.max_tokens, 32768)
            self.assertTrue(first.args[0].tools)
            self.assertEqual(retry.args[0].tools, [])
            self.assertEqual(retry.args[1][:-1], history)
            self.assertEqual(retry.kwargs["max_turns"], 1)

    async def test_segment_retry_is_bounded_and_single_segment_unchanged(self):
        self.runtime.media = {}
        decision = SimpleNamespace(skill_name="fashion-drama-video-prompts", mode="auto")
        partial = SimpleNamespace(final_output="【第1段提示词】\n甲\n【第2段提示词】\n乙",
                                  to_input_list=list)
        with patch.object(import_module("agent_runtime").Runner, "run",
                          AsyncMock(return_value=partial)) as run:
            await self.runtime.execute("单段", decision, [])
            self.assertEqual(run.await_args.args[0].model_settings.max_tokens, 8192)
            run.reset_mock()
            with self.assertRaisesRegex(ValueError, "缺少剪辑说明"):
                await self.runtime.execute("【第1段提示词】\n【第2段提示词】\n【剪辑说明】", decision, [])
            self.assertEqual(run.await_count, 2)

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

    async def test_review_only_for_video_recreation(self):
        original = self.runtime.registry.get("fashion-drama-video-prompts")
        self.assertNotIn("review_video", [t.name for t in self.runtime._tools(original, [])])
        self.runtime.media = {"audio": True}
        self.assertNotIn("review_video", [t.name for t in self.runtime._tools(self.skill, [])])

    async def test_targeted_reviews_are_bounded_and_cached(self):
        tool = next(t for t in self.runtime._tools(self.skill, []) if t.name == "review_video")

        async def invoke(start, end, focus):
            args = json.dumps(dict(start=start, end=end, focus=focus))
            ctx = ToolContext(None, tool_name=tool.name, tool_call_id="review", tool_arguments=args)
            return await tool.on_invoke_tool(ctx, args)

        self.assertIn("analyze_video", await invoke(8, 12, "words"))
        self.runtime.media_result = "full"
        usage = {"prompt_tokens_details": {"video_tokens": 30, "audio_tokens": 8}}
        with patch.object(qwen, "probe_video_file", return_value={"duration": 20}), patch.object(
            qwen, "review_clip", AsyncMock(side_effect=[("words", usage), ("cut", usage)])
        ) as review:
            self.assertIn("15", await invoke(0, 16, "cut"))
            self.assertIn("超出", await invoke(19, 21, "cut"))
            results = await asyncio.gather(invoke(8, 12, "words"), invoke(8, 12, " words "))
            self.assertEqual(results, ["words", "words"])
            self.assertEqual(await invoke(8, 12, "cut"), "cut")
            self.assertIn("用完", await invoke(2, 3, "detail"))
            self.assertEqual(await invoke(8, 12, "words"), "words")
            self.assertEqual(review.await_count, 2)
        self.assertEqual(self.runtime.media_result, "full")
        stats = self.runtime.usage_summary()["by_model"][qwen.OMNI]
        self.assertEqual((stats["request_count"], stats["video_tokens"], stats["audio_tokens"]), (2, 60, 16))
