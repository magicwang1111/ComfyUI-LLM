"""Bailian model adapter for the local Agents SDK worker."""
import asyncio
import math

from agents import ModelSettings, OpenAIResponsesModel, function_tool
from openai import AsyncOpenAI

from . import image_tools, llm
from .agent_runtime import AgentRuntime
from .skills_runtime import TEXT_DELIVERY_SKILLS, require_text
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


class QwenResponsesModel(OpenAIResponsesModel):
    # Agents SDK 0.17 drops the top-level termination details in ModelResponse.
    # Keep only the status and reason for the last turn of this job.
    status = None
    incomplete_reason = None

    async def _fetch_response(self, *args, **kwargs):
        response = await super()._fetch_response(*args, **kwargs)
        self.status = getattr(response, "status", None)
        self.incomplete_reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        return response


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

    def _create_model(self):
        return QwenResponsesModel(model=self.agent_model, openai_client=self.client)

    def _settings(self, max_tokens=8192, tool_choice=None):
        effort = self.thinking_level
        if self.agent_model == "qwen4-max" and effort == "medium":
            effort = "high"
        return ModelSettings(
            max_tokens=max_tokens, reasoning={"effort": effort}, store=False,
        )

    async def _run_skill(self, skill, prompt, agent, items, **options):
        if skill.name not in TEXT_DELIVERY_SKILLS:
            return await super()._run_skill(skill, prompt, agent, items, **options)

        lines = {line.strip() for line in prompt.splitlines()}
        segmented = {"【第1段提示词】", "【第2段提示词】"} <= lines
        # The reasoning and deliverable share the same per-turn budget.
        if segmented or skill.name == "video-to-prompt":
            agent.model_settings.max_tokens = 32768
        result = await super()._run_skill(skill, prompt, agent, items, **options)
        if self.media and not self.media_result:
            return result  # execute() reports missing analysis before delivery.
        for attempt in range(2):
            responses = getattr(result, "raw_responses", None)
            last = responses[-1] if responses else None
            output = getattr(last, "output", ())
            reason = self.model.incomplete_reason
            if self.model.status in {"failed", "cancelled"}:
                raise ValueError(f"千问请求未成功（{self.model.status}），已停止下游执行。")
            if reason == "content_filter" or any(
                getattr(part, "type", None) == "refusal" for item in output
                for part in getattr(item, "content", None) or ()
            ):
                raise ValueError("千问拒绝了本次文本请求，已停止下游执行。")
            tokens = getattr(getattr(last, "usage", None), "output_tokens", 0)
            try:
                if self.model.status == "incomplete" or any(
                    getattr(item, "status", None) == "incomplete" for item in output
                ):
                    raise ValueError("模型标记输出未完成。")
                require_text(result.final_output, skill.name)
                if segmented:
                    validate_segment_delivery(result.final_output, lines)
                return result
            except ValueError as exc:
                detail = (f"状态 {self.model.status or 'unknown'}，原因 {reason or 'unknown'}，"
                          f"本轮输出 {tokens} Token，上限 {agent.model_settings.max_tokens}")
                if attempt:
                    raise ValueError(f"千问重写后仍未交付完整正文（{detail}）：{exc}") from exc
                self._record("status", f"千问正文缺失或不完整（{detail}），复用已有分析重写一次。")
                history = [item for item in result.to_input_list() if item.get("type") != "reasoning"]
                instruction = (
                    "从第一段开始重新输出完整两段和剪辑说明，三个标记各独占一行。"
                    if segmented else "按原始要求从头输出完整正文，保留要求的时间轴与对白。"
                )
                history.append({"role": "user", "content": (
                    "上次交付不完整。复用已有素材分析，无需再次调用工具。"
                    f"{instruction}不要输出总结。"
                )})
                agent = agent.clone(tools=[], model_settings=self._settings(max_tokens=32768))
                result = await super()._run_skill(skill, prompt, agent, history, **dict(options, max_turns=1))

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
