"""Nodes that feed a bundled Skill to a plain (non-Agent) LLM node.

`Skill Prompt` concatenates a skill's SKILL.md and its Markdown references into one
system prompt, so a single Gemini / Qwen call can follow a small, script-free skill
such as video-to-prompt. `Video Info` measures a VIDEO's duration, size, frame rate
and audio presence, which a model watching the clip cannot read exactly.
"""
import tempfile
from fractions import Fraction
from pathlib import Path

import av

from .models import NODE_CATEGORY
from .skills_runtime import SkillRegistry


def build_skill_prompt(skill, include_references=True):
    parts = [skill.instructions.strip()]
    references = skill.path / "references"
    if include_references and references.is_dir():
        for path in sorted(references.rglob("*.md")):
            relative = path.relative_to(skill.path).as_posix()
            parts.append(f"<!-- 参考文件：{relative} -->\n{path.read_text(encoding='utf-8').strip()}")
    return "\n\n".join(parts) + "\n"


def _aspect(width, height):
    known = {Fraction(9, 16): "9:16", Fraction(16, 9): "16:9", Fraction(1, 1): "1:1",
             Fraction(3, 4): "3:4", Fraction(4, 3): "4:3"}
    ratio = Fraction(width, height)
    label = min(known, key=lambda item: abs(float(item) - float(ratio)))
    return known[label] if abs(float(label) - float(ratio)) < 0.02 else f"{width}:{height}"


def probe_video_file(path):
    with av.open(str(path)) as container:
        if not container.streams.video:
            raise ValueError("VIDEO input contains no video stream.")
        stream = container.streams.video[0]
        width, height = stream.codec_context.width, stream.codec_context.height
        if container.duration:
            duration = container.duration / av.time_base
        elif stream.duration and stream.time_base:
            duration = float(stream.duration * stream.time_base)
        else:
            duration = 0.0
        rate = stream.average_rate or stream.guessed_rate
        return {
            "duration": round(float(duration), 2),
            "width": width,
            "height": height,
            "fps": round(float(rate), 2) if rate else None,
            "has_audio": bool(container.streams.audio),
        }


def describe_video(info):
    orientation = "竖屏" if info["height"] > info["width"] else ("横屏" if info["width"] > info["height"] else "方屏")
    fps = f"{info['fps']:.2f} fps" if info["fps"] else "未知"
    return (
        "【参考视频实测参数】"
        f"时长 {info['duration']:.2f} 秒，分辨率 {info['width']}×{info['height']}"
        f"（{orientation} {_aspect(info['width'], info['height'])}），帧率 {fps}，"
        f"音轨：{'有' if info['has_audio'] else '无'}。"
    )


class SkillPromptNode:
    @classmethod
    def INPUT_TYPES(cls):
        names = SkillRegistry().names() or [""]
        default = "video-to-prompt" if "video-to-prompt" in names else names[0]
        return {
            "required": {
                "skill": (names, {"default": default}),
                "include_references": ("BOOLEAN", {"default": True}),
            }
        }

    FUNCTION = "load"
    CATEGORY = NODE_CATEGORY
    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("system_prompt",)

    def load(self, skill, include_references=True):
        return (build_skill_prompt(SkillRegistry().get(skill), include_references),)


class VideoInfoNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"video": ("VIDEO",)}}

    FUNCTION = "probe"
    CATEGORY = NODE_CATEGORY
    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("text",)

    def probe(self, video):
        with tempfile.TemporaryDirectory(prefix="comfyui-llm-probe-") as directory:
            path = Path(directory) / "input.mp4"
            video.save_to(str(path), format="mp4", codec="h264")
            return (describe_video(probe_video_file(path)),)
