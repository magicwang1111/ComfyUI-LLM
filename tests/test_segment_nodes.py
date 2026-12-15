import sys
import tempfile
import types
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import av
import numpy as np

from _loader import import_module

segment_nodes = import_module("segment_nodes")

ANSWER = """《标题》

【第1段提示词】
生成30秒视频，0.00–30.00秒。前段内容。

### 【第2段提示词】
生成30秒视频，0.00–30.00秒。后段内容。

【剪辑说明】
前段末镜 → 后段首镜 → 第一句台词
"""


def write_clip(path, value, seconds=1, fps=24):
    with av.open(str(path), "w") as container:
        video = container.add_stream("libx264", rate=fps)
        video.width, video.height, video.pix_fmt = 64, 96, "yuv420p"
        audio = container.add_stream("aac", rate=44100)
        for _ in range(fps * seconds):
            frame = av.VideoFrame.from_ndarray(np.full((96, 64, 3), value, np.uint8), format="rgb24")
            container.mux(video.encode(frame))
        container.mux(video.encode())
        samples = 1024
        for index in range(44100 * seconds // samples):
            frame = av.AudioFrame.from_ndarray(np.zeros((1, samples), np.float32), format="fltp", layout="mono")
            frame.sample_rate, frame.pts, frame.time_base = 44100, index * samples, Fraction(1, 44100)
            container.mux(audio.encode(frame))
        container.mux(audio.encode())


class SplitSegmentsTests(unittest.TestCase):
    def test_splits_marked_segments_and_note(self):
        first, second, note = segment_nodes.SplitSegmentsNode().split(ANSWER)
        self.assertEqual(first, "生成30秒视频，0.00–30.00秒。前段内容。")
        self.assertEqual(second, "生成30秒视频，0.00–30.00秒。后段内容。")
        self.assertEqual(note, "前段末镜 → 后段首镜 → 第一句台词")

    def test_accepts_chinese_numbers_without_note(self):
        segments, note = segment_nodes.split_segments("【第一段提示词】\nA\n【第二段提示词】\nB", 2)
        self.assertEqual(segments, ["A", "B"])
        self.assertEqual(note, "")

    def test_rejects_missing_or_extra_markers(self):
        with self.assertRaisesRegex(ValueError, "实际找到：无"):
            segment_nodes.split_segments("一整段提示词", 2)
        with self.assertRaisesRegex(ValueError, r"\[1, 2, 3\]"):
            segment_nodes.split_segments("【第1段提示词】\na\n【第2段提示词】\nb\n【第3段提示词】\nc", 2)
        with self.assertRaisesRegex(ValueError, "第1段提示词为空"):
            segment_nodes.split_segments("【第1段提示词】\n\n【第2段提示词】\nb", 2)


class ConcatVideoFilesTests(unittest.TestCase):
    def test_concatenates_files_with_audio(self):
        try:
            from comfy_api.latest import InputImpl  # noqa: F401
        except ImportError:
            self.skipTest("ComfyUI runtime not importable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_clip(root / "a.mp4", 40)
            write_clip(root / "b.mp4", 200)
            fake_paths = types.SimpleNamespace(
                get_output_directory=lambda: str(root),
                get_save_image_path=lambda prefix, out: (str(root / "video"), "Drama60s", 1, "video", None),
            )
            with patch.object(segment_nodes, "folder_paths", fake_paths):
                result = segment_nodes.ConcatVideoFilesNode().concat(str(root / "a.mp4"), "b.mp4")
            target = Path(result["result"][1])
            self.assertEqual(target, root / "video" / "Drama60s_00001_.mp4")
            with av.open(str(target)) as container:
                self.assertAlmostEqual(container.duration / av.time_base, 2.0, delta=0.15)
                self.assertTrue(container.streams.audio)

    def test_timestamp_node_has_two_inputs_and_never_overwrites(self):
        cls = segment_nodes.TimestampConcatNode
        self.assertEqual(list(cls.INPUT_TYPES()["required"]), ["video_1", "video_2"])
        if segment_nodes.InputImpl is None:
            self.skipTest("ComfyUI runtime not importable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_clip(root / "first.mp4", 40)
            write_clip(root / "second.mp4", 200)
            folder = root / "account" / "video"
            fake_paths = types.SimpleNamespace(
                get_output_directory=lambda: directory,
                get_save_image_path=lambda prefix, out: (str(folder), Path(prefix).name, 1, "account/video", None),
            )
            with patch.object(segment_nodes, "folder_paths", fake_paths), patch.object(segment_nodes, "datetime") as dt:
                dt.now.return_value.strftime.return_value = "20261215-102442"
                one, two = [cls().concat("first.mp4", "second.mp4") for _ in range(2)]
            self.assertEqual(Path(one["result"][1]), folder / "20261215-102442.mp4")
            self.assertEqual(Path(two["result"][1]), folder / "20261215-102442_001.mp4")
            for result in (one, two):
                self.assertEqual(result["ui"]["images"][0]["subfolder"], "account/video")
                with av.open(result["result"][1]) as container:
                    self.assertTrue(container.streams.audio)
                    self.assertAlmostEqual(container.duration / av.time_base, 2, delta=0.15)

    def test_missing_file_is_reported(self):
        with self.assertRaisesRegex(ValueError, "找不到视频文件"):
            segment_nodes._resolve_video_path(str(Path(tempfile.gettempdir()) / "missing-segment.mp4"))


if __name__ == "__main__":
    unittest.main()
