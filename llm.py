import asyncio
import base64
import io
import json
import logging
import os
import tempfile
from pathlib import Path
from urllib.parse import quote

import av
import httpx
import numpy as np
from PIL import Image

from .api_client import VapeurAsyncClient
from .models import (
    DEFAULT_THINKING_LEVEL,
    THINKING_LEVELS,
    VAPEUR_BASE_URL,
    gpt_pricing,
    model_spec,
)

ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config.local.json"
DEFAULT_TIMEOUT = 600
DEFAULT_RETRIES = 1
DEFAULT_RETRY_DELAY = 2.0
RETRYABLE_HTTP_STATUS_CODES = {502, 503, 504}
logger = logging.getLogger(__name__)
MAX_INLINE_VIDEO_BYTES = 64 * 1024 * 1024


def encode_video(video):
    # save_to preserves the VIDEO object's audio and active trim window.
    with tempfile.TemporaryDirectory(prefix="comfyui-llm-video-") as directory:
        path = Path(directory) / "input.mp4"
        video.save_to(str(path), format="mp4", codec="h264")
        return encode_mp4(path)


def encode_mp4(path):
    size = path.stat().st_size
    if not size:
        raise ValueError("VIDEO input is empty.")
    if size > MAX_INLINE_VIDEO_BYTES:
        raise ValueError("VIDEO input is too large (local limit: 64 MiB). Trim or compress it first.")
    return base64.b64encode(path.read_bytes()).decode("ascii")


def sample_qwen_video(video, frame_count=16):
    # Retained for future use; QwenLLMNode exposes no video input and does not call this.
    if frame_count < 1:
        raise ValueError("video_frames must be positive.")
    with tempfile.TemporaryDirectory(prefix="comfyui-llm-qwen-video-") as directory:
        path = Path(directory) / "input.mp4"
        # Materialize the active trim/crop before sampling, without loading all frames into RAM.
        video.save_to(str(path), format="mp4", codec="h264")
        with av.open(str(path)) as container:
            if not container.streams.video:
                raise ValueError("VIDEO input contains no video stream.")
            stream = container.streams.video[0]
            total = stream.frames
            if not total:
                total = sum(1 for _ in container.decode(stream))
                container.seek(0)
            if not total:
                raise ValueError("VIDEO input contains no frames.")
            count = min(frame_count, total)
            indices = {round(i * (total - 1) / max(1, count - 1)) for i in range(count)}
            frames = []
            start = float((stream.start_time or 0) * stream.time_base)
            for index, frame in enumerate(container.decode(stream)):
                if index not in indices:
                    continue
                timestamp = float(frame.time) - start
                image = frame.to_image()
                if frame.rotation:
                    image = image.rotate(frame.rotation, expand=True)
                buffer = io.BytesIO()
                image.save(buffer, format="PNG")
                frames.append((timestamp, base64.b64encode(buffer.getvalue()).decode("ascii")))
                if len(frames) == count:
                    break
            if not frames:
                raise ValueError("VIDEO input contains no decodable sampled frames.")
            return frames


def build_qwen_video_payload(model, system_prompt, user_prompt, frames, image=None):
    spec = validate_common("qwen", model, DEFAULT_THINKING_LEVEL, system_prompt, user_prompt, image)
    if not spec["vision"]:
        raise ValueError(f"{model} does not support video frame input.")
    messages = _openai_messages(system_prompt, user_prompt)
    content = [
        {"type": "text", "text": user_prompt},
        {"type": "text", "text": (
            "以下是视频按时间顺序抽取的画面，时间从输入视频的有效片段起点计算。"
            "这里只提供抽样画面，不含音轨；不能据此转写语音、判断音色或确认画面之间未采样的动作。"
            "请根据可见内容回答，缺少的信息明确说明。"
        )},
    ]
    for timestamp, image_b64 in frames:
        content.extend([
            {"type": "text", "text": f"视频画面：{timestamp:.3f} 秒"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_b64}"}},
        ])
    if image is not None:
        content.extend([
            {"type": "text", "text": "以下是单独提供的参考图片，不属于上述视频画面。"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encode_single_image(image)}"}},
        ])
    messages[-1]["content"] = content
    return {"model": model, "messages": messages, "stream": False}


_CLAUDE_MANUAL_BUDGETS = {
    "low": 1024,
    "medium": 8192,
    "high": 32768,
}


