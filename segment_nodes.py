"""Nodes for two-segment (e.g. 2 x 30 s = 60 s) video production.

`Split Segments` cuts one model answer into the per-segment prompts written between
`【第N段提示词】` markers, so each generation node receives a self-contained prompt.
`Concat Video Files` joins the downloaded MP4 files (from the Wan3 / Seedance preview
nodes' `file_path` outputs) in order, keeping each segment's audio.
"""
import re
from datetime import datetime
from pathlib import Path

from .models import NODE_CATEGORY

try:
    import folder_paths
except ImportError:  # Allows unit tests outside ComfyUI.
    folder_paths = None

try:
    from comfy_api.latest import InputImpl
except ImportError:
    InputImpl = None

SEGMENT_MARKER = re.compile(r"^[ \t#*]*【第\s*([0-9一二三四五六七八九十]+)\s*段提示词】[ \t*]*$", re.MULTILINE)
EDIT_NOTE_MARKER = re.compile(r"^[ \t#*]*【剪辑说明】[ \t*]*$", re.MULTILINE)
CHINESE_NUMBERS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _segment_number(token):
    return int(token) if token.isdigit() else CHINESE_NUMBERS[token]


def split_segments(text, count):
    """Return (segments, edit_note); raise when the markers do not give exactly 1..count."""
    text = str(text or "")
    markers = list(SEGMENT_MARKER.finditer(text))
    numbers = [_segment_number(match.group(1)) for match in markers]
    if numbers != list(range(1, count + 1)):
        raise ValueError(
            f"需要按顺序出现 {count} 个分段标记（【第1段提示词】…【第{count}段提示词】），"
            f"实际找到：{numbers or '无'}。请检查上游提示词输出。"
        )
    note_match = EDIT_NOTE_MARKER.search(text, markers[-1].end())
    segments = []
    for index, match in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else (
            note_match.start() if note_match else len(text))
        body = text[match.end():end].strip()
        if not body:
            raise ValueError(f"第{index + 1}段提示词为空。")
        segments.append(body)
    note = text[note_match.end():].strip() if note_match else ""
    return segments, note


def validate_segment_delivery(text, prompt_lines):
    _, note = split_segments(text, 2)
    if "【剪辑说明】" in prompt_lines and not note:
        raise ValueError("缺少剪辑说明。")


def _resolve_video_path(value):
    path = Path(str(value or "").strip())
    if not str(path):
        raise ValueError("视频文件路径为空。")
    if not path.is_absolute() and folder_paths is not None:
        path = Path(folder_paths.get_output_directory()) / path
    if not path.is_file():
        raise ValueError(f"找不到视频文件：{path}")
    return path


class SplitSegmentsNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("STRING", {"forceInput": True})}}

    FUNCTION = "split"
    CATEGORY = NODE_CATEGORY
    RETURN_TYPES = ("STRING", "STRING", "STRING")
    RETURN_NAMES = ("segment_1", "segment_2", "edit_note")

    def split(self, text):
        segments, note = split_segments(text, 2)
        return (segments[0], segments[1], note)


class ConcatVideoFilesNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video_1": ("STRING", {"forceInput": True}),
                "video_2": ("STRING", {"forceInput": True}),
                "filename_prefix": ("STRING", {"default": "video/Drama60s"}),
            }
        }

    OUTPUT_NODE = True
    FUNCTION = "concat"
    CATEGORY = NODE_CATEGORY
    RETURN_TYPES = ("VIDEO", "STRING")
    RETURN_NAMES = ("video", "file_path")

    def concat(self, video_1, video_2, filename_prefix="video/Drama60s"):
        joined = _join(video_1, video_2)
        output_dir = folder_paths.get_output_directory()
        folder, filename, counter, subfolder, _ = folder_paths.get_save_image_path(filename_prefix, output_dir)
        file = f"{filename}_{counter:05}_.mp4"
        target = Path(folder) / file
        target.parent.mkdir(parents=True, exist_ok=True)
        return _save(joined, target, subfolder)


def _join(first, second):
    paths = [_resolve_video_path(first), _resolve_video_path(second)]
    return InputImpl.VideoFromList([InputImpl.VideoFromFile(str(path)) for path in paths])


def _save(joined, target, subfolder):
    joined.save_to(str(target), format="mp4", codec="auto")
    return {
        "ui": {"images": [{"filename": target.name, "subfolder": subfolder, "type": "output"}], "animated": (True,)},
        "result": (InputImpl.VideoFromFile(str(target)), str(target)),
    }


class TimestampConcatNode(ConcatVideoFilesNode):
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {name: ("STRING", {"forceInput": True}) for name in ("video_1", "video_2")}}

    def concat(self, video_1, video_2):
        joined = _join(video_1, video_2)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        folder, base, _, subfolder, _ = folder_paths.get_save_image_path(
            f"video/{stamp}", folder_paths.get_output_directory()
        )
        directory = Path(folder)
        directory.mkdir(parents=True, exist_ok=True)
        # Reserve before encoding because workers can finish in the same second.
        index = 0
        while True:
            target = directory / (f"{base}_{index:03}.mp4" if index else f"{base}.mp4")
            try:
                target.touch(exist_ok=False)
                break
            except FileExistsError:
                index += 1
        try:
            return _save(joined, target, subfolder)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
