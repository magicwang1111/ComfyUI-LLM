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

    async def test_sdk_reasoning_only_response_then_text(self):
        from openai.types.responses import Response, ResponseOutputMessage, ResponseOutputText

        self.runtime.media_result = "report"
        decision = SimpleNamespace(skill_name=self.skill.name, mode="auto")
        first = Response.model_validate({
            "id": "resp_1", "model": "qwen3.8-max", "object": "response", "created_at": 1,
            "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{"type": "reasoning", "id": "rs_1", "summary": []}],
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        })
        second = first.model_copy(update={"status": "completed", "incomplete_details": None, "id": "resp_2"})
        second.output = [ResponseOutputMessage(id="msg_1", role="assistant", type="message", status="completed",
                         content=[ResponseOutputText(annotations=[], text="完整分镜", type="output_text")])]
        with patch.object(self.runtime.client.responses, "create", AsyncMock(side_effect=[first, second])) as create:
            self.assertEqual(await self.runtime.execute("单段", decision, []), "完整分镜")
        self.assertEqual(create.await_count, 2)
        self.assertEqual(create.await_args.kwargs["max_output_tokens"], 32768)
        self.assertEqual(self.runtime.usage_summary()["request_count"], 2)
        self.assertTrue(any("max_output_tokens" in e.get("message", "") for e in self.runtime.events))

    async def test_sdk_content_filter_does_not_trigger_rewrite(self):
        from openai.types.responses import Response

        self.runtime.media_result = "report"
        decision = SimpleNamespace(skill_name=self.skill.name, mode="auto")
        blocked = Response.model_validate({
            "id": "resp_1", "model": "qwen3.8-max", "object": "response", "created_at": 1,
            "status": "incomplete", "incomplete_details": {"reason": "content_filter"},
            "output": [], "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        })
        with patch.object(self.runtime.client.responses, "create", AsyncMock(return_value=blocked)) as create:
            with self.assertRaisesRegex(ValueError, "拒绝"):
                await self.runtime.execute("单段", decision, [])
        create.assert_awaited_once()

    async def test_video_prompt_rewrites_empty_text_once_without_repeating_analysis(self):
        self.runtime.media_result = "analysis"
        decision = SimpleNamespace(skill_name=self.skill.name, mode="auto")
        history = [{"type": "reasoning"}, {"type": "function_call_output", "output": "analysis"}]
        empty = SimpleNamespace(final_output="", to_input_list=lambda: history, raw_responses=[
            SimpleNamespace(output=[], usage=SimpleNamespace(output_tokens=8192))])
        complete = SimpleNamespace(final_output="0-45秒，完整分镜。")
        with patch.object(import_module("agent_runtime").Runner, "run",
                          AsyncMock(side_effect=[empty, complete])) as run:
            self.assertEqual(await self.runtime.execute("只输出一段完整提示词", decision, []), complete.final_output)
        first, retry = run.await_args_list
        self.assertEqual(first.args[0].model_settings.max_tokens, 32768)
        self.assertEqual(retry.args[0].tools, [])
        self.assertEqual(retry.kwargs["max_turns"], 1)
        self.assertEqual(retry.args[1][:-1], history[1:])
        self.assertNotIn("两段", retry.args[1][-1]["content"])
        self.assertTrue(any("8192" in e.get("message", "") for e in self.runtime.events))

    async def test_empty_or_incomplete_rewrite_never_completes(self):
        self.runtime.media_result = "analysis"
        decision = SimpleNamespace(skill_name=self.skill.name, mode="auto")
        for text in (None, " \n\t", "\u200b", "被截断的内容"):
            item = SimpleNamespace(status="incomplete" if text == "被截断的内容" else "completed")
            partial = SimpleNamespace(final_output=text, to_input_list=list,
                                      raw_responses=[SimpleNamespace(output=[item])])
            with patch.object(import_module("agent_runtime").Runner, "run", AsyncMock(return_value=partial)) as run:
                with self.assertRaisesRegex(ValueError, "重写后仍未交付"):
                    await self.runtime.execute("单段", decision, [])
                self.assertEqual(run.await_count, 2)
        self.assertNotIn("completed", [e["event"] for e in self.runtime.events])

    async def test_no_retry_on_refusal(self):
        self.runtime.media_result = "analysis"
        decision = SimpleNamespace(skill_name=self.skill.name, mode="auto")
        item = SimpleNamespace(content=[SimpleNamespace(type="refusal")])
        refusal = SimpleNamespace(final_output="", raw_responses=[SimpleNamespace(output=[item])])
        with patch.object(import_module("agent_runtime").Runner, "run", AsyncMock(return_value=refusal)) as run:
            with self.assertRaisesRegex(ValueError, "拒绝"):
                await self.runtime.execute("单段", decision, [])
            run.assert_awaited_once()

    async def test_text_guard_runs_before_completed_event_even_without_qwen_rewrite(self):
        self.runtime.media_result = "analysis"
        decision = SimpleNamespace(skill_name=self.skill.name, mode="auto")
        with patch.object(self.runtime, "_run_skill", AsyncMock(return_value=SimpleNamespace(final_output=None))):
            with self.assertRaisesRegex(ValueError, "正文"):
                await self.runtime.execute("单段", decision, [])
        self.assertNotIn("completed", [e["event"] for e in self.runtime.events])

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