class VapeurAPIError(Exception):
    def __init__(self, status_code, message):
        self.status_code = status_code
        self.message = message
        super().__init__(f"Vapeur API error {status_code}: {message}")


def load_config():
    if not CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read {CONFIG_PATH.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{CONFIG_PATH.name} must contain a JSON object.")
    return data


def _positive_int(value, name, default):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer.") from exc
    if parsed < 0 if name == "request_retries" else parsed <= 0:
        raise ValueError(f"{name} must be {'non-negative' if name == 'request_retries' else 'positive'}.")
    return parsed


def resolve_runtime_config():
    data = load_config()
    api_key = str(data.get("VAPEUR_API_KEY") or "").strip()
    if not api_key:
        api_key = os.getenv("VAPEUR_API_KEY", "").strip()
    if not api_key and str(data.get("api_provider") or "").strip().lower() == "vapeur":
        api_key = str(data.get("api_key") or "").strip()
    if not api_key:
        raise ValueError(
            "VAPEUR_API_KEY is required in config.local.json or the environment."
        )

    timeout = _positive_int(data.get("request_timeout"), "request_timeout", DEFAULT_TIMEOUT)
    retries = _positive_int(data.get("request_retries"), "request_retries", DEFAULT_RETRIES)
    try:
        retry_delay = float(data.get("retry_delay", DEFAULT_RETRY_DELAY))
    except (TypeError, ValueError) as exc:
        raise ValueError("retry_delay must be a non-negative number.") from exc
    if retry_delay < 0:
        raise ValueError("retry_delay must be a non-negative number.")

    return {
        "api_key": api_key,
        "timeout": timeout,
        "max_retries": retries,
        "retry_delay": retry_delay,
    }


def validate_common(provider, model, thinking_level, system_prompt, user_prompt, image=None):
    spec = model_spec(provider, model)
    if thinking_level not in THINKING_LEVELS:
        raise ValueError(f"thinking_level must be one of: {', '.join(THINKING_LEVELS)}.")
    if not isinstance(system_prompt, str):
        raise ValueError("system_prompt must be a string.")
    if not isinstance(user_prompt, str) or not user_prompt.strip():
        raise ValueError("user_prompt is required.")
    if image is not None and not spec["vision"]:
        raise ValueError(f"{model} does not support image input in this node.")
    return spec


def _image_batch_array(image):
    if hasattr(image, "detach"):
        array = image.detach().cpu().numpy()
    else:
        array = np.asarray(image)

    if array.ndim != 4:
        raise ValueError("IMAGE input must be a ComfyUI image batch in BHWC format.")
    return array


def encode_single_image(image):
    array = _image_batch_array(image)
    if array.shape[0] != 1:
        raise ValueError("Exactly one image is supported; provide an IMAGE batch of size 1.")

    return _encode_png(array[0])


def _pil_image(array):
    if array.shape[-1] not in (3, 4):
        raise ValueError("IMAGE input must have 3 RGB or 4 RGBA channels.")

    pixels = np.clip(array, 0.0, 1.0)
    pixels = np.rint(pixels * 255.0).astype(np.uint8)
    return Image.fromarray(pixels)


def _encode_png(array):
    pil_image = _pil_image(array)
    output = io.BytesIO()
    pil_image.save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("ascii")


def _openai_messages(system_prompt, user_prompt, image_b64=None, image_mime="image/png"):
    messages = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})

    if image_b64:
        content = [
            {"type": "text", "text": user_prompt},
            {
                "type": "image_url",
                "image_url": {"url": f"data:{image_mime};base64,{image_b64}"},
            },
        ]
    else:
        content = user_prompt
    messages.append({"role": "user", "content": content})
    return messages


def build_gpt_payload(model, thinking_level, system_prompt, user_prompt, image_b64=None, image_mime="image/png"):
    spec = validate_common("gpt", model, thinking_level, system_prompt, user_prompt)
    effort = spec.get("off_effort", "none") if thinking_level == "off" else thinking_level
    minimum = spec.get("min_thinking")
    if minimum and THINKING_LEVELS.index(thinking_level) < THINKING_LEVELS.index(minimum):
        effort = minimum
    if spec.get("api") == "responses":
        content = [{"type": "input_text", "text": user_prompt}]
        if image_b64:
            content.append({"type": "input_image", "image_url": f"data:{image_mime};base64,{image_b64}"})
        payload = {
            "model": model,
            "input": [{"role": "user", "content": content}],
            "max_output_tokens": spec["max_tokens"],
            "reasoning": {"effort": effort},
            "stream": False,
            "store": False,
        }
        if system_prompt.strip():
            payload["instructions"] = system_prompt.strip()
        return payload
    payload = {
        "model": model,
        "messages": _openai_messages(system_prompt, user_prompt, image_b64, image_mime),
        "max_completion_tokens": spec["max_tokens"],
        "stream": False,
    }
    if spec.get("reasoning", True):
        payload["reasoning_effort"] = effort
    return payload


