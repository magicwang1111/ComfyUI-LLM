"""Bailian model adapter for the local Agents SDK worker."""
import asyncio
import math

from agents import ModelSettings, function_tool
from openai import AsyncOpenAI

from . import image_tools, llm
from .agent_runtime import AgentRuntime, TEXT_DELIVERY_SKILLS
from .segment_nodes import validate_segment_delivery
from .qwen_media import OMNI, QWEN_MODELS, analyze_media, review_clip
from .skill_prompt_nodes import probe_video_file


class LazyImageClient:
    """Only image generation needs separate Vapeur credentials."""

    def __init__(self, model):
        self.model = model
        self.client = None

    def _get(self):
        if self.client is None:
            self.client = image_tools.create_image_client(self.model, llm.resolve_runtime_config())
        return self.client

    async def edit(self, **kwargs):
        return await self._get().edit(**kwargs)

    async def generate(self, **kwargs):
        return await self._get().generate(**kwargs)

    async def close(self):
        if self.client is not None:
            await self.client.close()


class QwenRuntime(AgentRuntime):
    structured_router = False
    prompt_cache = False

    def __init__(self, *, base_url, media=None, **kwargs):
        if kwargs["agent_model"] not in QWEN_MODELS:
            raise ValueError("Unsupported Bailian Agent model.")
        self.base_url = base_url.rstrip("/") + "/compatible-mode/v1"
        self.media = media or {}
        self.media_result = None
        self.video_reviews = {}
        self.media_lock = asyncio.Lock()
        self.by_model = {}
        super().__init__(**kwargs)

    def _create_client(self, api_key, timeout):
        return AsyncOpenAI(api_key=api_key, base_url=self.base_url, timeout=float(timeout))

    def _settings(self, max_tokens=8192, tool_choice=None):
        effort = self.thinking_level
        if self.agent_model == "qwen4-max" and effort == "medium":
            effort = "high"
        return ModelSettings(
            max_tokens=max_tokens, reasoning={"effort": effort}, store=False,
        )

    async def _run_skill(self, skill, prompt, agent, items, **options):
        headers = ("【第1段提示词】", "【第2段提示词】")
        lines = {line.strip() for line in prompt.splitlines()}
        segmented = skill.name in TEXT_DELIVERY_SKILLS and lines.issuperset(headers)
        if not segmented:
            return await super()._run_skill(skill, prompt, agent, items, **options)

        # Bailian counts reasoning against the same output limit as the script.
        agent.model_settings.max_tokens = 32768
        result = await super()._run_skill(skill, prompt, agent, items, **options)
        if self.media and not self.media_result:
            return result  # execute() reports missing analysis before delivery.
        for attempt in range(2):
            try:
                validate_segment_delivery(result.final_output, lines)
                return result
            except ValueError as exc:
                if attempt:
                    raise ValueError(f"千问重写后仍未交付完整双段提示词：{exc}") from exc
                self._record("status", "双段提示词不完整，复用已有分析重写一次。")
                history = result.to_input_list()
                history.append({"role": "user", "content": (
                    f"上次交付不完整（{exc}）。复用已有素材分析，无需再次调用工具。"
                    "从第一段开始重新输出完整两段和剪辑说明，三个标记各独占一行。"
                    "精简描述，保留每段的完整时间轴和对白，不要输出总结。"
                )})
                result = await super()._run_skill(
                    skill, prompt, agent.clone(tools=[]), history, **dict(options, max_turns=1)
                )

    def _add_response_usage(self, response):
        usage = getattr(response, "usage", None)
        details = getattr(usage, "input_tokens_details", None)
        self._count(self.agent_model, getattr(usage, "input_tokens", 0),
                    getattr(usage, "output_tokens", 0), getattr(details, "cached_tokens", 0))

    def _count(self, model, inputs, outputs, cached):
        stats = self.by_model.setdefault(model, {})
        for key, value in (("request_count", 1), ("input_tokens", inputs),
                           ("output_tokens", outputs), ("cached_input_tokens", cached)):
            stats[key] = stats.get(key, 0) + (value or 0)
            self.usage[key] += value or 0

    def _count_omni(self, usage):
        details = usage.get("prompt_tokens_details") or {}
        self._count(OMNI, usage.get("prompt_tokens"), usage.get("completion_tokens"),
                    details.get("cached_tokens"))
        stats = self.by_model[OMNI]
        for key in ("audio_tokens", "video_tokens", "text_tokens"):
            if key in details:
                stats[key] = stats.get(key, 0) + (details[key] or 0)

    def usage_summary(self):
        result = dict(self.usage)
        result.pop("estimated_cost_usd")
        return dict(result, provider="bailian", model=self.agent_model, by_model=self.by_model)

    async def route(self, prompt, skill_override, image_paths, input_path=""):
        if self.media:
            kinds = [key for key in ("video", "audio") if self.media.get(key)]
            prompt += "\nAttached " + ", ".join(kinds) + ". Available through analyze_video."
        return await super().route(prompt, skill_override, image_paths, input_path)

    def _tools(self, skill, input_paths, rules_file=None):
        tools = super()._tools(skill, input_paths, rules_file)
        if not self.media:
            return tools

        async def analyze_video(focus: str) -> str:
            """Analyze the supplied video and/or audio once. Include all desired observations in focus."""
            async with self.media_lock:
                if self.media_result is None:
                    self._record("tool_start", "Omni 正在分析参考素材…", tool="analyze_video")
                    text, usage = await analyze_media(self.artifact_store.inputs_dir, self.media, focus)
                    self._count_omni(usage)
                    self.media_result = text
                    self._record("tool_end", "Omni 素材分析完成", tool="analyze_video")
                return self.media_result

        async def review_video(start: float, end: float, focus: str) -> str:
            """After analyze_video, recheck an unresolved detail in the source video and its embedded sound.

            Use original seconds, at most 15 seconds per excerpt and two paid reviews per job.
            Combine questions about the same excerpt. Skip if the first report is sufficient.
            """
            focus = " ".join(focus.split())
            if not focus or not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= start + 15):
                return "请指定明确问题和原片起止秒数，每段不超过 15 秒。"
            key = (start, end, focus)
            async with self.media_lock:
                if not self.media_result:
                    return "请先调用 analyze_video 分析完整素材。"
                if key in self.video_reviews:
                    return self.video_reviews[key]
                if len(self.video_reviews) >= 2:
                    return "复查次数已用完，请保留未核实标记，不要猜测。"
                directory = self.artifact_store.inputs_dir
                info = await asyncio.to_thread(probe_video_file, directory / "input.mp4")
                if end > info["duration"]:
                    return f"超出原片时长 {info['duration']} 秒，请调整时间范围。"
                self._record("tool_start", f"Omni 复查原片 {start:g}–{end:g} 秒", tool="review_video")
                self.video_reviews[key] = "复查未完成，不能视为已核实。"
                text, usage = await review_clip(directory, self.media, start, end, focus)
                if usage is not None:
                    self._count_omni(usage)
                self.video_reviews[key] = text
                self._record("tool_end", "片段复查结束" if usage is not None else text, tool="review_video")
                return text

        if skill.name == "video-to-prompt" and self.media.get("video"):
            tools.append(function_tool(review_video, failure_error_function=None))
        for tool in tools:
            if tool.name not in {"list_input_files", "read_skill_resource", "view_image"}:
                tool.is_enabled = lambda ctx, agent: self.media_result is not None
        tools.append(function_tool(analyze_video, failure_error_function=None))
        return tools