def build_deepseek_payload(model, thinking_level, system_prompt, user_prompt):
    spec = validate_common("deepseek", model, thinking_level, system_prompt, user_prompt)
    payload = {
        "model": model,
        "messages": _openai_messages(system_prompt, user_prompt),
        "max_tokens": spec["max_tokens"],
        "thinking": {"type": "disabled" if thinking_level == "off" else "enabled"},
        "stream": False,
    }
    if thinking_level != "off":
        payload["reasoning_effort"] = thinking_level
    return payload


def build_claude_payload(model, thinking_level, system_prompt, user_prompt, image_b64=None, image_mime="image/png"):
    spec = validate_common("claude", model, thinking_level, system_prompt, user_prompt)
    content = []
    if image_b64:
        content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": image_mime,
                    "data": image_b64,
                },
            }
        )
    if system_prompt.strip():
        prompt_text = (
            f"<system_instructions>\n{system_prompt.strip()}\n</system_instructions>\n\n"
            f"<user_request>\n{user_prompt}\n</user_request>"
        )
    else:
        prompt_text = user_prompt
    content.append({"type": "text", "text": prompt_text})

    payload = {
        "model": model,
        "max_tokens": spec["max_tokens"],
        "messages": [{"role": "user", "content": content}],
        "stream": False,
    }

    mode = spec["thinking_mode"]
    if mode == "always_adaptive":
        payload["output_config"] = {
            "effort": "low" if thinking_level == "off" else thinking_level
        }
    elif mode == "adaptive_default":
        if thinking_level == "off":
            payload["thinking"] = {"type": "disabled"}
        else:
            payload["output_config"] = {"effort": thinking_level}
    elif mode == "adaptive_optional" and thinking_level != "off":
        payload["thinking"] = {"type": "adaptive"}
        payload["output_config"] = {"effort": thinking_level}
    elif mode == "manual" and thinking_level != "off":
        payload["thinking"] = {
            "type": "enabled",
            "budget_tokens": _CLAUDE_MANUAL_BUDGETS[thinking_level],
        }
    return payload


def build_gemini_payload(model, thinking_level, system_prompt, user_prompt, image_b64=None, image_mime="image/png"):
    spec = validate_common("gemini", model, thinking_level, system_prompt, user_prompt)
    parts = [{"text": user_prompt}]
    if isinstance(image_b64, str):
        image_b64 = [image_b64] if image_b64 else []
    parts.extend(
        {"inlineData": {"mimeType": image_mime, "data": data}}
        for data in (image_b64 or ())
    )

    if "thinking_budgets" in spec:
        thinking_config = {"thinkingBudget": spec["thinking_budgets"][thinking_level]}
    else:
        mapped_level = thinking_level
        if thinking_level == "off":
            mapped_level = "minimal" if spec["supports_minimal"] else "low"
        thinking_config = {"thinkingLevel": mapped_level}

    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "maxOutputTokens": spec["max_tokens"],
            "thinkingConfig": thinking_config,
        },
    }
    if system_prompt.strip():
        payload["systemInstruction"] = {"parts": [{"text": system_prompt.strip()}]}
    return payload


def build_qwen_payload(model, system_prompt, user_prompt):
    validate_common("qwen", model, DEFAULT_THINKING_LEVEL, system_prompt, user_prompt)
    messages = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": [{"text": system_prompt.strip()}]})
    content = [{"text": user_prompt}]
    messages.append({"role": "user", "content": content})
    return {
        "model": model,
        "input": {"messages": messages},
        "parameters": {"result_format": "message"},
    }


def _request_bytes(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _compression_config(provider):
    options = load_config().get("image_compression", {})
    if not isinstance(options, dict):
        raise ValueError("image_compression must be an object.")
    overrides = options.get("providers", {})
    if not isinstance(overrides, dict) or not isinstance(overrides.get(provider, {}), dict):
        raise ValueError(f"image_compression.providers.{provider} must be an object.")
    return {**options, **overrides.get(provider, {})}


def _body_limit(provider, options):
    key = f"COMFYUI_LLM_{provider.upper()}_MAX_BODY_BYTES"
    if os.getenv(key):
        return _positive_int(os.environ[key], key, None)
    limit = options.get("max_request_mb", 16)
    if type(limit) not in (int, float) or not 1 <= limit * 2**20 < float("inf"):
        raise ValueError("image_compression.max_request_mb must be a positive size in MiB.")
    return int(limit * 2**20)


def _image_settings(options, long_side):
    for key in ("enabled", "preserve_small_png"):
        if not isinstance(options.get(key, True), bool):
            raise ValueError(f"image_compression.{key} must be a boolean.")
    if not options.get("enabled", True):
        return [(None, None)]
    edge = options.get("max_long_edge", 1536)
    quality = options.get("jpeg_quality", 88)
    if type(edge) is not int or edge <= 0 or type(quality) is not int or not 1 <= quality <= 100:
        raise ValueError("image_compression needs a positive integer max_long_edge and jpeg_quality 1–100.")
    minimum = options.get("min_long_edge", min(512, edge))
    floor = options.get("min_jpeg_quality", min(60, quality))
    if type(minimum) is not int or not 0 < minimum <= edge or type(floor) is not int or not 0 < floor <= quality:
        raise ValueError("image_compression minimums must be positive integers no greater than their maximums.")
    settings = []
    if long_side <= min(512, edge) and options.get("preserve_small_png", True):
        settings.append((None, None))
    for size, level in [(edge, quality), (1280, 80), (1024, 75), (768, 68), (minimum, floor)]:
        step = (max(minimum, min(edge, size)), max(floor, min(quality, level)))
        if step not in settings:
            settings.append(step)
    return settings


def _encode_jpeg(frame, edge, quality):
    image = _pil_image(frame)
    image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    if image.mode == "RGBA":
        background = Image.new("RGB", image.size, "white")
        background.paste(image, mask=image.getchannel("A"))
        image = background
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=quality)
    return base64.b64encode(output.getbuffer()).decode("ascii")


def fit_image_payload(provider, image, build_payload):
    batch = _image_batch_array(image)
    if not len(batch):
        raise ValueError("IMAGE batch must contain at least one image.")
    if provider not in {"gemini", "bailian"} and len(batch) != 1:
        raise ValueError("Exactly one image is supported; provide an IMAGE batch of size 1.")
    options = _compression_config(provider)
    limit = _body_limit(provider, options)
    settings = _image_settings(options, max(batch.shape[1:3]))
    # Measure each provider's actual JSON envelope once. Base64 adds one byte per character.
    overhead = {}
    for edge, quality in settings:
        mime = "image/png" if quality is None else "image/jpeg"
        if mime not in overhead:
            template = build_payload(["x"] * len(batch), mime)
            overhead[mime] = len(_request_bytes(template)) - len(batch)
        size = overhead[mime]
        if size >= limit:
            break
        images = []
        for frame in batch:
            data = _encode_png(frame) if quality is None else _encode_jpeg(frame, edge, quality)
            size += len(data)
            if size > limit:
                break
            images.append(data)
        else:
            return build_payload(images, mime)
    raise ValueError(
        f"{provider} 请求无法放入 {limit} 字节上限（{len(batch)} 张图片，至少 {size} 字节）。"
        "请减少参考图、缩短提示词或压缩视频。请求未发送。"
    )


def checked_request_bytes(provider, payload):
    body = _request_bytes(payload)
    if provider == "gemini":
        # Keep the existing separate 64 MiB MP4 policy for video without images.
        types = {
            part.get("inlineData", {}).get("mimeType", "")
            for content in payload.get("contents", [])
            for part in content.get("parts", [])
        }
        if "video/mp4" in types and not any(t.startswith("image/") for t in types):
            return body
    limit = _body_limit(provider, _compression_config(provider))
    if len(body) > limit:
        raise ValueError(
            f"{provider} 请求体 {len(body)} 字节超过上限 {limit} 字节。"
            "请缩短提示词、减少参考图或压缩视频。请求未发送。"
        )
    return body


def build_request(provider, model, thinking_level, system_prompt, user_prompt, image=None, *, video_b64=None):
    if provider == "deepseek" and image is not None:
        raise ValueError("DeepSeek node does not support image input.")
    spec = validate_common(provider, model, thinking_level, system_prompt, user_prompt, image)
    args = model, thinking_level, system_prompt, user_prompt
    if provider == "deepseek":
        return "/v1/chat/completions", build_deepseek_payload(*args)
    if provider == "qwen" and image is None:
        return "/qwen/api/v1/services/aigc/multimodal-generation/generation", build_qwen_payload(
            model, system_prompt, user_prompt
        )
    if provider == "gemini":
        path = f"/gemini/v1beta/models/{quote(model, safe='')}:generateContent"
    elif provider == "claude":
        path = "/claude/v1/messages"
    elif provider == "gpt" and spec.get("api") == "responses":
        path = "/v1/responses"
    else:
        path = "/v1/chat/completions"

    def build_payload(images, mime):
        if provider == "gemini":
            payload = build_gemini_payload(*args, images, mime)
            if video_b64 is not None:
                payload["contents"][0]["parts"].append(
                    {"inlineData": {"mimeType": "video/mp4", "data": video_b64}}
                )
            return payload
        data = images[0] if images else None
        if provider == "gpt":
            return build_gpt_payload(*args, data, mime)
        if provider == "claude":
            return build_claude_payload(*args, data, mime)
        # Vapeur's native Qwen route drops inline images; use chat for vision.
        return {
            "model": model,
            "messages": _openai_messages(system_prompt, user_prompt, data, mime),
            "stream": False,
        }

    if image is None:
        return path, build_payload([], "image/png")
    return path, fit_image_payload(provider, image, build_payload)


def extract_text(provider, response):
    try:
        if provider == "gpt" and "output" in response:
            if response.get("status") in {"failed", "incomplete", "cancelled"}:
                raise ValueError(f"GPT response was {response['status']}: {response.get('error') or response.get('incomplete_details')}")
            text = "".join(
                part.get("text", "")
                for item in response["output"] if item.get("type") == "message"
                for part in item.get("content", []) if part.get("type") == "output_text"
            )
        elif provider in {"gpt", "deepseek"}:
            content = response["choices"][0]["message"]["content"]
            if isinstance(content, str):
                text = content
            else:
                text = "".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and part.get("type") in {"text", "output_text"}
                )
        elif provider == "qwen":
            content = response.get("output", response)["choices"][0]["message"]["content"]
            text = content if isinstance(content, str) else "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        elif provider == "claude":
            text = "".join(
                part.get("text", "")
                for part in response["content"]
                if isinstance(part, dict) and part.get("type") == "text"
            )
        elif provider == "gemini":
            text = "".join(
                part.get("text", "")
                for part in response["candidates"][0]["content"]["parts"]
                if isinstance(part, dict) and not part.get("thought", False)
            )
        else:
            raise ValueError(f"Unsupported provider: {provider}")
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"Unexpected {provider} response structure.") from exc

    if not text.strip():
        raise ValueError(f"{provider} response did not contain final text.")
    return text


def response_json(response):
    return json.dumps(response, ensure_ascii=False, indent=2)


def _usage_value(container, name, default=0):
    if isinstance(container, dict):
        value = container.get(name, default)
    else:
        value = getattr(container, name, default)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return default


def extract_token_usage(response_or_usage):
    if isinstance(response_or_usage, dict) and "usage" in response_or_usage:
        usage = response_or_usage.get("usage")
    else:
        usage = getattr(response_or_usage, "usage", response_or_usage)
    if not usage:
        return None

    input_tokens = _usage_value(
        usage,
        "prompt_tokens",
        _usage_value(usage, "input_tokens"),
    )
    output_tokens = _usage_value(
        usage,
        "completion_tokens",
        _usage_value(usage, "output_tokens"),
    )
    if not input_tokens and not output_tokens:
        return None

    if isinstance(usage, dict):
        details = (
            usage.get("prompt_tokens_details")
            or usage.get("input_tokens_details")
            or {}
        )
    else:
        details = (
            getattr(usage, "prompt_tokens_details", None)
            or getattr(usage, "input_tokens_details", None)
            or {}
        )
    cached_tokens = min(
        input_tokens,
        _usage_value(
            details,
            "cached_tokens",
            _usage_value(usage, "cache_read_input_tokens"),
        ),
    )
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "output_tokens": output_tokens,
    }


def estimate_gpt_cost(model, response_or_usage):
    usage = extract_token_usage(response_or_usage)
    if usage is None:
        return None

    pricing = gpt_pricing(model)
    threshold = pricing.get("long_context_threshold")
    tier = (
        "long_context"
        if threshold is not None and usage["input_tokens"] > threshold
        else "standard"
    )
    rates = pricing[tier]
    billable_input = usage["input_tokens"] - usage["cached_input_tokens"]
    cost = (
        billable_input * rates["input"]
        + usage["cached_input_tokens"] * rates["cached_input"]
        + usage["output_tokens"] * rates["output"]
    ) / 1_000_000
    return {
        "model": model,
        "currency": "USD",
        "estimated_cost_usd": round(cost, 12),
        **usage,
        "billable_input_tokens": billable_input,
        "context_tier": tier,
        "rates_per_1m_tokens": dict(rates),
    }


def format_cost_estimate(estimate, *, agent=False):
    if not estimate:
        return "无法预估：API 响应未返回 token usage。"
    cost = float(estimate.get("estimated_cost_usd", 0.0))
    input_tokens = int(estimate.get("input_tokens", 0))
    cached_tokens = int(estimate.get("cached_input_tokens", 0))
    output_tokens = int(estimate.get("output_tokens", 0))
    request_count = int(estimate.get("request_count", 1))
    details = (
        f"输入 {input_tokens:,} · 缓存 {cached_tokens:,} · "
        f"输出 {output_tokens:,} tokens"
    )
    if agent:
        details = (
            f"LLM {details} · {request_count} 次请求"
            "（不含生图）"
        )
    if estimate.get("provider") == "gemini":
        details += f" · 含思考 {estimate['thought_tokens']:,} · 工具 {estimate['tool_tokens']:,}"
        if "estimated_cost_usd" not in estimate:
            return f"Gemini 用量不完整，费用待核对 · {details}"
    if estimate.get("provider") == "bailian":
        return f"百炼费用待核对 · {details}"
    return f"本次费用（预估）：${cost:.6f}\n{details}"


def _error_message(response):
    try:
        payload = response.json()
        error = payload.get("error", payload)
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("type") or error)
            code = error.get("code") or error.get("type")
            return (f"[{code}] {message}" if code else message)[:1000]
        return str(error)[:1000]
    except (ValueError, AttributeError):
        return response.text[:1000] or response.reason_phrase


class VapeurLLMClient:
    def __init__(
        self,
        api_key,
        timeout=DEFAULT_TIMEOUT,
        max_retries=DEFAULT_RETRIES,
        retry_delay=DEFAULT_RETRY_DELAY,
        transport=None,
    ):
        self.api_key = api_key
        self.max_retries = max(0, int(max_retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self._client = VapeurAsyncClient(
            base_url=VAPEUR_BASE_URL,
            timeout=httpx.Timeout(float(timeout)),
            transport=transport,
        )

    def _headers(self, provider):
        if provider in {"gpt", "deepseek", "qwen"}:
            return {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json; charset=utf-8",
            }
        if provider == "claude":
            return {
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json; charset=utf-8",
            }
        if provider == "gemini":
            return {
                "x-goog-api-key": self.api_key,
                "Content-Type": "application/json; charset=utf-8",
            }
        raise ValueError(f"Unsupported provider: {provider}")

    async def generate(self, provider, path, payload):
        attempts = self.max_retries + 1
        request_body = checked_request_bytes(provider, payload)
        for attempt in range(attempts):
            try:
                response = await self._client.post(
                    path,
                    headers=self._headers(provider),
                    content=request_body,
                )
                if response.status_code >= 400:
                    raise VapeurAPIError(response.status_code, _error_message(response))
                return response.json()
            except VapeurAPIError as exc:
                if exc.status_code not in RETRYABLE_HTTP_STATUS_CODES:
                    raise
                if attempt + 1 >= attempts:
                    raise VapeurAPIError(
                        exc.status_code, f"{exc.message} (after {attempts} attempt(s))"
                    ) from exc
                logger.warning(
                    "Vapeur %s HTTP %s; retry %s/%s in %ss",
                    provider, exc.status_code, attempt + 1, self.max_retries, self.retry_delay,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt + 1 >= attempts:
                    raise ValueError(
                        f"Vapeur {provider} request failed after {attempts} attempt(s): "
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
            if self.retry_delay:
                await asyncio.sleep(self.retry_delay)
        raise RuntimeError("unreachable")

    async def close(self):
        await self._client.aclose()


def create_runtime_client():
    return VapeurLLMClient(**resolve_runtime_config())
